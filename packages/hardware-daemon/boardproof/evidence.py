"""Portable records for the v1 simulated reconnect experiment."""
import base64
import json
import os
import tempfile
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from boardproof_harness.policy import check_gate
from .project import canonical, digest, identity_conflicts, validate
from .simulator import Capture, RECONNECT_WINDOW_MS, judge, precheck

FORMAT = "boardproof.simulation-evidence/v1"
JOURNAL = ["INTENT_RECORDED", "EXECUTING", "CONFIRMED"]


def references(record):
    inputs = record["inputs"]
    if inputs is None or inputs["request"]["build"] != "candidate":
        return []
    return [ref["run_id"] for ref in inputs["request"]["gate"]["evidence_refs"]]


def reachable(root, lookup):
    pending, visited = [root], set()
    while pending:
        run = pending.pop()
        if run not in visited:
            record = lookup(run)
            visited.add(run)
            yield run, record
            pending.extend(references(record))


def collect(client, project_id, root):
    artifacts = {}

    def fetch(run):
        part = client.call("GetRunEvidence", {"run_id": run, "project_id": project_id})
        artifacts.update(part["artifacts"])
        return part["record"]

    runs = dict(reachable(root, fetch))
    payload = {"root_run_id": root, "runs": runs, "artifacts": artifacts}
    return {"format": FORMAT, "sha256": digest(canonical(payload)), "payload": payload}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_record(run, record, blobs, runs):
    result, inputs = record["result"], record["inputs"]
    validate("run-result", result)
    require(result["run_id"] == run, "Record ID differs from the result")
    symbols = json.loads(blobs[result["elf_sha256"]])
    require(symbols["build_id"] == result["expected_build_id"], "Pinned symbols differ from expected build")
    actions = record["actions"]
    require(actions == JOURNAL[:len(actions)], "Invalid action journal")
    completion = record["completion"]
    if completion == "legacy":
        require(inputs is None, "Unexpected snapshots on a legacy record")
        return "PARTIAL", "Original submission and boot nonce were not recorded by this daemon version"
    require(inputs is not None, "Missing submission snapshot")
    manifest, request = inputs["manifest"], inputs["request"]
    validate("manifest", manifest)
    validate("scenario", request)
    fingerprint = digest(canonical(manifest))
    require(fingerprint == result["manifest_sha256"], "Manifest digest mismatch")
    require(digest(canonical([fingerprint, request])) == result["request_digest"], "Request digest mismatch")
    require(request["project_id"] == manifest["project_id"] == result["project_id"], "Project identity mismatch")
    require(manifest["eda_design"]["design_revision"] == result["design_revision"], "Board revision mismatch")
    require(not identity_conflicts(manifest, inputs["rig_identity"]), "Captured rig identity conflicts with manifest")
    for field in ("elf_sha256", "flash_image_sha256"):
        require(request[field] == result[field], f"Submitted artifact differs: {field}")
    if request["build"] == "candidate":
        check_gate(request["gate"], fingerprint, lambda key: runs[key]["result"])
    if completion in {"daemon_restart", "adapter_error"}:
        disposition = "UNKNOWN_PAUSED"
        if completion == "daemon_restart" and actions != JOURNAL[:2]:
            disposition = "DIRTY_NEEDS_RECOVERY"
        require((result["verdict"], result["evidence_status"], result["rig_disposition"]) ==
                ("INCONCLUSIVE", "PARTIAL", disposition), "Interrupted result disagrees with journal")
        return "PARTIAL", "Interrupted capture; journal and disposition checked"
    capture = Capture(result["events"], result["channel_health"])
    events = capture.events
    require(len({e["id"] for e in events}) == len(events), "Duplicate event ID")
    times = [e["at_ms"] for e in events]
    require(times == sorted(times), "Events are out of order")
    require(result["deadline_ms"] == RECONNECT_WINDOW_MS, "Unexpected response window")
    observed, outcome = precheck(capture, inputs["boot_nonce"], result["expected_build_id"])
    require(observed == result["observed_build_id"], "Boot response does not match the recorded build")
    ready = capture.peer_ready_at
    require(ready == result["peer_ready_at"], "Timing origin differs from peer_ready event")
    if outcome is None:
        require(actions == JOURNAL, "Missing confirmed stimulus")
        outcome = judge(capture, result["challenge"], ready, result["deadline_ms"])
    else:
        require(not actions and ready is None, "Stimulus recorded despite failed precheck")
    actual = tuple(result[k] for k in ("verdict", "evidence_status", "rig_disposition", "reason"))
    require(actual == outcome, "Offline verdict differs from the recorded result")
    return "REPLAYED", None


def verify(document, expected_sha256=None):
    validate("evidence", document)
    payload = document["payload"]
    sha = digest(canonical(payload))
    require(sha == document["sha256"], "Evidence checksum mismatch")
    if expected_sha256 is not None:
        require(sha == expected_sha256.lower(), "Evidence differs from the supplied digest")
    root, runs = payload["root_run_id"], payload["runs"]
    blobs = {}
    for key, value in payload["artifacts"].items():
        blob = base64.b64decode(value, validate=True)
        require(digest(blob) == key, "Pinned artifact SHA-256 mismatch")
        blobs[key] = blob
    summary, gaps = [], []
    try:
        root_result = runs[root]["result"]
        for run, record in reachable(root, runs.__getitem__):
            result = record["result"]
            require(result["manifest_sha256"] == root_result["manifest_sha256"], "Mixed project revisions")
            status, gap = check_record(run, record, blobs, runs)
            summary.append({"run_id": run, "verdict": result["verdict"], "check": status})
            if gap:
                gaps.append({"run_id": run, "reason": gap})
        require(len(summary) == len(runs), "Bundle contains unrelated runs")
        tuple(TopologicalSorter({k: references(v) for k, v in runs.items()}).static_order())
        used = {r["result"][field] for r in runs.values() for field in ("elf_sha256", "flash_image_sha256")}
        require(used == set(blobs), "Artifact set differs from run references")
    except (KeyError, TypeError, IndexError, CycleError) as exc:
        raise ValueError(f"Invalid evidence reference or record: {exc}") from exc
    return {"verification": "PARTIAL" if gaps else "VERIFIED", "domain": "simulation", "sha256": sha,
            "root_run_id": root, "runs": summary, "gaps": gaps}


def export_file(client, project_id, run_id, destination):
    document = collect(client, project_id, run_id)
    summary = verify(document)
    path = Path(destination).resolve()
    # Serialize alongside the destination so replacement is atomic on its filesystem.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".evidence-", delete=False) as temp:
        staged = Path(temp.name)
    try:
        staged.write_text(json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n", "utf-8")
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    return {**summary, "file": str(path)}
