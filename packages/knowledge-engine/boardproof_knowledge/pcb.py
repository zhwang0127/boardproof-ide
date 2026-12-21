"""Board source adapters and provenance-preserving pad/net queries."""
import hashlib
import json
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

import sexpdata

from . import easyeda


def children(node, key):
    return [x for x in node[1:] if isinstance(x, list) and x and str(x[0]) == key]


def field(node, key):
    return next(iter(children(node, key)), [])


def kicad(text):
    try:
        root = sexpdata.loads(text, nil=None, true=None)
        if str(root[0]) != "kicad_pcb":
            raise ValueError("Expected a KiCad .kicad_pcb board")
        rev = field(field(root, "title_block"), "rev")
        nets = {item[1]: item[2] for item in children(root, "net") if len(item) >= 3}
        pads = []
        for footprint in children(root, "footprint"):
            properties = children(footprint, "property") + children(footprint, "fp_text")
            ref = next((p[2] for p in properties if str(p[1]).casefold() == "reference"), None)
            if not ref:
                continue
            origin = field(footprint, "at")
            angle = math.radians(float(origin[3]) if len(origin) > 3 else 0)
            for pad in children(footprint, "pad"):
                at, net = field(pad, "at"), field(pad, "net")
                if not net:
                    continue
                name = net[2] if len(net) > 2 else nets.get(net[1], net[1])
                if isinstance(name, int) or (net[1] in nets and nets[net[1]] != name):
                    raise ValueError(f"Inconsistent net on {ref}.{pad[1]}")
                dx, dy = float(at[1]), float(at[2])
                x = origin[1] + dx * math.cos(angle) + dy * math.sin(angle)
                y = origin[2] - dx * math.sin(angle) + dy * math.cos(angle)
                pads.append({"ref": ref, "pad": str(pad[1]), "net": name, "x": round(x, 6), "y": round(y, 6),
                             "id": f"footprint/{ref}/pad/{pad[1]}"})
        return {"revision": rev[1] if rev else None, "pads": pads}
    except (IndexError, TypeError, AssertionError, sexpdata.ExpectClosingBracket) as exc:
        raise ValueError(f"Invalid KiCad PCB: {exc}") from exc


def board(project, path=None, *, live=False, window=None, document=None, net=None, ref=None, trace=None):
    design = project.manifest["eda_design"]
    gaps, conflicts = [], []
    if live:
        if path:
            raise ValueError("Select a source file or a live window")
        data = easyeda.live(window)
        source = f"EasyEDA/{data['window']}/{data['document']}"
        raw = json.dumps(data, ensure_ascii=False, sort_keys=True).encode()
        tool, coordinates = "easyeda", "pad_mil"
    else:
        source = path or design.get("pcb_path")
        if not source:
            raise ValueError("Set eda_design.pcb_path or supply a project-relative PCB file")
        src = project.path(source)
        raw = src.read_bytes()
        if src.suffix.lower() == ".kicad_pcb":
            data = kicad(raw.decode("utf-8-sig"))
            tool, coordinates = "kicad", "pad_mm"
        else:
            data = easyeda.source(easyeda.unpack(raw), document or design.get("pcb_uuid"))
            tool, coordinates = "easyeda", "component_origin_native"
            gaps.append("V3 file coordinates are component origins in source units, not pad centers")
    sha = hashlib.sha256(raw).hexdigest()
    if design["tool"].casefold() != tool:
        conflicts.append("PCB tool differs from the manifest")
    if design.get("pcb_sha256") and design["pcb_sha256"] != sha:
        conflicts.append("PCB digest differs from the manifest")
    if not design.get("pcb_sha256"):
        gaps.append("PCB digest is not pinned in the manifest")
    if design.get("pcb_uuid") and design["pcb_uuid"] != data.get("document"):
        conflicts.append("PCB document UUID mismatch")
    revision = data.get("revision")
    if revision and revision != design["design_revision"]:
        conflicts.append("PCB revision differs from the manifest")
    if not revision:
        gaps.append("PCB file has no independent board revision")
    rows = data["pads"]
    if not rows:
        gaps.append("No named components with net assignments were resolved")
    if trace is not None:
        if net is not None or ref is not None or "." not in trace:
            raise ValueError("Use --trace REF.PAD without net or ref filters")
        component, pad = trace.rsplit(".", 1)
        matches = {p["net"] for p in rows if p["ref"].casefold() == component.casefold()
                   and p["pad"] == pad and p["net"]}
        if len(matches) != 1:
            raise ValueError(f"No unique net for {trace}")
        net = next(iter(matches))
    selected = [p for p in rows if (net is None or p["net"] == net) and
                (ref is None or p["ref"].casefold() == ref.casefold())]
    if not selected and rows:
        gaps.append("No matching pads")
    test_points = sorted({p["ref"] for p in selected if p["ref"].upper().startswith("TP")})
    facts = [{**p, "sources": [f"{source}#{p['id']}"], "applicable_rev": revision} for p in selected]
    return {"tool": tool, "source": source, "document": data.get("document"), "pcb_sha256": sha,
            "coordinates": coordinates, "board_revision": revision, "expected_revision": design["design_revision"],
            "pads_total": len(rows), "nets": sorted({p["net"] for p in selected if p["net"]}),
            "trace": trace, "test_point_candidates": test_points, "facts": facts, "gaps": gaps, "conflicts": conflicts}


def drc(project, path=None):
    source = path or project.manifest["eda_design"].get("pcb_path")
    if not source or Path(source).suffix.lower() != ".kicad_pcb":
        raise ValueError("KiCad DRC requires a .kicad_pcb board")
    binary = shutil.which("kicad-cli")
    if not binary:
        raise ValueError("kicad-cli is unavailable. Add the KiCad bin directory to PATH.")
    src = project.path(source)
    sha = hashlib.sha256(src.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / "drc.json"
        try:
            proc = subprocess.run([binary, "pcb", "drc", "--format", "json", "--output", str(output), str(src)],
                                  capture_output=True, timeout=120)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("KiCad DRC timed out") from exc
        if proc.returncode or not output.exists():
            raise ValueError("KiCad DRC failed: " + proc.stderr.decode(errors="replace")[-500:])
        if sha != hashlib.sha256(src.read_bytes()).hexdigest():
            raise ValueError("PCB changed during DRC")
        report = json.loads(output.read_text("utf-8-sig"))
        return {"tool": "kicad", "source": source, "pcb_sha256": sha, "report": report}
