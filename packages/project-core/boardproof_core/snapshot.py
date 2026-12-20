"""Capture the local inputs of the self-contained Rev.B Keil target."""
from pathlib import Path, PureWindowsPath

from .contracts import canonical, digest


def supported(project):
    m = project.manifest
    return (m["mcu"]["part_number"] == "STM32F407VGT6" and m["eda_design"]["design_revision"] == "Rev.B"
            and m["toolchain"].get("target") == "RevB" and m["toolchain"]["compiler"] == "armclang")


def freeze(project, entry, original, target, destination):
    """Keep Keil relative paths intact while compiling a private copy of the selected inputs."""
    project.check_manifest()
    if target.findtext(".//PackID") or any((node.text or "").strip() == "1" for node in target.iter()
                                          if node.tag in {"RunUserProg1", "RunUserProg2"}):
        raise ValueError("Rev.B source capture does not support external Packs or custom build steps")

    def local_path(text):
        if not text or PureWindowsPath(text).anchor:
            raise ValueError(f"Expected a project-relative input: {text!r}")
        return project.path(entry.parent / text.replace("\\", "/"))

    files = {entry, project.path("board-project.manifest.json")}
    sources = {local_path(node.text) for node in target.findall("./Groups/Group/Files/File/FilePath")}
    if not sources:
        raise ValueError("No Keil compilation inputs")
    files.update(sources)
    files.add(local_path(target.findtext(".//LDads/ScatterFile")))
    directories = {source.parent for source in sources}
    for node in target.findall(".//IncludePath"):
        directories.update(local_path(name.strip()) for name in (node.text or "").split(";") if name.strip())
    for directory in directories:
        if not directory.is_dir():
            raise ValueError(f"Missing project include directory: {directory}")
        for path in directory.rglob("*"):
            if (path.suffix.lower() in {".h", ".hpp", ".inc", ".inl"} and
                    ".boardproof" not in path.relative_to(project.root).parts):
                files.add(project.path(path))

    manifest = {}
    for path in sorted(files):
        relative = path.relative_to(project.root)
        if ".boardproof" in relative.parts:
            raise ValueError("Generated build output cannot be a source input")
        data = original if path == entry else path.read_bytes()
        copy = destination / relative
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(data)
        manifest[relative.as_posix()] = digest(data)
    snapshot = {"files": manifest, "sha256": digest(canonical(manifest))}
    check_snapshot(snapshot, project.root)
    return destination / entry.relative_to(project.root), snapshot


def check_snapshot(snapshot, root):
    files = snapshot["files"]
    if not files or digest(canonical(files)) != snapshot["sha256"]:
        raise ValueError("Invalid source snapshot digest")
    root = Path(root).resolve()
    for relative, expected in files.items():
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or digest(path.read_bytes()) != expected:
            raise ValueError(f"Source snapshot mismatch: {relative}")
