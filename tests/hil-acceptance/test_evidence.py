import copy
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

import grpc

from boardproof.evidence import collect, export_file, verify
from boardproof.engine import Engine
from boardproof.project import Project, canonical, digest
from boardproof.rpc import Client, serve
from boardproof_harness.policy import example_gate

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "rev-b"


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = self.base / "project"
        shutil.copytree(EXAMPLE, path, ignore=shutil.ignore_patterns(".boardproof", "compile_commands.json"))
        self.project = Project(path)
        self.project_id = self.project.manifest["project_id"]
        self.state = self.base / "state"

    @contextmanager
    def bench(self, state=None):
        with closing(Engine(self.project, state or self.state)) as engine, serve(engine, 0) as port:
            yield engine, Client(port)

    def run_case(self, client, build="baseline", fault="none", gate=None):
        request = self.project.request(build, fault, build + "-" + fault, gate)
        return client.wait(client.call("SubmitScenario", request)["run_id"])

    def pair(self, client):
        baseline = self.run_case(client)
        candidate = self.run_case(client, "candidate", gate=example_gate(baseline))
        return baseline, candidate

    def test_export_uses_pinned_snapshots_after_restart(self):
        with self.bench() as (_, client):
            old, fixed = self.pair(client)
            initial = collect(client, self.project_id, fixed["run_id"])
        self.project.path("sim/candidate.image.json").write_text("new local image")
        manifest = self.project.manifest
        manifest["toolchain"]["target"] = "AnotherTarget"
        self.project.path("board-project.manifest.json").write_text(json.dumps(manifest))
        self.project = Project(self.project.root)
        with self.bench() as (_, client):
            filename = self.base / "archived.boardproof.json"
            receipt = export_file(client, self.project_id, fixed["run_id"], filename)
            with self.assertRaises(grpc.RpcError) as error:
                collect(client, "unrelated-project", fixed["run_id"])
            self.assertEqual(error.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        saved = json.loads(filename.read_text("utf-8"))
        self.assertEqual(saved, initial)
        summary = verify(saved, receipt["sha256"])
        self.assertEqual(summary["verification"], "VERIFIED")
        self.assertEqual([(r["run_id"], r["verdict"]) for r in summary["runs"]],
                         [(fixed["run_id"], "PASS"), (old["run_id"], "FIRMWARE_FAIL")])
        self.assertEqual(len(saved["payload"]["artifacts"]), 4)

    def test_checksum_and_replay_detect_inconsistent_changes(self):
        with self.bench() as (_, client):
            old, fixed = self.pair(client)
            original = collect(client, self.project_id, fixed["run_id"])
        with self.assertRaisesRegex(ValueError, "supplied digest"):
            verify(original, "0" * 64)
        for change, expected in [("checksum", "checksum"), ("value", "verdict"), ("nonce", "Boot response"),
                                 ("clock", "Timing origin"), ("wal", "confirmed stimulus"), ("blob", "artifact SHA"),
                                 ("gate", "Evidence event"), ("missing", "Invalid evidence reference")]:
            with self.subTest(change=change):
                doc = copy.deepcopy(original)
                payload = doc["payload"]
                entry = payload["runs"][fixed["run_id"]]
                result = entry["result"]
                if change == "checksum":
                    doc["sha256"] = "0" * 64
                elif change == "value":
                    next(e for e in result["events"] if e["kind"] == "sample")["value"] = -1
                elif change == "nonce":
                    entry["inputs"]["boot_nonce"] = "0" * 32
                elif change == "clock":
                    result["peer_ready_at"] += 1
                elif change == "wal":
                    entry["actions"].pop()
                elif change == "blob":
                    payload["artifacts"][result["model_sha256"]] = "YQ=="
                elif change == "gate":
                    request = entry["inputs"]["request"]
                    request["gate"]["evidence_refs"][0]["event_ids"] = ["missing"]
                    result["request_digest"] = digest(canonical([result["manifest_sha256"], request]))
                else:
                    del payload["runs"][old["run_id"]]
                if change != "checksum":
                    doc["sha256"] = digest(canonical(payload))
                with self.assertRaisesRegex(ValueError, expected):
                    verify(doc)

    def test_legacy_database_keeps_its_results_and_reports_evidence_gaps(self):
        with self.bench() as (_, client):
            old = self.run_case(client)
        with closing(sqlite3.connect(self.state / "runs.db")) as db, db:
            db.execute("DROP TABLE run_inputs")  # Recreate the pre-snapshot on-disk layout.
        with self.bench() as (_, client):
            self.assertEqual(self.run_case(client)["run_id"], old["run_id"])
            doc = collect(client, self.project_id, old["run_id"])
            with self.assertRaises(grpc.RpcError) as rejected:
                self.run_case(client, "candidate", gate=example_gate(old))
            self.assertEqual(rejected.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
            self.assertIn("complete v2 baseline", rejected.exception.details())
        self.assertIsNone(doc["payload"]["runs"][old["run_id"]]["inputs"])
        summary = verify(doc)
        self.assertEqual(summary["verification"], "PARTIAL")
        self.assertEqual([gap["run_id"] for gap in summary["gaps"]], [old["run_id"]])

    def test_active_run_cannot_replace_an_existing_export(self):
        started, release = threading.Event(), threading.Event()
        with self.bench() as (engine, client):
            def hold():
                started.set()
                release.wait(5)
            engine.bench.after_power = hold
            run = client.call("SubmitScenario", self.project.request("baseline", "none", "active"))
            path = self.base / "previous.json"
            path.write_bytes(b"previous export")
            try:
                self.assertTrue(started.wait(2))
                with self.assertRaises(grpc.RpcError) as error:
                    export_file(client, self.project_id, run["run_id"], path)
                self.assertEqual(error.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
                self.assertEqual(path.read_bytes(), b"previous export")
            finally:
                release.set()
            client.wait(run["run_id"])

    def test_offline_replays_precheck_and_channel_failures(self):
        for fault, expected in [("bridge_disconnect", "RIG_FAULT"), ("cdc_disconnect", "INCONCLUSIVE"),
                                ("old_active", "ACTIVE_IMAGE_MISMATCH"), ("boot_reset", "FIRMWARE_FAIL"),
                                ("aux_replay", "FIRMWARE_FAIL")]:
            with self.subTest(fault=fault), self.bench(self.base / fault) as (_, client):
                run = self.run_case(client, fault=fault)
                doc = collect(client, self.project_id, run["run_id"])
                self.assertEqual(verify(doc)["runs"][0], {"run_id": run["run_id"], "check": "REPLAYED",
                                                          "verdict": expected})
