"""Admission rules for a model candidate. A reference must describe the claimed failure."""
from .contracts import MODEL
from .reconnect import Capture, RECONNECT_WINDOW_MS, judge, report_lost


def require_baseline(run, manifest_digest):
    if (run.get("manifest_sha256") != manifest_digest or any(run.get(k) != v for k, v in MODEL.items())
            or run.get("build") != "baseline"):
        raise ValueError("Expected a matching v2 reconnect baseline")
    if run.get("reason_code") == "BOOT_RESET":
        raise ValueError("Startup reset occurred before peer_ready. A reconnect timeout is required.")
    if run.get("fault") != "none":
        raise ValueError("A fault injection cannot serve as the reconnect baseline")
    if (run.get("phase", "DONE") != "DONE" or run.get("verdict") != "FIRMWARE_FAIL"
            or run.get("evidence_status") != "COMPLETE" or run.get("reason_code") != "RECONNECT_TIMEOUT"
            or not run.get("expected_build_id") or run.get("observed_build_id") != run["expected_build_id"]):
        raise ValueError("Expected a confirmed active build and a complete reconnect timeout")
    capture = Capture(run["events"], run["channel_health"])
    ready = capture.peer_ready_at
    if (ready is None or ready != run["peer_ready_at"] or run["deadline_ms"] != RECONNECT_WINDOW_MS
            or judge(capture, run["challenge"], ready, RECONNECT_WINDOW_MS).reason_code != "RECONNECT_TIMEOUT"):
        raise ValueError("Expected peer_ready and a complete, healthy report_out observation window")
    return capture


def check_predictions(predictions):
    hypotheses = [item["hypothesis"].strip().casefold() for item in predictions]
    expected = {item["expected"].strip().casefold() for item in predictions}
    conditions = [item["condition"] for item in predictions]
    if (not all(hypotheses) or len(set(hypotheses)) != len(hypotheses) or "" in expected or len(expected) < 2
            or len({c["observable"] for c in conditions}) != 1 or {c["equals"] for c in conditions} != {False, True}):
        raise ValueError("Provide distinct hypotheses with opposing predictions for the same observable")


def check_gate(gate, manifest_digest, baselines):
    """Return observations for review. Neither matching prediction nor PASS proves a fix."""
    predictions = gate["discriminating_predictions"]
    check_predictions(predictions)
    if not gate["evidence_refs"]:
        raise ValueError("At least one reconnect baseline is required")
    checks = []
    for ref in gate["evidence_refs"]:
        run = baselines[ref["run_id"]]
        if run["run_id"] != ref["run_id"]:
            raise ValueError("Evidence reference belongs to another run")
        capture = require_baseline(run, manifest_digest)
        start, end = ref["window_ms"]
        events = {e["id"]: e for e in capture.events
                  if e["channel"] == ref["channel"] and start <= e["at_ms"] <= end}
        ready = capture.peer_ready_at
        if (ref["channel"] != "rig" or not set(ref["event_ids"]).issubset(events)
                or not any(events[key]["kind"] == "peer_ready" and events[key]["at_ms"] == ready
                           for key in ref["event_ids"])
                or end < ready + RECONNECT_WINDOW_MS):
            raise ValueError("Evidence event must cite rig.peer_ready and cover the reconnect window")
        values = {
            "report_link_lost": report_lost(capture),
            "report_sample_seen": any(e["channel"] == "report_out" and e["kind"] == "sample"
                                      and ready <= e["at_ms"] <= ready + RECONNECT_WINDOW_MS
                                      for e in capture.events),
        }
        for prediction in predictions:
            condition = prediction["condition"]
            actual = values[condition["observable"]]
            checks.append({"run_id": ref["run_id"], "hypothesis": prediction["hypothesis"],
                           "observable": condition["observable"], "predicted": condition["equals"], "actual": actual,
                           "matches": condition["equals"] == actual})
    return checks


def example_gate(run):
    capture = require_baseline(run, run["manifest_sha256"])
    event = next(e for e in capture.events if e["channel"] == "rig" and e["kind"] == "peer_ready")
    return {
        "evidence_refs": [{"run_id": run["run_id"], "channel": "rig",
                           "window_ms": [event["at_ms"], event["at_ms"] + RECONNECT_WINDOW_MS],
                           "event_ids": [event["id"]]}],
        "discriminating_predictions": [
            {"hypothesis": "Subscription state was lost", "expected": "Report link stays healthy",
             "condition": {"observable": "report_link_lost", "equals": False}},
            {"hypothesis": "Collection bridge was lost", "expected": "Report link disconnects",
             "condition": {"observable": "report_link_lost", "equals": True}},
        ],
    }
