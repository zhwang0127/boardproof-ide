from mcp.server.fastmcp import FastMCP

from boardproof_harness.policy import RULES, context
from boardproof_knowledge.readers import query_svd
from boardproof_core.application import ProjectCore


def start(core: ProjectCore):
    project = core.project
    server = FastMCP("BoardProof", instructions=RULES + " Start with inspect_rig_health and project_context.")

    @server.tool()
    def inspect_rig_health() -> dict:
        """Read simulated rig identity checks, active lease and disposition."""
        return core.health()

    @server.tool()
    def submit_scenario(request: dict) -> dict:
        """Submit a schema-validated, idempotent reconnect experiment."""
        return core.submit(request)

    @server.tool()
    def get_run_result(run_id: str) -> dict:
        """Read phase, evidence, channel counters and a completed run's verdict."""
        return core.result(run_id)

    @server.tool()
    def verify_run_evidence(run_id: str) -> dict:
        """Recheck a completed simulated run and its cited baselines from pinned records."""
        return core.verify_run(run_id)

    @server.tool()
    def prepare_scenario(build: str, fault: str, idempotency_key: str, gate: dict | None = None) -> dict:
        """Prepare a v2 JSON model plan. A candidate cites a complete baseline via rig.peer_ready
        over the full 8000 ms window. Each discriminating_predictions item needs hypothesis,
        expected and condition {observable: report_link_lost or report_sample_seen,
        equals: boolean}. Predict opposite values for the same observable.
        """
        return core.prepare(build, fault, idempotency_key, gate)

    @server.tool()
    def discover_devices() -> dict:
        """List physical ST-Link probes and serial port metadata. Does not attach or reset."""
        from .stlink import devices
        return devices()

    @server.tool()
    def query_board_pads(net: str | None = None, ref: str | None = None, trace: str | None = None) -> dict:
        """Read the configured project PCB, filter by net or reference, or trace U3.1 to all peers."""
        from boardproof_knowledge.pcb import board
        return board(project, net=net, ref=ref, trace=trace)

    @server.tool()
    def check_arm_build(build_id: str) -> dict:
        """Emulate an already pinned Rev.B Keil image from this project. No rebuild or hardware access."""
        from boardproof_core.arm import check_arm
        from .arm import execute
        return check_arm(project, execute, build_id=build_id)

    @server.tool()
    def query_register_svd(peripheral: str, register: str) -> dict:
        """Inspect an explicit register definition, including readAction and evidence gaps."""
        return query_svd(project, peripheral, register)

    @server.tool()
    def project_context(symptom: str = "") -> dict:
        """Compose project rules, live rig facts and an optional i2c_recovery or hardfault playbook."""
        return context(project.manifest, inspect_rig_health(), symptom)

    server.run(transport="stdio")
