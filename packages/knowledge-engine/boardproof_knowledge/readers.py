import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path


def select_keil_target(tree, target_name):
    targets = tree.findall("./Targets/Target")
    if target_name:
        targets = [t for t in targets if t.findtext("TargetName") == target_name]
    if len(targets) != 1:
        raise ValueError("Select one Keil target: " + ", ".join(t.findtext("TargetName", "") for t in targets))
    return targets[0]


def import_keil(entry, compiler, output, target_name=None):
    entry = Path(entry).resolve()
    target = select_keil_target(ET.parse(entry), target_name)
    cpu_flags = {"armclang": ["--target=arm-arm-none-eabi"], "arm-none-eabi-gcc": []}
    if compiler not in cpu_flags:
        raise ValueError("Unsupported compiler")
    device = target.findtext("./TargetOption/TargetCommonOption/Device", "")
    if not device.upper().startswith("STM32F4"):
        raise ValueError("Only STM32F4 targets are supported by this importer")
    controls = "./TargetOption/TargetArmAds/Cads/VariousControls/"
    defines = re.findall(r'(?:[^\s,;"]|"[^"]*")+', target.findtext(controls + "Define", ""))
    includes = [p.strip().replace("\\", "/") for p in target.findtext(controls + "IncludePath", "").split(";") if p.strip()]
    flags = [*cpu_flags[compiler], "-mcpu=cortex-m4", "-mthumb", *["-D" + d for d in defines],
             *["-I" + p for p in includes]]
    groups, commands, gaps = {}, [], []
    for group in target.findall("./Groups/Group"):
        name = group.findtext("GroupName", "")
        groups[name] = []
        for item in group.findall("./Files/File"):
            path = item.findtext("FilePath", "").replace("\\", "/")
            groups[name].append(path)
            if Path(path).suffix.lower() not in {".c", ".cpp", ".cc", ".cxx"}:
                gaps.append(f"Not indexed for compilation: {path}")
                continue
            if item.findtext(".//IncludeInBuild") == "0" or group.findtext("./GroupOption//IncludeInBuild") == "0":
                continue
            if group.find("GroupOption") is not None or item.find("FileOption") is not None:
                gaps.append(f"Inspect per-group/file overrides for {path}")
            filename = str((entry.parent / path).resolve())
            driver = "arm-none-eabi-g++" if compiler == "arm-none-eabi-gcc" and Path(path).suffix.lower() != ".c" else compiler
            commands.append({"directory": str(entry.parent), "file": filename,
                             "arguments": [driver, *flags, "-c", filename]})
    if not commands:
        raise ValueError("Target contains no supported compilation units")
    output = Path(output)
    output.write_text(json.dumps(commands, indent=2), "utf-8")
    return {"target": target.findtext("TargetName"), "device": device, "groups": groups, "defines": defines,
            "include_paths": includes, "optimization_keil": target.findtext(".//Cads/Optim"),
            "scatter_file": target.findtext(".//LDads/ScatterFile"), "flash_driver": target.findtext(".//FlashDriverDll"),
            "compile_commands": str(output), "translation_units": len(commands), "gaps": gaps}


def query_svd(project, peripheral, register):
    ref, sep, checksum = project.manifest["mcu"]["svd_ref"].partition("#sha256:")
    result = {"facts": [], "gaps": [], "conflicts": []}
    path = project.path(ref)
    if not path.is_file() or not sep:
        result["gaps"].append("Missing SVD or pinned digest")
        return result
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != checksum:
        result["conflicts"].append("SVD digest differs from manifest")
        return result
    for p in ET.fromstring(raw).findall("./peripherals/peripheral"):
        if p.findtext("name") != peripheral:
            continue
        for r in p.findall("./registers/register"):
            if r.findtext("name") == register:
                base, offset = p.findtext("baseAddress"), r.findtext("addressOffset")
                if base is None or offset is None:
                    result["gaps"].append("Register or peripheral has no direct address")
                    return result
                result["facts"].append({"name": f"{peripheral}.{register}", "address": hex(int(base, 0) + int(offset, 0)),
                    "readAction": r.findtext("readAction"), "sources": [f"{ref}#{peripheral}.{register}"],
                    "applicable_rev": project.manifest["mcu"]["silicon_rev"]})
                return result
    result["gaps"].append(f"No explicit register definition for {peripheral}.{register}")
    return result


def stack_report(su_path, observed_min_free_bytes=None):
    frames, gaps = [], ["Indirect calls, interrupt nesting and whole-program call graph unresolved"]
    for line in Path(su_path).read_text("utf-8").splitlines():
        parts = line.rsplit("\t", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            gaps.append(f"Unparsed stack record: {line}")
            continue
        location, count, kind = parts
        frames.append({"location": location, "frame_bytes": int(count), "kind": kind})
        if kind != "static":
            gaps.append(f"{location} uses {kind} stack")
    return {"frames": frames, "observed_min_free_bytes": observed_min_free_bytes,
            "static_proven_bound_bytes": None, "unresolved_gaps": gaps}
