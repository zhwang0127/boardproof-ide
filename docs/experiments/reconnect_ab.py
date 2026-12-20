"""Contrast the actual Rev.B image and the independent JSON scenario model.

Run from a checkout with BoardProof, Keil MDK / AC6 and the optional Unicorn
Python package. Only a temporary copy of the example project is built.
"""
import json
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from elftools.elf.elffile import ELFFile
from unicorn import Uc, UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB
from unicorn.arm_const import UC_ARM_REG_SP, UC_CPU_ARM_CORTEX_M4

from boardproof.build import build_firmware
from boardproof.project import Project

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "rev-b"


def run_binary(report):
    """Run the example reset handler until WFI. Read the result from the matching ELF symbol."""
    folder = Path(report["build_directory"])
    binary = (folder / "firmware.bin").read_bytes()
    with (folder / "firmware.elf").open("rb") as stream:
        symbols = ELFFile(stream).get_section_by_name(".symtab")
        (observed,) = symbols.get_symbol_by_name("reconnect_observed")
        address = observed["st_value"]
        if observed["st_size"] != 4:
            raise ValueError("Expected a 32-bit reconnect_observed symbol")
    base = int(report["image"]["load_address"], 16)
    sp, pc = struct.unpack_from("<II", binary)
    if pc != int(report["image"]["entry_address"], 16):
        raise ValueError("Reset vector and entry point disagree")
    cpu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    cpu.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M4)
    cpu.mem_map(base, 0x100000)
    cpu.mem_map(0x20000000, 0x20000)
    cpu.mem_write(base, binary)
    # A missing write must be distinguishable from a legitimate false result.
    cpu.mem_write(address, b"\xa5" * 4)
    cpu.reg_write(UC_ARM_REG_SP, sp)
    stopped = False

    def until_wfi(machine, current_pc, size, data):
        nonlocal stopped
        if machine.mem_read(current_pc, 2) == b"\x30\xbf":
            stopped = True
            machine.emu_stop()

    cpu.hook_add(UC_HOOK_CODE, until_wfi)
    cpu.emu_start(pc, base + len(binary), timeout=1_000_000, count=10000)
    if not stopped:
        raise RuntimeError("Reset handler did not reach WFI")
    (value,) = struct.unpack("<I", cpu.mem_read(address, 4))
    return value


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
        value = run_binary(report)
        demo = json.loads(subprocess.check_output(
            [sys.executable, "-m", "boardproof.cli", "demo", "--project", str(project_dir)]))
        rows.append({
            "resubscribe": subscribed,
            "keil_bin_sha256": report["artifacts"]["firmware.bin"]["sha256"],
            "reconnect_observed": value,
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
    if rows[0]["keil_bin_sha256"] == rows[1]["keil_bin_sha256"]:
        raise SystemExit("The two builds unexpectedly produced identical firmware")
