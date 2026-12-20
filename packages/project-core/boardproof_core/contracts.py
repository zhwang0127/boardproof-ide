import hashlib
import json
from functools import cache
from importlib.resources import files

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


SCENARIO = "sensor-reconnect/v2"
MODEL = {"scenario": SCENARIO, "execution": "scenario_model", "artifact_kind": "simulation_json"}
MODEL_DIGESTS = ("symbols_sha256", "model_sha256")
LEGACY_DIGESTS = ("elf_sha256", "flash_image_sha256")


def artifact_fields(result):
    return MODEL_DIGESTS if "scenario" in result else LEGACY_DIGESTS
