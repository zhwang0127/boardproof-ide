import base64
import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from boardproof.engine import Engine
from boardproof.rpc import Client, serve
from boardproof_core.application import ProjectCore
from boardproof_core.contracts import canonical, digest
from boardproof_core.evidence import FORMAT, V1, collect, verify
from boardproof_core.gate import check_gate, example_gate
from boardproof_core.project import Project

HERE = Path(__file__).resolve().parent
EXAMPLE = HERE.parents[1] / "examples" / "rev-b"


def rehash(document):
    payload = document["payload"]
    for entry in payload["runs"].values():
        result = entry["result"]
        result["request_digest"] = digest(canonical([result["manifest_sha256"], entry["inputs"]["request"]]))
    document["sha256"] = digest(canonical(payload))


class CoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = root / "project"
        shutil.copytree(EXAMPLE, source, ignore=shutil.ignore_patterns(".boardproof", "compile_commands.json"))
        self.project = Project(source)
        self.engine = self.enterContext(closing(Engine(self.project, root / "state")))
        self.client = Client(self.enterContext(serve(self.engine, 0)))
        self.core = ProjectCore(self.project, self.client)

    def pair(self):
        old = self.core.run("baseline", "none", "baseline")
        fixed = self.core.run("candidate", "none", "candidate", old["run_id"])
        return old, fixed, collect(self.client, self.core.project_id, fixed["run_id"])

    def test_model_scope_predictions_and_reason_codes(self):
        old, fixed, bundle = self.pair()
        self.assertEqual((old["reason_code"], fixed["reason_code"]), ("RECONNECT_TIMEOUT", "SEQUENCE_RECEIVED"))
        self.assertEqual(bundle["format"], FORMAT)
        self.assertNotIn("elf_sha256", fixed)
        self.assertNotIn("flash_image_sha256", fixed)
        summary = self.core.verify_run(fixed["run_id"])
        self.assertEqual(summary, verify(bundle))
        self.assertEqual((summary["execution"], summary["artifact_kind"], summary["fix_status"]),
                         ("scenario_model", "simulation_json", "NOT_ASSESSED"))
        self.assertEqual([p["matches"] for p in summary["prediction_checks"]], [True, False])
        result = bundle["payload"]["runs"][fixed["run_id"]]["result"]
        result["reason"] = "Localized description"
        rehash(bundle)
        self.assertEqual(verify(bundle)["verification"], "VERIFIED")
        result["reason_code"] = "NO_BOOT_RESPONSE"
        rehash(bundle)
        with self.assertRaisesRegex(ValueError, "verdict"):
            verify(bundle)

    def test_reset_is_rejected_even_without_a_fault_label(self):
        def reset(_image, _nonce, _fault, capture):
            capture.add("rig", 5, "reset_loop")

        valid = self.core.run("baseline", "none", "normal")
        self.engine.bench.boot = reset
        failed = self.core.run("baseline", "none", "reset")
        self.assertEqual(failed["reason_code"], "BOOT_RESET")
        gate = example_gate(valid)
        gate["evidence_refs"][0].update(run_id=failed["run_id"], event_ids=["e1"], window_ms=[0, 8005])
        request = self.core.prepare("candidate", "none", "bad", gate)
        for submit in (self.core.submit, self.engine.submit):
            with self.assertRaisesRegex(ValueError, "before peer_ready"):
                submit(request)
        self.assertEqual(self.engine.db.execute("SELECT count(*) FROM runs").fetchone()[0], 2)
        self.assertEqual(self.engine.db.execute("SELECT count(*) FROM actions").fetchone()[0], 3)
        cli = subprocess.run([sys.executable, "-m", "boardproof.cli", "run", "--project", str(self.project.root),
                              "--port", str(self.client.port), "--build", "candidate", "--evidence", failed["run_id"]],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(cli.returncode, 1)
        self.assertIn("before peer_ready", cli.stderr)

    def test_gate_rejects_unrelated_or_incomplete_observations(self):
        old = self.core.run("baseline", "none", "old")
        gate = example_gate(old)
        for change in ("close", "gap", "dropped", "role", "wrong_image", "other_revision", "aux_replay"):
            with self.subTest(change=change):
                source = copy.deepcopy(old)
                if change == "close":
                    source["events"][-1]["at_ms"] -= 1
                elif change == "gap":
                    source["evidence_status"] = "PARTIAL"
                elif change == "dropped":
                    source["channel_health"]["report_out"]["daemon_ringbuffer_dropped_bytes"] = 1
                elif change == "role":
                    source["build"] = "candidate"
                elif change == "wrong_image":
                    source["observed_build_id"] = "other"
                elif change == "other_revision":
                    source["manifest_sha256"] = "0" * 64
                else:
                    source["fault"] = "aux_replay"
                with self.assertRaises(ValueError):
                    check_gate(gate, self.project.fingerprint, {old["run_id"]: source})
        for change in ("short", "unrelated", "same_prediction", "other_observable"):
            bad = copy.deepcopy(gate)
            ref = bad["evidence_refs"][0]
            condition = bad["discriminating_predictions"][1]["condition"]
            if change == "short":
                ref["window_ms"][1] -= 1
            elif change == "unrelated":
                ref["event_ids"] = ["e3"]
            elif change == "same_prediction":
                condition["equals"] = False
            else:
                condition["observable"] = "report_sample_seen"
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.engine.submit(self.core.prepare("candidate", "none", "bad", bad))

    def test_reject_incompatible_plans_and_artifacts_before_acceptance(self):
        req = self.core.prepare("baseline", "none", "test")
        for field, value in [("scenario", "sensor-reconnect/v1"), ("execution", "hil"),
                             ("artifact_kind", "keil_elf_bin"), ("manifest_sha256", "0" * 64),
                             ("model_sha256", "0" * 64), ("elf_sha256", "0" * 64)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.engine.submit({**req, field: value})
        path = self.project.path("sim/baseline.image.json")
        path.unlink()
        with self.assertRaisesRegex(ValueError, "Missing simulation artifact"):
            self.engine.submit(req)
        for contents in [b"\x7fELF", b'{"build_id":"other","resubscribe":true}',
                         b'{"build_id":"sensor-r1","resubscribe":"false"}']:
            path.write_bytes(contents)
            with self.assertRaises(ValueError):
                self.core.prepare("baseline", "none", "bad")
            with self.assertRaises(ValueError):
                self.engine.submit(dict(req, model_sha256=digest(contents)))
        for table in ("runs", "artifacts", "actions"):
            self.assertEqual(self.engine.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_manifest_edits_block_new_runs_but_preserve_old_receipts(self):
        original = self.core.prepare("baseline", "none", "accepted")
        receipt = self.core.submit(original)
        self.client.wait(receipt["run_id"])
        path = self.project.path("board-project.manifest.json")
        changed = json.loads(path.read_text("utf-8"))
        changed["eda_design"]["design_revision"] = "Rev.C"
        path.write_text(json.dumps(changed), "utf-8")
        with self.assertRaisesRegex(ValueError, "manifest changed"):
            self.core.prepare("baseline", "none", "new")
        with self.assertRaisesRegex(ValueError, "manifest changed"):
            self.engine.submit(dict(original, idempotency_key="new"))
        self.assertEqual(self.engine.submit(original), receipt)
        self.assertEqual(self.core.verify_run(receipt["run_id"])["verification"], "VERIFIED")

    def test_offline_rechecks_the_gate_and_rejects_version_swaps(self):
        old, fixed, bundle = self.pair()
        bundle["format"] = V1
        with self.assertRaises(ValueError):
            verify(bundle)
        bundle["format"] = FORMAT
        gate = bundle["payload"]["runs"][fixed["run_id"]]["inputs"]["request"]["gate"]
        gate["discriminating_predictions"][0]["condition"]["equals"] = True
        rehash(bundle)
        with self.assertRaisesRegex(ValueError, "opposing predictions"):
            verify(bundle)
        gate["discriminating_predictions"][0]["condition"]["equals"] = False
        reset = self.core.run("baseline", "boot_reset", "reset")
        reset_bundle = collect(self.client, self.core.project_id, reset["run_id"])
        runs = bundle["payload"]["runs"]
        del runs[old["run_id"]]
        runs.update(reset_bundle["payload"]["runs"])
        gate["evidence_refs"][0].update(run_id=reset["run_id"], event_ids=["e1"], window_ms=[0, 8005])
        rehash(bundle)
        with self.assertRaisesRegex(ValueError, "before peer_ready"):
            verify(bundle)

    def test_frozen_v1_bundle_and_database_export(self):
        # Produced by 06e5aca, whose policy accepted reset_loop as a candidate reference.
        bundle = json.loads((HERE / "fixtures/v1-reset.boardproof.json").read_text("utf-8"))
        summary = verify(bundle)
        self.assertEqual((summary["format"], summary["verification"], summary["fix_status"]),
                         (V1, "VERIFIED", "NOT_ASSESSED"))
        payload = bundle["payload"]
        db = self.engine.db
        with db:
            for key, blob in payload["artifacts"].items():
                db.execute("INSERT INTO artifacts VALUES (?,?)", (key, base64.b64decode(blob)))
            for key, record in payload["runs"].items():
                result, inputs = record["result"], record["inputs"]
                db.execute("INSERT INTO runs VALUES (?,?,?,'DONE',?)",
                           (key, inputs["request"]["idempotency_key"], result["request_digest"], json.dumps(result)))
                db.execute("INSERT INTO run_inputs VALUES (?,?,?)", (key, json.dumps(inputs), record["completion"]))
                db.executemany("INSERT INTO actions(run_id,phase) VALUES (?,?)", [(key, p) for p in record["actions"]])
        self.assertEqual(collect(self.client, self.core.project_id, payload["root_run_id"]), bundle)
        legacy_gate = payload["runs"][payload["root_run_id"]]["inputs"]["request"]["gate"]
        for item, expected in zip(legacy_gate["discriminating_predictions"], [False, True]):
            item["condition"] = {"observable": "report_link_lost", "equals": expected}
        with self.assertRaisesRegex(ValueError, "complete v2 baseline"):
            self.engine.submit(self.core.prepare("candidate", "none", "new", legacy_gate))
