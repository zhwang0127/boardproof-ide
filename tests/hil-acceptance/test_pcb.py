import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from boardproof_core.contracts import digest
from boardproof_core.project import Project
from boardproof_knowledge.pcb import board, drc

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "rev-b"
PCB = """(kicad_pcb (version 20241229)
  (title_block (rev "Rev.B"))
  (net 1 "I2C1_SCL")
  (footprint "Sensor" (at 10 20 90) (property "Reference" "U3")
    (pad "1" smd rect (at 2 1) (net 1 "I2C1_SCL")))
  (footprint "Point" (at 30 50) (fp_text reference "TP5")
    (pad "1" smd circle (at 0 0) (net 1))))"""


def record(kind, data, ident="", ticket=1):
    return json.dumps({"type": kind, "id": ident, "ticket": ticket}) + "||" + json.dumps(data) + "|"


def design():
    return [
        record("DOCHEAD", {"docType": "PCB", "uuid": "board-b", "client": "a"}),
        record("COMPONENT", {"x": 300, "y": 200}, "c1"),
        record("ATTR", {"parentId": "c1", "key": "Designator", "value": "U3"}, "attr", 5),
        record("ATTR", {"parentId": "c1", "key": "Designator", "value": "OLD"}, "attr", 2),
        record("PAD_NET", {"padNet": "I2C1_SCL"}, json.dumps(["PAD_NET", "c1", "1", "p0"])),
        record("COMPONENT", {"positionX": 10, "positionY": 20, "attrs": {"Designator": "TP5"}}, "c2"),
        record("PAD_NET", {"padNet": "I2C1_SCL", "padNum": "1"}, "c2"),
    ]


class BoardTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copyfile(EXAMPLE / "board-project.manifest.json", root / "board-project.manifest.json")
        self.project = Project(root)
        self.design = self.project.manifest["eda_design"]

    def test_kicad_rotation_trace_and_conflicts(self):
        pcb = self.project.path("board.kicad_pcb")
        pcb.write_text(PCB, "utf-8")
        self.design.update(pcb_path=pcb.name, pcb_sha256=digest(pcb.read_bytes()))
        result = board(self.project, trace="U3.1")
        self.assertEqual(result["gaps"] + result["conflicts"], [])
        self.assertEqual(result["nets"], ["I2C1_SCL"])
        self.assertEqual(result["test_point_candidates"], ["TP5"])
        self.assertEqual((result["facts"][0]["x"], result["facts"][0]["y"]), (11, 18))
        self.assertEqual(board(self.project, ref="tp5")["facts"][0]["ref"], "TP5")
        pcb.write_text(PCB.replace("Rev.B", "Rev.C"), "utf-8")
        self.assertEqual(len(board(self.project)["conflicts"]), 2)
        with self.assertRaises(ValueError):
            board(self.project, trace="U3.5")

    def test_easyeda_archive_and_multiple_documents(self):
        pcb = self.project.path("board.epro2")
        self.design.update(tool="easyeda", pcb_path=pcb.name)
        lines = design() + [record("DOCHEAD", {"docType": "PCB", "uuid": "other"})]
        with zipfile.ZipFile(pcb, "w") as archive:
            archive.writestr("example.epru", "\n".join(lines))
        with self.assertRaisesRegex(ValueError, "PCB UUID"):
            board(self.project)
        result = board(self.project, document="board-b", trace="U3.1")
        self.assertEqual([p["ref"] for p in result["facts"]], ["U3", "TP5"])
        self.assertEqual(result["coordinates"], "component_origin_native")
        self.assertIsNone(result["board_revision"])
        self.assertTrue(result["gaps"])

    def test_easyeda_deletion_is_not_a_connection(self):
        lines = design() + [record("PAD_NET", "", json.dumps(["PAD_NET", "c1", "1", "p0"]), 2)]
        path = self.project.path("board.epru")
        path.write_text("\n".join(lines), "utf-8")
        with self.assertRaisesRegex(ValueError, "No unique net"):
            board(self.project, path.name, trace="U3.1")

    def test_live_gateway_never_guesses_a_window_or_accepts_code(self):
        health = {"service": "easyeda-bridge"}
        windows = {"windows": [{"windowId": n, "connected": True} for n in ("a", "b")]}
        with patch("boardproof_knowledge.easyeda.call", side_effect=[health, windows]) as gateway:
            with self.assertRaisesRegex(ValueError, "Select one connected"):
                board(self.project, live=True)
            self.assertEqual(gateway.call_count, 2)
        selected = {"success": True, "windowId": "b", "result": {"document": "xyz", "pads": []}}
        with patch("boardproof_knowledge.easyeda.call", side_effect=[health, windows, selected]) as gateway:
            self.assertEqual(board(self.project, live=True, window="b", net="arbitrary text")["document"], "xyz")
            code = gateway.call_args.args[2]["code"]
            self.assertIn("getCurrentDocumentInfo()", code)
            self.assertNotIn("arbitrary text", code)

    def test_kicad_drc_is_read_only_and_path_is_confined(self):
        path = self.project.path("board.kicad_pcb")
        path.write_text(PCB, "utf-8")
        def run(args, **kwargs):
            self.assertEqual(args[1:3], ["pcb", "drc"])
            self.assertEqual(args[-1], str(path))
            Path(args[args.index("--output") + 1]).write_text('{"violations": []}')
            return type("Success", (), {"returncode": 0})()

        with patch("boardproof_knowledge.pcb.shutil.which", return_value="kicad-cli"), \
                patch("boardproof_knowledge.pcb.subprocess.run", side_effect=run):
            self.assertEqual(drc(self.project, path.name)["report"]["violations"], [])
            with self.assertRaises(ValueError):
                drc(self.project, "../some.kicad_pcb")
