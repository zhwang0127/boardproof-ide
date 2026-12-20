"""Rev.B image-level experiment. Image execution is injected, never invoked by offline replay."""
import base64
import json
import re
import uuid
from pathlib import Path, PureWindowsPath

from boardproof_knowledge.firmware import FLASH, inspect_reconnect_image
from .contracts import canonical, digest, validate
from .snapshot import check_snapshot, supported

FORMAT = "boardproof.arm-evidence/v1"
MAX_INSTRUCTIONS = 10_000
SCOPE = {"domain": "simulation", "execution": "arm_instruction", "scenario": "rev-b-subscription/v1",
         "artifact_kind": "keil_elf_bin", "cpu": "Cortex-M4", "fix_status": "NOT_ASSESSED"}
FILES = ("firmware.elf", "firmware.bin")


def inspect_build(record, manifest, build_id, blobs):
    validate("manifest", manifest)
    expected = {"build_id": build_id, "project_id": manifest["project_id"], "manifest_sha256": digest(canonical(manifest)),
                "target": "RevB", "device": "STM32F407VGT6", "design_revision": "Rev.B",
                "compiler": "armclang", "artifact_kind": SCOPE["artifact_kind"]}
    if not re.fullmatch(r"build-[a-zA-Z0-9_-]+", build_id) or any(record[k] != v for k, v in expected.items()):
        raise ValueError("Incompatible build receipt, target or project identity")
    if (manifest["mcu"]["part_number"] != record["device"] or manifest["eda_design"]["design_revision"] != "Rev.B"
            or manifest["toolchain"].get("target") != record["target"] or manifest["toolchain"]["compiler"] != "armclang"):
        raise ValueError("Build profile differs from project manifest")
    source = record.get("source_snapshot")
    if not source:
        raise ValueError("Build has no source snapshot. Rebuild with check-arm.")
    files = source["files"]
    entry = PureWindowsPath(manifest["toolchain"]["entry_file"]).as_posix()
    if (not isinstance(files, dict) or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                                         for value in files.values())
            or digest(canonical(files)) != source["sha256"] or files.get(entry) != record["keil_project_sha256"]
            or "board-project.manifest.json" not in files or not any(name.endswith(".c") for name in files)):
        raise ValueError("Source snapshot is inconsistent with the Keil project")
    for name in FILES:
        if record["artifacts"][name] != {"bytes": len(blobs[name]), "sha256": digest(blobs[name])}:
            raise ValueError(f"Build artifact mismatch: {name}")
    layout = inspect_reconnect_image(blobs["firmware.elf"], blobs["firmware.bin"])
    if record["image"] != {"machine": "ARM", "entry_address": hex(layout["reset_pc"]), "load_address": hex(FLASH)}:
        raise ValueError("Build image addresses differ from the ELF")
    return layout


def judge_arm(observation, layout, binary):
    """Only a completed reset path with a measured word can give a definitive verdict."""
    validate("arm-observation", observation)
    stop = observation["stop"]
    if stop != "WFI":
        return "INCONCLUSIVE", stop
    pc = observation["stop_pc"]
    if (pc is None or pc % 2 or not layout["reset_pc"] - 1 <= pc < layout["reset_end"]
            or binary[pc - FLASH:pc - FLASH + 2] != b"\x30\xbf"):
        return "INCONCLUSIVE", "UNEXPECTED_STOP"
    written = observation["write_pc"]
    if (not observation["writes"] or written is None or written % 2 or not FLASH <= written < FLASH + len(binary)
            or observation["steps"] <= observation["writes"]):
        return "INCONCLUSIVE", "NO_OBSERVATION"
    if observation["value"] == 1:
        return "PASS", "SUBSCRIPTION_RESTORED"
    if observation["value"] == 0:
        return "FIRMWARE_FAIL", "SUBSCRIPTION_NOT_RESTORED"
    return "INCONCLUSIVE", "INVALID_OBSERVATION"


