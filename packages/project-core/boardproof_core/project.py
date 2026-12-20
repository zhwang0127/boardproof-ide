"""Project inputs and the only supported simulation artifact pair."""
import json
from dataclasses import dataclass
from pathlib import Path

from .contracts import MODEL, canonical, digest, validate


@dataclass(frozen=True)
class ModelArtifacts:
    symbols: bytes
    image: bytes

    def build_id(self):
        """Never interpret a native ELF or raw BIN as simulated firmware."""
        try:
            symbols, image = json.loads(self.symbols), json.loads(self.image)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("Expected simulation JSON symbols and model") from exc
        if (not isinstance(symbols, dict) or not isinstance(symbols.get("build_id"), str)
                or not symbols["build_id"].strip() or not isinstance(symbols.get("symbols"), list)
                or not symbols["symbols"] or not all(isinstance(s, str) and s.strip() for s in symbols["symbols"])):
            raise ValueError("Invalid simulation symbols")
        if not isinstance(image, dict) or not isinstance(image.get("resubscribe"), bool):
            raise ValueError("Invalid simulation model: expected boolean resubscribe")
        if image.get("build_id") != symbols["build_id"]:
            raise ValueError("Simulation model and symbols have different build IDs")
        return symbols["build_id"]

    def digests(self):
        return {"symbols_sha256": digest(self.symbols), "model_sha256": digest(self.image)}


class Project:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.manifest = json.loads(self.path("board-project.manifest.json").read_text("utf-8"))
        validate("manifest", self.manifest)
        self.fingerprint = digest(canonical(self.manifest))

    def check_manifest(self):
        """Long-lived MCP and daemon sessions must not mix updated files with stale intent."""
        current = json.loads(self.path("board-project.manifest.json").read_text("utf-8"))
        if current != self.manifest or digest(canonical(current)) != self.fingerprint:
            raise ValueError("Project manifest changed. Reopen the project and restart the daemon.")

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError(f"Path outside project: {relative}")
        return path

    def artifacts(self, build):
        if build not in {"baseline", "candidate"}:
            raise ValueError("Unknown simulation build")
        try:
            return ModelArtifacts(self.path(f"sim/{build}.symbols.json").read_bytes(),
                                  self.path(f"sim/{build}.image.json").read_bytes())
        except FileNotFoundError as exc:
            raise ValueError(f"Missing simulation artifact: {exc.filename}") from exc

    def request(self, build, fault, key, gate=None):
        self.check_manifest()
        artifacts = self.artifacts(build)
        artifacts.build_id()
        request = {**MODEL, "idempotency_key": key, "project_id": self.manifest["project_id"],
                   "manifest_sha256": self.fingerprint, "build": build, "fault": fault, **artifacts.digests()}
        if gate is not None:
            request["gate"] = gate
        validate("scenario", request)
        return request
