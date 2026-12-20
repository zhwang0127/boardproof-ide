import asyncio
import copy
import json
import multiprocessing
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from boardproof.engine import Engine, Conflict
from boardproof.evidence import collect, verify
from boardproof.project import Project
from boardproof.rpc import Client, serve
from boardproof.simulator import Capture, VirtualBench, judge, precheck
from boardproof_harness.policy import example_gate
from boardproof_knowledge.readers import import_keil, query_svd, stack_report
from crash_driver import run_until_killed

HERE = Path(__file__).resolve().parent
EXAMPLE = HERE.parents[1] / "examples" / "rev-b"


class ReconnectTests(unittest.TestCase):
    def setUp(self):
        self.project = Project(EXAMPLE)
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = self.enterContext(closing(Engine(self.project, self.state)))
        port = self.enterContext(serve(self.engine, 0))
        self.client = Client(port)

    def run_case(self, build="baseline", fault="none", gate=None):
        req = self.project.request(build, fault, build + fault, gate)
        receipt = self.client.call("SubmitScenario", req)
        return self.client.wait(receipt["run_id"])

    def test_01_old_firmware(self):
        r = self.run_case()
        self.assertEqual((r["verdict"], r["observed_build_id"], r["evidence_status"]),
                         ("FIRMWARE_FAIL", "sensor-r1", "COMPLETE"))
        self.assertEqual(r["events"][-1]["at_ms"] - r["peer_ready_at"], 8000)
        self.assertGreater(r["channel_health"]["aux_debug"]["daemon_ringbuffer_dropped_bytes"], 0)

    def test_02_candidate(self):
        old = self.run_case()
        r = self.run_case("candidate", gate=example_gate(old))
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["challenge"], [e["value"] for e in r["events"] if e["kind"] == "sample"])
        self.assertEqual(r["channel_health"]["report_out"]["disconnect_events"], 0)

    def test_03_external_bridge(self):
        r = self.run_case(fault="bridge_disconnect")
        self.assertEqual((r["verdict"], r["rig_disposition"]), ("RIG_FAULT", "OFFLINE_MANUAL_INTERVENTION"))
        with self.assertRaises(Conflict):
            self.engine.submit(self.project.request("baseline", "none", "next"))

    def test_04_cdc_without_corroboration(self):
        r = self.run_case(fault="cdc_disconnect")
        self.assertEqual((r["verdict"], r["evidence_status"]), ("INCONCLUSIVE", "INSUFFICIENT"))

    def test_06_aux_replay(self):
        r = self.run_case("candidate", "aux_replay", example_gate(self.run_case()))
        self.assertEqual(r["challenge"], [e["value"] for e in r["events"] if e["channel"] == "aux_debug"])
        self.assertEqual(r["verdict"], "FIRMWARE_FAIL")

    def test_gate_crosschecks_channel_window_and_event(self):
        gate = example_gate(self.run_case())
        for field, value in [("channel", "aux_debug"), ("window_ms", [0, 1]), ("event_ids", ["absent"])]:
            bad = copy.deepcopy(gate)
            bad["evidence_refs"][0][field] = value
            with self.assertRaises(ValueError):
                self.engine.submit(self.project.request("candidate", "none", "bad", bad))
        bad = copy.deepcopy(gate)
        bad["discriminating_predictions"] *= 0
        with self.assertRaises(ValueError):
            self.project.request("candidate", "none", "bad", bad)

    def test_idempotency_and_conflict(self):
        req = self.project.request("baseline", "none", "same")
        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(lambda _: self.engine.submit(req)["run_id"], range(12)))
        self.assertEqual(len(set(ids)), 1)
        with self.assertRaises(Conflict):
            self.engine.submit(dict(req, fault="boot_reset"))
        self.client.wait(ids[0])
        self.assertEqual(self.engine.db.execute("SELECT count(*) FROM actions").fetchone()[0], 3)

    def test_rig_lock_and_pinned_artifacts(self):
        ready, release = threading.Event(), threading.Event()
        def pause():
            ready.set()
            release.wait(3)
        self.engine.bench.after_power = pause
        try:
            submission = self.engine.submit(self.project.request("baseline", "none", "first"))
            self.assertTrue(ready.wait(2))
            with self.assertRaises(Conflict):
                self.engine.submit(self.project.request("baseline", "none", "busy"))
            with self.assertRaises(Conflict):
                Engine(self.project, self.state)
            self.assertEqual(self.engine.db.execute("SELECT count(*) FROM artifacts").fetchone()[0], 2)
        finally:
            release.set()
        self.client.wait(submission["run_id"])

    def test_precheck_stops_stimulus(self):
        for fault, verdict in [("old_active", "ACTIVE_IMAGE_MISMATCH"), ("boot_reset", "FIRMWARE_FAIL")]:
            r = self.run_case(fault=fault)
            self.assertEqual(r["verdict"], verdict)
            self.assertIsNone(r["peer_ready_at"])
            self.assertFalse(any(e["kind"] == "peer_ready" for e in r["events"]))
        self.assertEqual(self.engine.db.execute("SELECT count(*) FROM actions").fetchone()[0], 0)

    def test_identity_and_artifact_mismatch(self):
        req = self.project.request("baseline", "none", "mismatch")
        with self.assertRaises(ValueError):
            self.engine.submit(dict(req, symbols_sha256="0" * 64))
        self.engine.bench.identity["board_revision"] = "Rev.C"
        self.assertEqual(self.engine.health()["conflicts"][0]["field"], "rig.board_revision")
        with self.assertRaises(Conflict):
            self.engine.submit(req)

    def test_late_data_and_untrusted_boot_reply(self):
        capture = Capture()
        capture.add("report_out", 8101, "sample", 42)
        capture.add("rig", 8102, "capture_closed")
        self.assertEqual(judge(capture, [42], 100, 8000)[0], "FIRMWARE_FAIL")
        capture.add("report_out", 1, "boot_response", {"nonce": "stale", "build_id": "r2"})
        self.assertEqual(precheck(capture, "fresh", "r2")[1][0], "INCONCLUSIVE")

    def test_official_mcp_client(self):
        async def check():
            params = StdioServerParameters(command=sys.executable, args=[
                "-m", "boardproof.cli", "mcp", "--project", str(EXAMPLE), "--port", str(self.client.port)])
            async with stdio_client(params) as pipes, ClientSession(*pipes) as session:
                await session.initialize()
                tools = {t.name for t in (await session.list_tools()).tools}
                self.assertTrue({"submit_scenario", "get_run_result", "inspect_rig_health"} <= tools)
                request = self.project.request("baseline", "none", "via-mcp")
                result = await session.call_tool("submit_scenario", {"request": request})
                self.assertFalse(result.isError)
                receipt = json.loads(result.content[0].text)
                self.client.wait(receipt["run_id"])
                response = await session.call_tool("get_run_result", receipt)
                self.assertEqual(json.loads(response.content[0].text)["verdict"], "FIRMWARE_FAIL")
                checked = await session.call_tool("verify_run_evidence", receipt)
                self.assertFalse(checked.isError)
                self.assertEqual(json.loads(checked.content[0].text)["verification"], "VERIFIED")
                old = self.client.wait(receipt["run_id"])
                plan = await session.call_tool("prepare_scenario", {
                    "build": "candidate", "fault": "none", "idempotency_key": "mcp-fix",
                    "gate": example_gate(old),
                })
                self.assertFalse(plan.isError)
                prepared = json.loads(plan.content[0].text)
                self.assertEqual(prepared, self.project.request("candidate", "none", "mcp-fix", example_gate(old)))
                invalid = copy.deepcopy(prepared)
                invalid["gate"]["evidence_refs"][0]["window_ms"] = [100, 101]
                rejected = await session.call_tool("submit_scenario", {"request": invalid})
                self.assertTrue(rejected.isError)
                submitted = await session.call_tool("submit_scenario", {"request": prepared})
                self.assertFalse(submitted.isError)
                trial = self.client.wait(json.loads(submitted.content[0].text)["run_id"])
                self.assertEqual(trial["reason_code"], "SEQUENCE_RECEIVED")
        asyncio.run(check())