def result_for(record, run_id, layout, observation, binary):
    verdict, reason = judge_arm(observation, layout, binary)
    return {**SCOPE, "run_id": run_id, "project_id": record["project_id"], "build_id": record["build_id"],
            "target": record["target"], "design_revision": record["design_revision"],
            "manifest_sha256": record["manifest_sha256"], "source_sha256": record["source_snapshot"]["sha256"],
            "elf_sha256": record["artifacts"]["firmware.elf"]["sha256"],
            "flash_image_sha256": record["artifacts"]["firmware.bin"]["sha256"],
            "symbol": "reconnect_observed", "symbol_address": hex(layout["symbol_address"]),
            "reset_pc": hex(layout["reset_pc"]), "verdict": verdict, "reason_code": reason,
            "evidence_status": "PARTIAL" if verdict == "INCONCLUSIVE" else "COMPLETE"}


def check_arm(project, executor, *, build_id=None, builder=None, evidence_out=None):
    from .evidence import write_document

    project.check_manifest()
    if not supported(project):
        raise ValueError("check-arm requires the Rev.B STM32F407VGT6 RevB armclang target")
    if build_id is None:
        if builder is None:
            raise ValueError("Provide a build ID or a Keil builder")
        build_id = builder(project)["build_id"]
    if not re.fullmatch(r"build-[a-zA-Z0-9_-]+", build_id):
        raise ValueError("Invalid build ID")
    folder = project.path(f".boardproof/builds/{build_id}")
    record = json.loads(project.path(folder / "build.json").read_text("utf-8"))
    # Read once. These exact bytes are checked, emulated and stored in the evidence.
    blobs = {name: project.path(folder / name).read_bytes() for name in FILES}
    try:
        layout = inspect_build(record, project.manifest, build_id, blobs)
        check_snapshot(record["source_snapshot"], project.path(folder / "inputs"))
    except (KeyError, TypeError, IndexError, AttributeError) as exc:
        raise ValueError(f"Invalid Keil build receipt: {exc}") from exc
    observation = executor(blobs["firmware.bin"], layout)
    result = result_for(record, uuid.uuid4().hex, layout, observation, blobs["firmware.bin"])
    payload = {"manifest": project.manifest, "build": record, "observation": observation, "result": result,
               "artifacts": {name: base64.b64encode(data).decode("ascii") for name, data in blobs.items()}}
    document = {"format": FORMAT, "payload": payload, "sha256": digest(canonical(payload))}
    if evidence_out is None:
        directory = project.path(".boardproof/evidence")
        directory.mkdir(parents=True, exist_ok=True)
        evidence_out = directory / (result["run_id"] + ".boardproof.json")
    path = Path(evidence_out).resolve()
    if path.is_relative_to(project.path(".boardproof/builds")):
        raise ValueError("Store evidence outside the pinned builds directory")
    if path.is_relative_to(project.root) and path.relative_to(project.root).as_posix() in record["source_snapshot"]["files"]:
        raise ValueError("Cannot overwrite a source input with evidence")
    write_document(document, path)
    return {**result, "observation": observation, "build_directory": str(folder),
            "evidence_file": str(path), "evidence_sha256": document["sha256"]}


def verify_arm(payload, sha):
    """Recompute the code from pinned observations without running imported firmware."""
    try:
        record, result = payload["build"], payload["result"]
        if set(payload["artifacts"]) != set(FILES) or not re.fullmatch("[a-f0-9]{32}", result["run_id"]):
            raise ValueError("Invalid ARM evidence run or artifact set")
        blobs = {name: base64.b64decode(payload["artifacts"][name], validate=True) for name in FILES}
        layout = inspect_build(record, payload["manifest"], result["build_id"], blobs)
        replayed = result_for(record, result["run_id"], layout, payload["observation"], blobs["firmware.bin"])
        if replayed != result:
            raise ValueError("ARM verdict or image identity differs from recorded result")
    except (KeyError, TypeError, IndexError, AttributeError) as exc:
        raise ValueError(f"Invalid ARM evidence: {exc}") from exc
    gaps = [] if result["evidence_status"] == "COMPLETE" else [
        {"run_id": result["run_id"], "reason": result["reason_code"]}]
    return {**replayed, "format": FORMAT, "verification": "PARTIAL" if gaps else "VERIFIED",
            "sha256": sha, "root_run_id": result["run_id"], "observation": payload["observation"],
            "runs": [{"run_id": result["run_id"], "verdict": result["verdict"], "check": "REPLAYED"}],
            "gaps": gaps}
