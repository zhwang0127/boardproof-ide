"""Build a Keil AC6 target in a private output directory, preserving the source tree."""
import json
import locale
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

from boardproof_knowledge.firmware import map_regions, verify_image
from boardproof_knowledge.readers import select_keil_target
from boardproof_core.contracts import digest
from boardproof_core.snapshot import check_snapshot, freeze, supported


def keil_tools(root=None):
    root = root or os.environ.get("BOARDPROOF_KEIL_ROOT")
    if not root:
        uv4 = shutil.which("UV4.exe")
        if uv4:
            root = Path(uv4).parent.parent
        elif os.name == "nt":
            import winreg
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Keil\Products\MDK",
                                    0, winreg.KEY_READ | winreg.KEY_WOW64_32KEY) as key:
                    install = Path(winreg.QueryValueEx(key, "Path")[0])
                    root = install.parent if install.name.lower() == "arm" else install
            except OSError:
                pass
    if not root:
        raise ValueError("Keil MDK was not found. Set BOARDPROOF_KEIL_ROOT or pass --keil-root.")
    install = Path(root).resolve()
    uv4 = install / "UV4" / "UV4.exe"
    fromelf = install / "ARM" / "ARMCLANG" / "bin" / "fromelf.exe"
    for path in (uv4, fromelf):
        if not path.is_file():
            raise ValueError(f"Missing MDK tool: {path}")
    return uv4, fromelf


def read_output(path):
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode(locale.getpreferredencoding(False), errors="replace")


@contextmanager
def private_target(entry, tree, target, out):
    # Keep relative source, scatter and include paths anchored at the original MDK project.
    common = target.find("./TargetOption/TargetCommonOption")
    if common is None or common.findtext("CreateExecutable") != "1":
        raise ValueError("Selected Keil target must produce an executable")
    if common.findtext("CreateLib") == "1":
        raise ValueError("Selected Keil target produces a library")
    settings = {"OutputDirectory": str(out / "objects") + os.sep, "OutputName": "firmware",
                "ListingPath": str(out / "listings") + os.sep}
    for name, value in settings.items():
        node = common.find(name)
        if node is None:
            raise ValueError(f"Keil target is missing {name}")
        node.text = value
    misc = target.find("./TargetOption/TargetArmAds/ArmAdsMisc")
    for name in ("AdsLLst", "AdsLmap"):
        if misc is None or misc.find(name) is None:
            raise ValueError("Keil target is missing Arm linker listing options")
        misc.find(name).text = "1"
    with tempfile.NamedTemporaryFile(prefix=".boardproof-", suffix=".uvprojx", dir=entry.parent,
                                     delete=False) as handle:
        temp = Path(handle.name)
    try:
        tree.write(temp, encoding="utf-8", xml_declaration=True, short_empty_elements=False)
        yield temp
    finally:
        temp.unlink(missing_ok=True)


def run_tool(args, cwd, timeout):
    try:
        return subprocess.run(args, cwd=cwd, capture_output=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{Path(args[0]).name} exceeded {timeout}s") from exc


def build_firmware(project, root=None):
    tools = project.manifest["toolchain"]
    if tools["compiler"] != "armclang":
        raise ValueError("Native Keil builds currently support the armclang backend")
    entry = project.path(tools["entry_file"])
    original = entry.read_bytes()
    try:
        tree = ET.ElementTree(ET.fromstring(original))
    except ET.ParseError as exc:
        raise ValueError(f"Invalid Keil project XML: {exc}") from exc
    target = select_keil_target(tree, tools.get("target"))
    name = target.findtext("TargetName")
    if not name or target.findtext("uAC6") != "1":
        raise ValueError("Select a named Arm Compiler 6 target in the Keil project")
    device = target.findtext("./TargetOption/TargetCommonOption/Device")
    if device != project.manifest["mcu"]["part_number"]:
        raise ValueError(f"Keil device {device!r} differs from the manifest MCU")
    uv4, fromelf = keil_tools(root)
    parent = project.path(".boardproof/builds")
    parent.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="build-", dir=parent))
    snapshot = None
    if supported(project):
        entry, snapshot = freeze(project, entry, original, target, out / "inputs")
    log = out / "build.log"
    with private_target(entry, tree, target, out) as uvproject:
        result = run_tool([uv4, "-j0", "-r", uvproject, "-t", name, "-o", log], entry.parent, 600)
    output = read_output(log) if log.is_file() else ""
    if result.returncode not in (0, 1):
        raise ValueError(f"Keil rebuild failed ({result.returncode}). {log}\n{output[-2500:]}")
    linked = out / "objects" / "firmware.axf"
    listing = out / "listings" / "firmware.map"
    if not (output and linked.is_file() and listing.is_file()):
        raise ValueError(f"Keil did not produce the expected ELF, map and build log in {out}")
    elf, binary, map_file = (out / n for n in ("firmware.elf", "firmware.bin", "firmware.map"))
    shutil.copyfile(linked, elf)
    shutil.copyfile(listing, map_file)
    converted = run_tool([fromelf, "--bin", "--output", binary, elf], out, 120)
    if converted.returncode or not binary.is_file():
        message = (converted.stderr or converted.stdout).decode(errors="replace")[-1000:]
        raise ValueError(f"Expected one binary load image from fromelf. Build directory: {out}. {message}")
    image = verify_image(elf, binary)
    compiler = re.search(r"Using Compiler '([^']+)'", output)
    regions = map_regions(read_output(map_file))
    report = {"artifact_kind": "keil_elf_bin", "runtime_build_id": None,
              "build_id": out.name, "target": name, "device": device, "project_id": project.manifest["project_id"],
              "design_revision": project.manifest["eda_design"]["design_revision"],
              "manifest_sha256": project.fingerprint, "keil_project_sha256": digest(original),
              "compiler": tools["compiler"], "compiler_version": compiler[1] if compiler else None,
              "warnings": result.returncode == 1, "image": image, "regions": regions,
              "gaps": [] if regions else ["No recognized armlink memory region records"],
              "artifacts": {p.name: {"bytes": p.stat().st_size, "sha256": digest(p.read_bytes())}
                            for p in (elf, binary, map_file, log)}}
    if snapshot is not None:
        check_snapshot(snapshot, out / "inputs")
        report["source_snapshot"] = snapshot
    # The receipt is the final publication step. Incomplete builds retain diagnostics only.
    receipt = out / "build.json"
    partial = out / "build.json.tmp"
    partial.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf-8")
    partial.replace(receipt)
    return {**report, "build_directory": str(out), "receipt": str(receipt)}
