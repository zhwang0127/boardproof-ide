from importlib.resources import files


RULES = ("写驱动前查 SVD，寄存器和引脚结论标注来源。"
         "先用可区分的测量排除故障假设，再验证补丁。"
         "保留栈、DMA 与中断分析的证据缺口。模拟结果仅适用于夹具。")


def context(manifest, health, symptom=""):
    playbook = {"i2c_recovery": "i2c_recovery.md", "hardfault": "hardfault.md"}.get(symptom)
    return {"rules": RULES, "project": manifest["project_id"], "mcu": manifest["mcu"],
            "revision": manifest["eda_design"]["design_revision"], "rig": health,
            "playbook": files("boardproof_playbooks").joinpath(playbook).read_text("utf-8") if playbook else None}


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


def example_gate(run):
    event = next(e for e in run["events"] if e["kind"] == "peer_ready")
    return {"evidence_refs": [{"run_id": run["run_id"], "channel": event["channel"],
                               "window_ms": [0, run["deadline_ms"] + event["at_ms"]],
                               "event_ids": [event["id"]]}],
            "discriminating_predictions": [
                {"hypothesis": "Subscription state was lost", "expected": "Peer is ready but report_out stays silent"},
                {"hypothesis": "Collection bridge was lost", "expected": "Independent heartbeat continues while the bridge disconnects"}]}
