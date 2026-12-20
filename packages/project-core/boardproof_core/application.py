"""Shared use cases for CLI, workbench and MCP. The bench owns admission and execution."""
from typing import Protocol

from .contracts import MODEL, validate
from .evidence import collect, export_file, verify
from .gate import check_gate, example_gate
from .project import Project


class Bench(Protocol):
    def call(self, method: str, payload: dict | None = None) -> dict: ...
    def wait(self, run_id: str) -> dict: ...


class ProjectCore:
    def __init__(self, project: Project, bench: Bench):
        self.project = project
        self.bench = bench
        self.project_id = project.manifest["project_id"]

    def health(self):
        health = self.bench.call("InspectRigHealth")
        if health["manifest_sha256"] != self.project.fingerprint or health["project_id"] != self.project_id:
            raise ValueError("Daemon is serving a different project manifest")
        return health

    def result(self, run_id):
        self.health()
        return self.bench.call("GetRunResult", {"run_id": run_id})

    def prepare(self, build, fault, key, gate=None):
        return self.project.request(build, fault, key, gate)

    def submit(self, request):
        validate("scenario", request)
        if request["project_id"] != self.project_id or request["manifest_sha256"] != self.project.fingerprint:
            raise ValueError("Submitted plan belongs to another project snapshot")
        health = self.health()
        if any(health.get(key) != value for key, value in MODEL.items()):
            raise ValueError("Incompatible bench. Restart the daemon with sensor-reconnect/v2 support.")
        if request["build"] == "candidate":
            gate = request["gate"]
            ids = {ref["run_id"] for ref in gate["evidence_refs"]}
            runs = {key: self.bench.call("GetRunResult", {"run_id": key}) for key in ids}
            check_gate(gate, self.project.fingerprint, runs)
        return self.bench.call("SubmitScenario", request)

    def run(self, build, fault, key, evidence=None):
        if build == "candidate" and not evidence:
            raise ValueError("Candidate needs --evidence with a completed reconnect baseline ID")
        if build != "candidate" and evidence:
            raise ValueError("Only a candidate can cite a baseline")
        gate = example_gate(self.result(evidence)) if evidence else None
        request = self.prepare(build, fault, key, gate)
        return self.bench.wait(self.submit(request)["run_id"])

    def verify_run(self, run_id):
        return verify(collect(self.bench, self.project_id, run_id))

    def export(self, run_id, destination):
        return export_file(self.bench, self.project_id, run_id, destination)
