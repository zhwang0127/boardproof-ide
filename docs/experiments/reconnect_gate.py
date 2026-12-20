"""Compare a relevant reconnect failure and an unrelated boot failure on a temporary rig."""
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import grpc

from boardproof.engine import Engine
from boardproof.evidence import collect, verify
from boardproof.project import Project
from boardproof.rpc import Client, serve

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "rev-b"


def check_gate(client, project, fault):
    request = project.request("baseline", fault, f"baseline-{fault}")
    failed = client.wait(client.call("SubmitScenario", request)["run_id"])
    if failed["verdict"] != "FIRMWARE_FAIL":
        raise RuntimeError(f"Unexpected baseline for {fault}: {failed['verdict']}")
    event_kind = "reset_loop" if fault == "boot_reset" else "peer_ready"
    event = next(e for e in failed["events"] if e["kind"] == event_kind)
    result = {"fault": fault, "baseline": failed["verdict"],
              "baseline_events": [e["kind"] for e in failed["events"]],
              "peer_ready_at": failed["peer_ready_at"]}

    # Hold predictions constant. Both references name real events in the correct window.
    gate = {
        "evidence_refs": [{
            "run_id": failed["run_id"], "channel": event["channel"],
            "window_ms": [0, failed["events"][-1]["at_ms"]], "event_ids": [event["id"]],
        }],
        "discriminating_predictions": [
            {"hypothesis": "Lost subscription", "expected": "Healthy report channel stays silent after peer_ready"},
            {"hypothesis": "Lost bridge", "expected": "Bridge disconnects while an independent heartbeat continues"},
        ],
    }
    if failed.get("scenario") == "sensor-reconnect/v2":
        for prediction, lost in zip(gate["discriminating_predictions"], (False, True)):
            prediction["condition"] = {"observable": "report_link_lost", "equals": lost}
    candidate = project.request("candidate", "none", f"candidate-{fault}", gate)
    try:
        accepted = client.call("SubmitScenario", candidate)
    except grpc.RpcError as error:
        if error.code() != grpc.StatusCode.INVALID_ARGUMENT or fault != "boot_reset":
            raise
        return {**result, "gate": "rejected", "reason": error.details()}
    run_id = accepted["run_id"]
    run = client.wait(run_id)
    bundle = collect(client, project.manifest["project_id"], run_id)
    return {**result, "gate": "accepted", "candidate": run["verdict"],
            "verification": verify(bundle)["verification"]}


if __name__ == "__main__":
    project = Project(EXAMPLE)
    with TemporaryDirectory(prefix="boardproof-gate-") as state:
        with closing(Engine(project, state)) as engine, serve(engine, 0) as port:
            client = Client(port)
            rows = [check_gate(client, project, fault) for fault in ("none", "boot_reset")]
    print(json.dumps(rows, indent=2))
