"""Real Cortex-M4 instructions on all CI hosts, plus native Keil controls where installed."""
import asyncio
import copy
import importlib.util
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from boardproof.arm import execute
from boardproof.build import keil_tools
from boardproof_core.arm import MAX_INSTRUCTIONS, check_arm, judge_arm
from boardproof_core.contracts import canonical, digest
from boardproof_core.evidence import verify
from boardproof_core.project import Project
from boardproof_knowledge.firmware import FLASH, RAM, inspect_reconnect_image

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "rev-b"


def firmware(value=1, store=True, wait=True, symbol=RAM):
    """ELF32 with vectors, two symbols and a tiny Thumb program, no external compiler."""
    # ldr r0, [pc, #4] ; movs r1, #value ; str r1, [r0] (or nop) ; wfi (or loop) ; .word RAM
    binary = struct.pack("<IIHHHHI", RAM + 1024, FLASH + 9, 0x4801, 0x2100 | value,
                         0x6001 if store else 0xbf00, 0xbf30 if wait else 0xe7fe, RAM)
    strings = b"\0.text\0.bss\0.symtab\0.strtab\0Reset_Handler\0reconnect_observed\0"
    symbols = bytes(16)
    symbols += struct.pack("<IIIBBH", strings.index(b"Reset_Handler"), FLASH + 9, 8, 0x12, 0, 1)
    symbols += struct.pack("<IIIBBH", strings.index(b"reconnect_observed"), symbol, 4, 0x11, 0, 2)
    symoff = 84 + len(binary)
    stroff = symoff + len(symbols)
    shoff = (stroff + len(strings) + 3) & ~3
    header = struct.pack("<16sHHIIIIIHHHHHH", b"\x7fELF\x01\x01\x01", 2, 40, 1, FLASH + 9,
                         52, shoff, 0, 52, 32, 1, 40, 5, 4)
    segment = struct.pack("<8I", 1, 84, FLASH, FLASH, len(binary), len(binary), 5, 4)
    sections = bytes(40)
    sections += struct.pack("<10I", strings.index(b".text"), 1, 6, FLASH, 84, len(binary), 0, 0, 4, 0)
    sections += struct.pack("<10I", strings.index(b".bss"), 8, 3, RAM, 0, 4, 0, 0, 4, 0)
    sections += struct.pack("<10I", strings.index(b".symtab"), 2, 0, 0, symoff, len(symbols), 4, 1, 4, 16)
    sections += struct.pack("<10I", strings.index(b".strtab"), 3, 0, 0, stroff, len(strings), 0, 0, 1, 0)
    return (header + segment + binary + symbols + strings).ljust(shoff, b"\0") + sections, binary


