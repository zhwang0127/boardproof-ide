"""Physical rig authority. No device actions are available through the simulator."""
import json
import re
import sqlite3
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path

from boardproof_core.contracts import canonical, digest
from boardproof_core.snapshot import check_snapshot, supported
from boardproof_knowledge.firmware import verify_image_bytes
from boardproof_knowledge.pcb import board
from .engine import Conflict, owner_lock
from . import stlink


def registry():
    return Path.home() / ".boardproof" / "hardware"


def resource(kind, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing physical resource: {kind}")
    return kind + ":" + value.strip().casefold()


def resources(binding):
    keys = {resource("probe", binding["probe_serial"]), resource("uid", binding["uid"])}
    for kind in ("serial_port", "power_channel"):
        if binding.get(kind):
            keys.add(resource(kind, binding[kind]))
    return sorted(keys)


@contextmanager
def exclusive(root, keys):
    with ExitStack() as stack:
        for key in sorted(set(keys)):
            path = root / "locks" / digest(key.encode())
            path.mkdir(parents=True, exist_ok=True)
            try:
                stack.enter_context(owner_lock(path))
            except Conflict as exc:
                raise Conflict(f"Hardware resource already reserved: {key}") from exc
        yield


def identify(probe_serial):
    with exclusive(registry(), [resource("probe", probe_serial)]):
        with stlink.connect(probe_serial) as link:
            return {"domain": "hardware", "probe_serial": probe_serial, **link.identify()}


def preflight(project, binding):
    project.check_manifest()
    m = project.manifest
    expected = m["active_rig_binding"]
    if (not supported(project) or not re.fullmatch(r"st-?link(?:_?v[23])?", expected["probe_type"], re.I)
            or m["mcu"]["device_id"].lower() != "0x413" or m["mcu"]["silicon_rev"].upper().startswith("SIM")):
        raise ValueError("A physical STM32F407 Rev.B project and ST-Link binding are required")
    if (binding["board_revision"] != m["eda_design"]["design_revision"]
            or binding["board_revision"] != expected["connected_board_revision"]
            or binding["board_serial"] != expected["board_serial"]
            or binding["rig_id"] != expected["rig_id"]):
        raise ValueError("Physical board, revision or rig binding mismatch")
    if not re.fullmatch("[a-f0-9]{24}", binding["uid"]):
        raise ValueError("Expected the lowercase 96-bit UID returned by identify")
    design = m["eda_design"]
    if design.get("pcb_path"):
        pcb = board(project)
        if pcb["conflicts"] or not design.get("pcb_sha256") or not pcb["pads_total"]:
            raise ValueError(f"Check the pinned PCB and its revision: {pcb['conflicts'] or pcb['gaps']}")
    elif design.get("pcb_sha256"):
        raise ValueError("Pinned PCB has no project file")


def pinned_binary(project, build_id, expected_sha):
    if not re.fullmatch(r"build-[A-Za-z0-9_-]+", build_id):
        raise ValueError("Invalid build ID")
    folder = project.path(f".boardproof/builds/{build_id}")
    report = json.loads(project.path(folder / "build.json").read_text("utf-8"))
    required = {"build_id": build_id, "manifest_sha256": project.fingerprint,
                "artifact_kind": "keil_elf_bin", "project_id": project.manifest["project_id"],
                "device": "STM32F407VGT6", "target": "RevB", "design_revision": "Rev.B"}
    if any(report.get(key) != val for key, val in required.items()):
        raise ValueError("Wrong project or build type for hardware")
    check_snapshot(report["source_snapshot"], project.path(folder / "inputs"))
    elf = project.path(folder / "firmware.elf").read_bytes()
    binary = project.path(folder / "firmware.bin").read_bytes()
    for name, data in [("firmware.elf", elf), ("firmware.bin", binary)]:
        if report["artifacts"][name] != {"bytes": len(data), "sha256": digest(data)}:
            raise ValueError(f"Pinned build differs: {name}")
    if digest(binary) != expected_sha:
        raise ValueError("Confirm the exact SHA-256 from firmware.bin")
    image = verify_image_bytes(elf, binary)
    if image != report["image"] or int(image["load_address"], 16) != 0x08000000 or not 8 <= len(binary) <= 0x100000:
        raise ValueError("Unexpected Rev.B flash region")
    sp, pc = (int.from_bytes(binary[i:i + 4], "little") for i in (0, 4))
    if (not 0x20000000 < sp <= 0x20020000 or sp % 8 or pc != int(image["entry_address"], 16)
            or not pc & 1 or not 0x08000008 <= pc - 1 < 0x08000000 + len(binary)):
        raise ValueError("Invalid Rev.B reset vectors")
    return binary


class HardwareRig:
    """Hold the full lease until service shutdown. Journal uncertain actions across projects."""
    def __init__(self, project, binding, *, allow_write=False, pack=None, root=None, connect=stlink.connect):
        self.project, self.binding, self.allow_write = project, dict(binding), allow_write
        self.pack = Path(pack).resolve(strict=True) if pack else None
        self.pack_sha = digest(self.pack.read_bytes()) if self.pack else None
        self.root, self.connect = root or registry(), connect
        self.keys = resources(binding)
        self.lock = threading.Lock()

    def __enter__(self):
        preflight(self.project, self.binding)
        with ExitStack() as stack:
            stack.enter_context(exclusive(self.root, self.keys))
            self.db = sqlite3.connect(self.root / "actions.db", check_same_thread=False)
            stack.callback(self.db.close)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("""CREATE TABLE IF NOT EXISTS actions(
                key TEXT PRIMARY KEY, request TEXT, resources TEXT, phase TEXT, result TEXT)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS events(
                sequence INTEGER PRIMARY KEY, key TEXT, phase TEXT, detail TEXT, at_utc TEXT DEFAULT CURRENT_TIMESTAMP)""")
            self.stack = stack.pop_all()
        return self

    def __exit__(self, *args):
        self.stack.close()

    def pending(self):
        query = "SELECT key,resources FROM actions WHERE phase IN ('EXECUTING','UNKNOWN_PAUSED')"
        return [key for key, saved in self.db.execute(query) if set(self.keys).intersection(json.loads(saved))]

    def record(self, key, phase, result):
        data = json.dumps(result)
        with self.db:
            self.db.execute("UPDATE actions SET phase=?,result=? WHERE key=?", (phase, data, key))
            self.db.execute("INSERT INTO events(key,phase,detail) VALUES(?,?,?)", (key, phase, data))

    def request(self, req):
        if not self.lock.acquire(blocking=False):
            raise Conflict("Hardware action already in progress")
        try:
            return self._perform(req)
        finally:
            self.lock.release()

    def _perform(self, req):
        if req["manifest_sha256"] != self.project.fingerprint:
            raise ValueError("Hardware service belongs to another project")
        op = req["operation"]
        if op not in {"status", "flash", "reset", "acknowledge"}:
            raise ValueError("Unknown hardware operation")
        key = req.get("key")
        pending = self.pending()
        if op == "acknowledge":
            if not self.allow_write or key not in pending or req.get("confirm_uid") != self.binding["uid"]:
                raise ValueError("Manual inspection, a pending key and matching UID are required")
            saved = self.db.execute("SELECT resources FROM actions WHERE key=?", (key,)).fetchone()
            if json.loads(saved[0]) != self.keys:
                raise Conflict("Reopen the original complete rig to acknowledge an uncertain action")
            self.record(key, "ACKNOWLEDGED", {"manual_inspection": True})
            return {"key": key, "phase": "ACKNOWLEDGED", "replayed": False}
        if op != "status":
            if not self.allow_write or not isinstance(key, str) or not key.strip():
                raise ValueError("Read-only daemon or missing idempotency key")
            intent = canonical([self.binding, self.pack_sha, req]).decode()
            prior = self.db.execute("SELECT request,phase,result FROM actions WHERE key=?", (key,)).fetchone()
            if prior:
                if prior[0] != intent or prior[1] != "CONFIRMED":
                    raise Conflict(f"Existing hardware action {key}: {prior[1]}. No replay.")
                return {**json.loads(prior[2]), "cached": True}
        if pending:
            if op != "status":
                raise Conflict("UNKNOWN_PAUSED: inspect the rig before allowing another action")
            return {"domain": "hardware", "rig_disposition": "UNKNOWN_PAUSED", "pending": pending}
        preflight(self.project, self.binding)
        uart_id = self.binding.get("serial_usb_serial")
        if uart_id:
            ports = stlink.devices()["serial_ports"]
            if not any(p["device"].casefold() == self.binding["serial_port"].casefold()
                       and p["serial_number"] == uart_id for p in ports):
                raise Conflict("Bound USB serial bridge missing or replaced")
        payload = None
        if op == "flash":
            if not self.pack or digest(self.pack.read_bytes()) != self.pack_sha:
                raise ValueError("Supply a fixed STM32F4xx device pack to the hardware service")
            payload = pinned_binary(self.project, req["build_id"], req["confirm_sha256"])
        if op == "reset" and req["confirm_uid"] != self.binding["uid"]:
            raise ValueError("Reset confirmation UID mismatch")
        with self.connect(self.binding["probe_serial"], self.pack if payload else None) as link:
            observed = link.identify()
            if (observed["device_id"] != "0x413" or observed.get("uid") != self.binding["uid"]
                    or observed.get("flash_kib") != 1024):
                raise Conflict("Measured chip family, UID or flash size differs from binding")
            result = {"domain": "hardware", "operation": op, "probe_serial": self.binding["probe_serial"],
                      "observed": observed, "resources": self.keys, "board_revision": self.binding["board_revision"],
                      "board_serial": self.binding["board_serial"], "allow_write": self.allow_write}
            if op == "status":
                return {**result, "rig_disposition": "READY"}
            with self.db:
                self.db.execute("INSERT INTO actions VALUES(?,?,?,'INTENT_RECORDED',NULL)",
                                (key, intent, json.dumps(self.keys)))
                self.db.execute("INSERT INTO events(key,phase,detail) VALUES(?,'INTENT_RECORDED',?)", (key, intent))
            self.record(key, "EXECUTING", result)
            try:
                if op == "flash":
                    result.update(link.flash(payload), build_id=req["build_id"], pack_sha256=self.pack_sha)
                    if result["readback_sha256"] != req["confirm_sha256"] or result["verified_bytes"] != len(payload):
                        raise ValueError("Flash readback mismatch")
                else:
                    link.reset()
                result.update(key=key, phase="CONFIRMED")
                self.record(key, "CONFIRMED", result)
                return result
            except Exception as exc:
                self.record(key, "UNKNOWN_PAUSED", {"error": str(exc)})
                raise Conflict(f"UNKNOWN_PAUSED: {key}. Inspect hardware before recovery. {exc}") from exc
