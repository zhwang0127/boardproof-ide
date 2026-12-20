"""Frozen simulation-evidence/v1 rules. Never used to admit a new run."""
RECONNECT_WINDOW_MS = 8000


def check_gate(gate, manifest_digest, lookup):
    predictions = gate["discriminating_predictions"]
    for field in ("hypothesis", "expected"):
        values = [p[field].strip().casefold() for p in predictions]
        if not all(values) or len(set(values)) < 2:
            raise ValueError("Provide distinct hypotheses and predicted observations")
    for ref in gate["evidence_refs"]:
        run = lookup(ref["run_id"])
        if run.get("manifest_sha256") != manifest_digest or run.get("verdict") != "FIRMWARE_FAIL":
            raise ValueError("Evidence must reference a failed run of this project revision")
        start, end = ref["window_ms"]
        ids = {e["id"] for e in run["events"] if e["channel"] == ref["channel"]
               and start <= e["at_ms"] <= end}
        if not set(ref["event_ids"]).issubset(ids):
            raise ValueError("Evidence event, channel or time window does not match the run")


def precheck(capture, nonce, expected):
    if any(e["kind"] == "reset_loop" for e in capture.events):
        return None, ("FIRMWARE_FAIL", "COMPLETE", "READY", "Repeated resets during startup")
    for event in capture.events:
        if event["channel"] == "report_out" and event["kind"] == "boot_response":
            reply = event["value"]
            if reply["nonce"] == nonce:
                if reply["build_id"] == expected:
                    return expected, None
                return reply["build_id"], ("ACTIVE_IMAGE_MISMATCH", "COMPLETE", "READY", "Active build differs")
    return None, ("INCONCLUSIVE", "INSUFFICIENT", "READY", "No fresh boot response")


def judge(capture, challenge, ready, window):
    health = capture.health["report_out"]
    if health["disconnect_events"] or health["daemon_ringbuffer_dropped_bytes"]:
        alive = any(e["kind"] == "independent_heartbeat" and e["channel"] == "rig" for e in capture.events)
        external = any(e["kind"] == "disconnect" and e["value"] == "bridge_disconnect"
                       and e["channel"] == "report_out" for e in capture.events)
        if alive and external:
            return "RIG_FAULT", "PARTIAL", "OFFLINE_MANUAL_INTERVENTION", "External bridge lost while target was alive"
        return "INCONCLUSIVE", "INSUFFICIENT", "OFFLINE_MANUAL_INTERVENTION", "Required channel unavailable"
    if ready is None:
        return "INCONCLUSIVE", "INSUFFICIENT", "READY", "Peer readiness was not observed"
    samples = [e["value"] for e in capture.events if e["channel"] == "report_out"
               and e["kind"] == "sample" and ready <= e["at_ms"] <= ready + window]
    if samples == challenge:
        return "PASS", "COMPLETE", "READY", "Ordered fresh samples arrived on report_out"
    closed = any(e["channel"] == "rig" and e["kind"] == "capture_closed" and e["at_ms"] >= ready + window
                 for e in capture.events)
    if not closed:
        return "INCONCLUSIVE", "PARTIAL", "READY", "Observation ended before deadline"
    return "FIRMWARE_FAIL", "COMPLETE", "READY", "Required sequence missing at peer-ready deadline"