@unittest.skipUnless(importlib.util.find_spec("unicorn"), "Install the arm extra")
class ArmTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = root / "source with spaces"
        shutil.copytree(EXAMPLE, self.source, ignore=shutil.ignore_patterns(".boardproof", "sim", "compile_commands.json"))
        self.project = Project(self.source)

    def test_thumb_execution_and_bounded_stops(self):
        for options, expected in [({}, ("PASS", "SUBSCRIPTION_RESTORED")),
                                  ({"value": 0}, ("FIRMWARE_FAIL", "SUBSCRIPTION_NOT_RESTORED")),
                                  ({"value": 2}, ("INCONCLUSIVE", "INVALID_OBSERVATION")),
                                  ({"store": False}, ("INCONCLUSIVE", "NO_OBSERVATION")),
                                  ({"wait": False}, ("INCONCLUSIVE", "LIMIT"))]:
            with self.subTest(options=options):
                elf, binary = firmware(**options)
                layout = inspect_reconnect_image(elf, binary)
                observation = execute(binary, layout)
                self.assertEqual(judge_arm(observation, layout, binary), expected)
                self.assertLessEqual(observation["steps"], MAX_INSTRUCTIONS)

    def test_bad_symbols_and_mismatched_image(self):
        with self.assertRaisesRegex(ValueError, "reconnect_observed"):
            inspect_reconnect_image(*firmware(symbol=RAM + 8))
        with self.assertRaisesRegex(ValueError, "BIN bytes"):
            inspect_reconnect_image(firmware()[0], firmware(value=0)[1])

    def pinned(self, **options):
        from boardproof_core.snapshot import freeze
        import xml.etree.ElementTree as ET
        folder = self.project.path(".boardproof/builds/build-ci")
        folder.mkdir(parents=True)
        entry = self.project.path("MDK-ARM/sensor.uvprojx")
        original = entry.read_bytes()
        target = ET.fromstring(original).find("./Targets/Target")
        _, snapshot = freeze(self.project, entry, original, target, folder / "inputs")
        receipt = {"artifact_kind": "keil_elf_bin", "build_id": folder.name, "target": "RevB",
                   "compiler": "armclang", "device": "STM32F407VGT6", "design_revision": "Rev.B",
                   "project_id": self.project.manifest["project_id"], "manifest_sha256": self.project.fingerprint,
                   "keil_project_sha256": digest(original), "source_snapshot": snapshot, "artifacts": {},
                   "image": {"machine": "ARM", "load_address": hex(FLASH), "entry_address": hex(FLASH+9)}}
        for name, contents in zip(("firmware.elf", "firmware.bin"), firmware(**options)):
            (folder / name).write_bytes(contents)
            receipt["artifacts"][name] = {"bytes": len(contents), "sha256": digest(contents)}
        (folder / "build.json").write_text(json.dumps(receipt), "utf-8")
        return folder

    def test_recheck_pinned_bytes_and_replay_without_execution(self):
        folder = self.pinned()
        initial = check_arm(self.project, execute, build_id=folder.name)
        self.project.path("src/sensor.c").write_text("changed workspace")
        repeated = check_arm(self.project, execute, build_id=folder.name)
        self.assertNotEqual(initial["run_id"], repeated["run_id"])
        self.assertEqual(initial["source_sha256"], repeated["source_sha256"])
        doc = json.loads(Path(initial["evidence_file"]).read_text("utf-8"))
        with patch("unicorn.Uc", side_effect=AssertionError("Offline replay executed firmware")):
            self.assertEqual(verify(doc, initial["evidence_sha256"])["verification"], "VERIFIED")
        for field in ("verdict", "value", "blob", "snapshot"):
            altered = copy.deepcopy(doc)
            payload = altered["payload"]
            if field == "verdict":
                payload["result"]["verdict"] = "FIRMWARE_FAIL"
            elif field == "value":
                payload["observation"]["value"] = 0
            elif field == "blob":
                payload["artifacts"]["firmware.bin"] = "YQ=="
            else:
                payload["build"]["source_snapshot"]["files"]["src/sensor.c"] = "0" * 64
            altered["sha256"] = digest(canonical(payload))
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify(altered)

    def test_swapped_elf_bin_or_sources_stop_before_execution(self):
        folder = self.pinned()
        executor = Mock()
        for name in ("firmware.elf", "firmware.bin", "inputs/src/sensor.h"):
            path = folder / name
            old = path.read_bytes()
            path.write_bytes(old + b"!")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "mismatch"):
                check_arm(self.project, executor, build_id=folder.name)
            path.write_bytes(old)
        with self.assertRaises(ValueError):
            check_arm(self.project, executor, build_id="../build-ci")
        executor.assert_not_called()

    def cli(self, code, *args):
        result = subprocess.run([sys.executable, "-m", "boardproof.cli", "check-arm", "--project",
                                 str(self.source), *args], capture_output=True, text=True, timeout=150)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout)

    def test_cli_does_not_pass_when_observation_missing(self):
        folder = self.pinned(store=False)
        result = self.cli(3, "--build-id", folder.name)
        self.assertEqual(result["verdict"], "INCONCLUSIVE")
        doc = json.loads(Path(result["evidence_file"]).read_text("utf-8"))
        self.assertEqual(verify(doc)["verification"], "PARTIAL")

    def test_mcp_emulates_existing_build_without_a_bench(self):
        folder = self.pinned()

        async def check():
            server = StdioServerParameters(command=sys.executable, args=[
                "-m", "boardproof.cli", "mcp", "--project", str(self.source)])
            async with stdio_client(server) as pipes, ClientSession(*pipes) as session:
                await session.initialize()
                reply = await session.call_tool("check_arm_build", {"build_id": folder.name})
                self.assertFalse(reply.isError)
                run = json.loads(reply.content[0].text)
                self.assertEqual((run["execution"], run["verdict"]), ("arm_instruction", "PASS"))

        asyncio.run(check())

    def test_real_keil_source_mutation_changes_verdict(self):
        try:
            keil_tools()
        except ValueError as exc:
            self.skipTest(str(exc))
        good = self.cli(0)
        path = self.source / "src/sensor.c"
        code = path.read_text("utf-8")
        path.write_text(code.replace("link->subscribed = true;", "link->subscribed = false;"), "utf-8")
        bad = self.cli(2)
        self.assertEqual([good["verdict"], bad["verdict"]], ["PASS", "FIRMWARE_FAIL"])
        self.assertEqual([good["observation"]["value"], bad["observation"]["value"]], [1, 0])
        self.assertNotEqual(good["source_sha256"], bad["source_sha256"])
        self.assertNotEqual(good["flash_image_sha256"], bad["flash_image_sha256"])
        self.assertEqual(good["manifest_sha256"], bad["manifest_sha256"])
        self.assertEqual(self.cli(0, "--build-id", good["build_id"])["source_sha256"], good["source_sha256"])
