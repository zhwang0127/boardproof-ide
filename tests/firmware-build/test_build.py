import hashlib
import json
import shutil
import struct
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from boardproof.build import build_firmware, keil_tools
from boardproof.project import Project
from boardproof_knowledge.firmware import map_regions, verify_image

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/rev-b"
ELF_BASE = 0x08000000
PAYLOAD = struct.pack("<II", 0x20000400, ELF_BASE + 9) + b"\xfe\xe7"
LISTING = ("Load Region LR_FLASH (Base: 0x08000000, Size: 0x0000000a, Max: 0x00100000, ABSOLUTE)\n"
           "Execution Region RW (Exec base: 0x20000000, Load base: 0x0800000a, "
           "Size: 0x00000400, Max: 0xffffffff, ABSOLUTE)\n")


def elf_fixture(machine=40):
    # Minimal ELF32 header plus one PT_LOAD, so malformed BIN/ELF pairs can be tested on CI.
    ident = b"\x7fELF\x01\x01\x01".ljust(16, b"\0")
    header = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, machine, 1, ELF_BASE + 9,
                         52, 0, 0, 52, 32, 1, 0, 0, 0)
    segment = struct.pack("<8I", 1, 84, ELF_BASE, ELF_BASE, len(PAYLOAD), len(PAYLOAD), 5, 4)
    return header + segment + PAYLOAD


class FirmwareBuildTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = root / "project with spaces"
        shutil.copytree(EXAMPLE, self.source, ignore=shutil.ignore_patterns(".boardproof", "compile_commands.json"))
        self.project = Project(self.source)
        self.entry = self.project.path(self.project.manifest["toolchain"]["entry_file"])
        self.original = self.entry.read_bytes()
        self.calls = []

    def simulate_tool(self, args, cwd, timeout):
        self.calls.append(args)
        if str(args[0]) == "uv4":
            build_copy = Path(args[3])
            self.assertEqual(build_copy.parent.name, self.entry.parent.name)
            self.assertEqual(build_copy.parent.parent.name, "inputs")
            self.assertEqual((build_copy.parent.parent / "src/sensor.c").read_bytes(),
                             self.project.path("src/sensor.c").read_bytes())
            self.assertNotEqual(build_copy, self.entry)
            target = ET.parse(build_copy).find("./Targets/Target")
            common = target.find("TargetOption/TargetCommonOption")
            obj, listing = (Path(common.findtext(k)) for k in ("OutputDirectory", "ListingPath"))
            obj.mkdir()
            listing.mkdir()
            (obj / "firmware.axf").write_bytes(elf_fixture())
            (listing / "firmware.map").write_text(LISTING)
            Path(args[-1]).write_text("*** Using Compiler 'V6.7'\n0 Error(s), 1 Warning(s).\n")
            return subprocess.CompletedProcess(args, 1)
        Path(args[3]).write_bytes(PAYLOAD)
        return subprocess.CompletedProcess(args, 0)

    @patch("boardproof.build.keil_tools", return_value=("uv4", "fromelf"))
    def test_warnings_publish_verified_isolated_bundles(self, _):
        with patch("boardproof.build.run_tool", self.simulate_tool):
            first, second = (build_firmware(self.project) for _ in range(2))
        self.assertNotEqual(first["build_directory"], second["build_directory"])
        self.assertEqual(self.entry.read_bytes(), self.original)
        self.assertFalse(list(self.entry.parent.glob(".boardproof-*.uvprojx")))
        self.assertEqual(first["image"]["load_address"], hex(ELF_BASE))
        self.assertTrue(first["warnings"])
        record = json.loads(Path(first["receipt"]).read_text("utf-8"))
        self.assertEqual(record["artifact_kind"], "keil_elf_bin")
        self.assertIsNone(record["runtime_build_id"])
        for filename, meta in record["artifacts"].items():
            content = (Path(first["build_directory"]) / filename).read_bytes()
            self.assertEqual((len(content), hashlib.sha256(content).hexdigest()), (meta["bytes"], meta["sha256"]))
        self.assertEqual(record["regions"][1]["source_line"], 2)
        self.assertIsNone(record["regions"][1]["capacity_bytes"])

    @patch("boardproof.build.keil_tools", return_value=("uv4", "fromelf"))
    def test_failed_and_incomplete_rebuilds_do_not_publish_stale_outputs(self, _):
        with patch("boardproof.build.run_tool", self.simulate_tool):
            first = build_firmware(self.project)
        for status in (0, 2):
            with patch("boardproof.build.run_tool", return_value=subprocess.CompletedProcess([], status)), \
                    self.assertRaises(ValueError):
                build_firmware(self.project)
        receipts = list(self.source.glob(".boardproof/builds/*/build.json"))
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0].samefile(first["receipt"]))
        self.assertEqual(self.entry.read_bytes(), self.original)
        self.assertFalse(list(self.entry.parent.glob(".boardproof-*.uvprojx")))

    def test_rejects_device_or_toolchain_mismatch(self):
        self.project.manifest["mcu"]["part_number"] = "STM32F103C8"
        with self.assertRaisesRegex(ValueError, "differs from the manifest"):
            build_firmware(self.project)
        self.project.manifest["toolchain"]["compiler"] = "arm-none-eabi-gcc"
        with self.assertRaisesRegex(ValueError, "armclang"):
            build_firmware(self.project)

    def test_binary_verification_and_missing_map(self):
        elf, binary = self.source / "test.elf", self.source / "test.bin"
        binary.write_bytes(PAYLOAD)
        elf.write_bytes(elf_fixture(machine=3))
        with self.assertRaisesRegex(ValueError, "ARM executable"):
            verify_image(elf, binary)
        elf.write_bytes(elf_fixture())
        binary.write_bytes(PAYLOAD[:-1] + b"\x00")
        with self.assertRaisesRegex(ValueError, "BIN bytes"):
            verify_image(elf, binary)
        binary.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "BIN length"):
            verify_image(elf, binary)
        self.assertEqual(map_regions("unrecognized listing"), [])

    def test_native_mdk_when_installed(self):
        try:
            keil_tools()
        except ValueError as exc:
            self.skipTest(str(exc))
        report = build_firmware(self.project)
        root = Path(report["build_directory"])
        self.assertEqual(report["device"], "STM32F407VGT6")
        self.assertEqual(report["image"]["load_address"], hex(ELF_BASE))
        self.assertEqual(self.entry.read_bytes(), self.original)
        sp, reset = struct.unpack_from("<II", (root / "firmware.bin").read_bytes())
        self.assertTrue(0x20000000 < sp <= 0x20020000 and sp % 8 == 0)
        self.assertEqual(reset, int(report["image"]["entry_address"], 16))
        self.assertEqual(reset & 1, 1)
        self.assertEqual({r["name"] for r in report["regions"]}, {"LR_FLASH", "ER_FLASH", "RW_SRAM"})