class RecoveryTests(unittest.TestCase):
    def test_05_kill_during_power_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            project = Project(EXAMPLE)
            # A spawn Process owns the actual Python worker handle, including in a Windows venv.
            ctx = multiprocessing.get_context("spawn")
            effect_recorded = ctx.Event()
            child = ctx.Process(target=run_until_killed, args=(EXAMPLE, state, effect_recorded))
            child.start()
            counter = state / "fixture-power-counter"
            try:
                self.assertTrue(effect_recorded.wait(15), "Fixture power action was not recorded")
            finally:
                child.kill()
                child.join(timeout=5)
                self.assertFalse(child.is_alive(), "Fixture worker still owns the state directory")
                child.close()
            for _ in range(2):
                with closing(Engine(project, state)) as engine:
                    receipt = engine.submit(project.request("baseline", "none", "crash-test"))
                    result = engine.get(receipt["run_id"])
                    self.assertEqual(result["rig_disposition"], "UNKNOWN_PAUSED")
                    self.assertEqual(result["verdict"], "INCONCLUSIVE")
                    self.assertEqual(counter.read_bytes(), b"1\n")
                    with serve(engine, 0) as port:
                        proof = collect(Client(port), project.manifest["project_id"], receipt["run_id"])
                        self.assertEqual(verify(proof)["verification"], "PARTIAL")
                        self.assertEqual(proof["payload"]["runs"][receipt["run_id"]]["actions"],
                                         ["INTENT_RECORDED", "EXECUTING"])
                    with self.assertRaises(Conflict):
                        engine.submit(project.request("baseline", "none", "new"))


class ImportTests(unittest.TestCase):
    def test_import_and_register_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "compile_commands.json"
            result = import_keil(EXAMPLE / "MDK-ARM/sensor.uvprojx", "armclang", target, "RevB")
            command = json.loads(target.read_text())[0]
            self.assertEqual(result["device"], "STM32F407VGT6")
            self.assertIn("-DSENSOR_RECONNECT", command["arguments"])
            self.assertTrue(Path(command["file"]).is_file())
            for compiler in ("armclang", "arm-none-eabi-gcc"):
                import_keil(EXAMPLE / "MDK-ARM/sensor.uvprojx", compiler, target, "RevB")
                self.assertEqual(json.loads(target.read_text())[0]["arguments"][0], compiler)
        facts = query_svd(Project(EXAMPLE), "SIM_SENSOR", "STATUS")["facts"]
        self.assertEqual((facts[0]["address"], facts[0]["readAction"]), ("0x1004", "clear"))
        self.assertTrue(query_svd(Project(EXAMPLE), "I2C1", "missing")["gaps"])

    def test_stack_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sensor.su"
            path.write_text("sensor.c:2:1:read\t64\tdynamic\n")
            result = stack_report(path, 512)
            self.assertIsNone(result["static_proven_bound_bytes"])
            self.assertEqual(result["observed_min_free_bytes"], 512)
            self.assertGreaterEqual(len(result["unresolved_gaps"]), 2)
