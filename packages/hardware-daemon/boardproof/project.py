import hashlib
import json
from functools import cache
from importlib.resources import files
from pathlib import Path

from jsonschema import Draft202012Validator


@cache
def validator(name):
    schema = files("boardproof_contracts").joinpath(f"{name}.schema.json").read_text("utf-8")
    return Draft202012Validator(json.loads(schema))


def validate(name, value):
    error = next(validator(name).iter_errors(value), None)
    if error:
        raise ValueError(f"{name}.{error.json_path}: {error.message}")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def identity_conflicts(manifest, observed):
    binding = manifest["active_rig_binding"]
    revision = manifest["eda_design"]["design_revision"]
    checks = {"manifest.board_revision": (revision, binding["connected_board_revision"]),
              "rig.board_revision": (revision, observed.get("board_revision")),
              "rig.board_serial": (binding["board_serial"], observed.get("board_serial")),
              "rig.rig_id": (binding["rig_id"], observed.get("rig_id")),
              "probe.device_id": (manifest["mcu"]["device_id"], observed.get("device_id"))}
    return [{"field": field, "expected": a, "observed": b} for field, (a, b) in checks.items() if a != b]


class Project:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.manifest = json.loads(self.path("board-project.manifest.json").read_text("utf-8"))
        validate("manifest", self.manifest)
        self.fingerprint = digest(canonical(self.manifest))

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError(f"Path outside project: {relative}")
        return path

    def artifacts(self, build):
        if build not in {"baseline", "candidate"}:
            raise ValueError("Unknown simulation build")
        return (self.path(f"sim/{build}.symbols.json").read_bytes(),
                self.path(f"sim/{build}.image.json").read_bytes())

    def request(self, build, fault, key, gate=None):
        symbols, image = self.artifacts(build)
        request = dict(idempotency_key=key, project_id=self.manifest["project_id"],
                       build=build, fault=fault, elf_sha256=digest(symbols),
                       flash_image_sha256=digest(image))
        if gate is not None:
            request["gate"] = gate
        validate("scenario", request)
        return request
