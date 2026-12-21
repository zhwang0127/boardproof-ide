import json
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import grpc

from boardproof.engine import Conflict
from boardproof.hardware import HardwareRig, exclusive, resource
from boardproof.hardware_rpc import perform, serve_hardware
from boardproof.stlink import Link, devices, read_identity
from boardproof_core.contracts import digest
from boardproof_core.project import Project
from boardproof_core.snapshot import freeze
from boardproof_knowledge.firmware import verify_image_bytes
from test_arm import EXAMPLE, firmware

UID = "0102030405060708090a0b0c"


class HardwareTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = root / "host"
        self.path = root / "project"
        shutil.copytree(EXAMPLE, self.path, ignore=shutil.ignore_patterns(".boardproof", "sim"))
        self.binding = {"rig_id": "lab", "board_revision": "Rev.B", "board_serial": "BOARD-A",
                        "uid": UID, "probe_serial": "Probe-A", "serial_port": "COM7", "power_channel": "PSU1/2"}
        self.manifest = self.path / "board-project.manifest.json"
        m = json.loads(self.manifest.read_text("utf-8"))
        m["active_rig_binding"].update(probe_type="stlink_v3", board_serial="BOARD-A", rig_id="lab",
                                       uart_topology="external_ftdi_bridge")
        m["mcu"]["silicon_rev"] = "Z"
        self.manifest.write_text(json.dumps(m), "utf-8")
        self.project = Project(self.path)
        self.pack = root / "fake.pack"
        self.pack.write_bytes(b"fixture")
        self.link = Mock()
        self.link.identify.return_value = {"device_id": "0x413", "flash_kib": 1024, "uid": UID}
        self.payload = None

    @contextmanager
    def attach(self, probe, pack):
        self.assertEqual(probe, "Probe-A")
        yield self.link

    def rig(self, allow_write=True):
        return HardwareRig(self.project, self.binding, allow_write=allow_write, root=self.state,
                           pack=self.pack, connect=self.attach)

    def request(self, operation, **kwargs):
        return dict(operation=operation, manifest_sha256=self.project.fingerprint, **kwargs)

    def build(self):
        folder = self.project.path(".boardproof/builds/build-test")
        folder.mkdir(parents=True)
        entry = self.project.path("MDK-ARM/sensor.uvprojx")
        original = entry.read_bytes()
        target = ET.fromstring(original).find("./Targets/Target")
        _, snapshot = freeze(self.project, entry, original, target, folder / "inputs")
        elf, self.payload = firmware()
        receipt = {"build_id": folder.name, "manifest_sha256": self.project.fingerprint,
                   "project_id": self.project.manifest["project_id"], "device": "STM32F407VGT6",
                   "design_revision": "Rev.B", "target": "RevB", "artifact_kind": "keil_elf_bin",
                   "image": verify_image_bytes(elf, self.payload), "source_snapshot": snapshot, "artifacts": {}}
        for name, data in [("firmware.elf", elf), ("firmware.bin", self.payload)]:
            (folder / name).write_bytes(data)
            receipt["artifacts"][name] = {"bytes": len(data), "sha256": digest(data)}
        (folder / "build.json").write_text(json.dumps(receipt), "utf-8")
        return self.request("flash", key="first", build_id=folder.name, confirm_sha256=digest(self.payload))

    def test_discovery_is_not_attach(self):
        probe = Mock(unique_id="abc", description="ST-Link")
        port = Mock(device="COM7", description="bridge", serial_number="ftdi42", location="1-2", vid=1, pid=2)
        with patch("boardproof.stlink.probes", return_value=([probe], 2)), \
                patch("boardproof.stlink.list_ports.comports", return_value=[port]):
            result = devices()
        self.assertEqual(result["stlink"][0]["probe_serial"], "abc")
        self.assertEqual(result["serial_ports"][0]["device"], "COM7")
        self.assertTrue(result["gaps"])
        probe.open.assert_not_called()

    def test_programmer_verifies_physical_bytes_and_uses_sectors(self):
        from importlib.util import find_spec
        if not find_spec("pyocd"):
            self.skipTest("Install the hardware extra")
        session = Mock()
        link = Link(session)
        session.target.read_memory_block8.return_value = b"firmware"
        with patch("pyocd.flash.file_programmer.FileProgrammer") as programmer:
            self.assertEqual(link.flash(b"firmware")["verified_bytes"], 8)
            self.assertEqual(programmer.call_args.kwargs["chip_erase"], "sector")
            program = programmer.return_value.program.call_args
            self.assertEqual(program.args[0].read(), b"firmware")
            self.assertEqual(program.kwargs["base_address"], 0x08000000)
            with self.assertRaisesRegex(ValueError, "readback"):
                link.flash(b"new data")

    def test_pcb_or_serial_conflict_prevents_hardware_access(self):
        self.binding["serial_usb_serial"] = "FT123"
        with self.rig() as rig, patch("boardproof.stlink.devices", return_value={"serial_ports": []}):
            with self.assertRaisesRegex(Conflict, "serial bridge"):
                rig.request(self.request("reset", key="rst", confirm_uid=UID))
        m = json.loads(self.manifest.read_text("utf-8"))
        pcb = self.project.path("main.kicad_pcb")
        pcb.write_text('(kicad_pcb (title_block (rev "Rev.C")) (footprint "T" (at 1 2) '
                       '(property "Reference" "TP1") (pad "1" smd circle (at 0 0) (net 1 "GND"))))')
        m["eda_design"].update(pcb_path=pcb.name, pcb_sha256=digest(pcb.read_bytes()))
        self.manifest.write_text(json.dumps(m), "utf-8")
        self.project = Project(self.path)
        with self.assertRaisesRegex(ValueError, "revision"), self.rig():
            self.fail()
        self.link.identify.assert_not_called()

    def test_identity_reads_uid_only_on_supported_family(self):
        target = Mock()
        target.read32.return_value = 0x10010413
        target.read16.return_value = 1024
        target.read_memory_block8.return_value = bytes.fromhex(UID)
        self.assertEqual(read_identity(target), {"device_id": "0x413", "revision_id": "0x1001",
                         "idcode": "0x10010413", "uid": UID, "flash_kib": 1024})
        target.read_memory_block8.assert_called_once_with(0x1FFF7A10, 12)
        target.read16.assert_called_once_with(0x1FFF7A22)
        target.read32.return_value = 0x123
        self.assertNotIn("uid", read_identity(target))
        self.assertEqual(target.read_memory_block8.call_count, 1)

    def test_resource_overlap_and_release(self):
        with self.rig():
            for key in ("probe:probe-a", "uid:" + UID, resource("serial_port", "com7"), "power_channel:psu1/2"):
                with self.subTest(key=key), self.assertRaises(Conflict), exclusive(self.state, [key]):
                    self.fail("acquired another rig's resources")
            with exclusive(self.state, ["probe:other"]):
                pass
        with self.rig():
            pass

    def test_virtual_board_and_revision_conflict_cannot_be_opened(self):
        with self.assertRaises(ValueError), HardwareRig(Project(EXAMPLE), self.binding, root=self.state):
            self.fail()
        self.binding["board_revision"] = "Rev.C"
        with self.assertRaises(ValueError), self.rig():
            self.fail()

    def test_read_only_uid_and_idempotent_reset_via_local_rpc(self):
        request = dict(key="reset-1", confirm_uid=UID)
        for enabled in (False, True):
            with self.rig(enabled) as rig, serve_hardware(rig, 0) as port:
                def call(op, **kwargs):
                    return perform(self.project, port, op, self.state, **kwargs)
                self.assertEqual(call("status")["observed"]["uid"], UID)
                if not enabled:
                    with self.assertRaises(grpc.RpcError):
                        call("reset", **request)
                    continue
                with self.assertRaises(grpc.RpcError):
                    call("reset", key="reset-1", confirm_uid="not-a-uid")
                self.assertEqual(call("reset", **request)["phase"], "CONFIRMED")
                self.assertTrue(call("reset", **request)["cached"])
        self.link.reset.assert_called_once_with()

    def test_exact_image_confirmation_and_single_execution(self):
        request = self.build()
        self.link.flash.return_value = {"verified_bytes": len(self.payload), "readback_sha256": digest(self.payload)}
        with self.rig() as rig:
            with self.assertRaises(ValueError):
                rig.request(dict(request, confirm_sha256="0" * 64))
            self.link.identify.return_value["uid"] = "0" * 24
            with self.assertRaises(Conflict):
                rig.request(request)
            self.link.flash.assert_not_called()
            self.link.identify.return_value["uid"] = UID
            result = rig.request(request)
            self.assertEqual(result["phase"], "CONFIRMED")
            self.assertEqual([r[0] for r in rig.db.execute("SELECT phase FROM events ORDER BY sequence")],
                             ["INTENT_RECORDED", "EXECUTING", "CONFIRMED"])
        with self.rig() as rig:
            self.assertTrue(rig.request(request)["cached"])
            with self.assertRaises(Conflict):
                rig.request(dict(request, confirm_sha256="0" * 64))
        self.link.flash.assert_called_once_with(self.payload)

    def test_uncertain_flash_blocks_future_writes_including_after_restart(self):
        request = self.build()
        self.link.flash.side_effect = OSError("probe disconnected")
        with self.rig() as rig, self.assertRaisesRegex(Conflict, "UNKNOWN_PAUSED"):
            rig.request(request)
        with self.rig() as rig:
            self.assertEqual(rig.request(self.request("status"))["pending"], ["first"])
            with self.assertRaises(Conflict):
                rig.request(dict(request, key="different"))
            rig.request(self.request("acknowledge", key="first", confirm_uid=UID))
            with self.assertRaises(Conflict):
                rig.request(request)
        self.link.flash.assert_called_once()

    def test_crash_at_executing_never_replays_reset(self):
        request = self.request("reset", key="once", confirm_uid=UID)
        self.link.reset.side_effect = SystemExit()
        with self.rig() as rig, self.assertRaises(SystemExit):
            rig.request(request)
        with self.rig() as rig:
            self.assertEqual(rig.request(self.request("status"))["rig_disposition"], "UNKNOWN_PAUSED")
            with self.assertRaises(Conflict):
                rig.request(request)
        self.link.reset.assert_called_once()
