from mcp.server.fastmcp import FastMCP

from boardproof_harness.policy import RULES, context
from boardproof_knowledge.readers import query_svd
from .evidence import collect, verify


def start(project, client):
    server = FastMCP("BoardProof", instructions=RULES + " Start with inspect_rig_health and project_context.")

    @server.tool()
    def inspect_rig_health() -> dict:
        """Read simulated rig identity checks, active lease and disposition."""
        return client.project_health(project)

    @server.tool()
    def submit_scenario(request: dict) -> dict:
        """Submit a schema-validated, idempotent reconnect experiment."""
        client.project_health(project)
        return client.call("SubmitScenario", request)

    @server.tool()
    def get_run_result(run_id: str) -> dict:
        """Read phase, evidence, channel counters and a completed run's verdict."""
        client.project_health(project)
        return client.call("GetRunResult", {"run_id": run_id})

    @server.tool()
    def verify_run_evidence(run_id: str) -> dict:
        """Recheck a completed simulated run and its cited baselines from pinned records."""
        return verify(collect(client, project.manifest["project_id"], run_id))

    @server.tool()
    def prepare_scenario(build: str, fault: str, idempotency_key: str, gate: dict | None = None) -> dict:
        """Hash the local simulation artifacts and prepare a request for review."""
        return project.request(build, fault, idempotency_key, gate)

    @server.tool()
    def query_register_svd(peripheral: str, register: str) -> dict:
        """Inspect an explicit register definition, including readAction and evidence gaps."""
        return query_svd(project, peripheral, register)

    @server.tool()
    def project_context(symptom: str = "") -> dict:
        """Compose project rules, live rig facts and an optional i2c_recovery or hardfault playbook."""
        return context(project.manifest, inspect_rig_health(), symptom)

    server.run(transport="stdio")
