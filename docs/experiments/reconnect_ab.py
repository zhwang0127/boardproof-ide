"""Contrast the actual Rev.B image and the independent JSON scenario model.

Run from a checkout with BoardProof, Keil MDK / AC6 and the optional Unicorn
Python package. Only a temporary copy of the example project is built.
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from boardproof.arm import execute
from boardproof.build import build_firmware
from boardproof_core.arm import check_arm
from boardproof.project import Project

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "rev-b"


def compare(project_dir):
    shutil.copytree(EXAMPLE, project_dir, ignore=shutil.ignore_patterns(
        ".boardproof", "compile_commands.json", "Listings", "Objects", "*.uvoptx"))
    sensor = project_dir / "src" / "sensor.c"
    rows = []
    project_inputs = None
    for subscribed in (True, False):
        if not subscribed:
            original = sensor.read_text("utf-8")
            if original.count("link->subscribed = true;") != 1:
                raise ValueError("Example changed. Review the control mutation before rerunning.")
            sensor.write_text(original.replace("link->subscribed = true;", "link->subscribed = false;"), "utf-8")
        report = build_firmware(Project(project_dir))
        inputs = (report["manifest_sha256"], report["keil_project_sha256"])
        if project_inputs is not None and inputs != project_inputs:
            raise RuntimeError("The manifest or Keil project file changed between builds")
        project_inputs = inputs
        arm = check_arm(Project(project_dir), execute, build_id=report["build_id"])
        demo = json.loads(subprocess.check_output(
            [sys.executable, "-m", "boardproof.cli", "demo", "--project", str(project_dir)]))
        rows.append({
            "resubscribe": subscribed,
            "keil_bin_sha256": report["artifacts"]["firmware.bin"]["sha256"],
            "source_sha256": arm["source_sha256"],
            "reconnect_observed": arm["observation"]["value"],
            "arm_verdict": arm["verdict"],
            "demo_candidate": demo["candidate"]["verdict"],
            "simulated_sha256": demo["candidate"].get("model_sha256", demo["candidate"].get("flash_image_sha256")),
        })
    return rows


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="boardproof-arch-") as work:
        rows = compare(Path(work) / "rev-b")
    print(json.dumps(rows, indent=2))
    if [row["reconnect_observed"] for row in rows] != [1, 0]:
        raise SystemExit("The ARM smoke check did not distinguish the two source versions")
    if [row["arm_verdict"] for row in rows] != ["PASS", "FIRMWARE_FAIL"]:
        raise SystemExit("Unexpected ARM verdicts")
    if rows[0]["source_sha256"] == rows[1]["source_sha256"]:
        raise SystemExit("Source digest did not change")
    if rows[0]["keil_bin_sha256"] == rows[1]["keil_bin_sha256"]:
        raise SystemExit("The two builds unexpectedly produced identical firmware")
