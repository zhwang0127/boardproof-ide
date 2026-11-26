import base64
import json
import os
import secrets
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from boardproof_harness.policy import check_gate
from .project import canonical, digest, identity_conflicts, validate
from .simulator import Capture, RECONNECT_WINDOW_MS, VirtualBench, judge, precheck


class Conflict(RuntimeError):
    pass


@contextmanager
def owner_lock(state):
    handle = (state / "owner.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise Conflict("Another daemon owns this state directory") from exc
    try:
        yield
    finally:
        handle.close()


class Engine:
    """One simulated rig per state directory. All database mutations share a mutex."""

    def __init__(self, project, state, bench=None):
        self.project = project
        self.state = Path(state)
        self.state.mkdir(parents=True, exist_ok=True)
        self.bench = bench or VirtualBench(json.loads(project.path("sim/rig.json").read_text("utf-8")))
        self.lock = threading.RLock()
        self.owner = owner_lock(self.state)
        self.owner.__enter__()
        try:
            self.db = sqlite3.connect(self.state / "runs.db", check_same_thread=False)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS rig(id INTEGER PRIMARY KEY, disposition TEXT, identity TEXT);
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, key TEXT UNIQUE, digest TEXT,
                                                phase TEXT, data TEXT);
                CREATE TABLE IF NOT EXISTS artifacts(digest TEXT PRIMARY KEY, contents BLOB NOT NULL);
                CREATE TRIGGER IF NOT EXISTS immutable_artifacts BEFORE UPDATE ON artifacts
                    BEGIN SELECT RAISE(ABORT, 'immutable artifact'); END;
                CREATE TABLE IF NOT EXISTS actions(seq INTEGER PRIMARY KEY, run_id TEXT, phase TEXT);
                CREATE TABLE IF NOT EXISTS run_inputs(run_id TEXT PRIMARY KEY, snapshot TEXT NOT NULL,
                                                      completion TEXT);
            """)
            identity = canonical(self.bench.identity).decode()
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO rig VALUES(1,'READY',?)", (identity,))
                if self.db.execute("SELECT identity FROM rig").fetchone()[0] != identity:
                    raise Conflict("State directory belongs to a different rig")
                self._recover()
            self.worker = ThreadPoolExecutor(1, thread_name_prefix="virtual-bench")
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.owner.__exit__(None, None, None)
            raise

    def close(self):
        self.worker.shutdown(wait=True)
        self.db.close()
        self.owner.__exit__(None, None, None)

    def _recover(self):
        for run, data in self.db.execute("SELECT id,data FROM runs WHERE phase!='DONE'").fetchall():
            action = self.db.execute("SELECT phase FROM actions WHERE run_id=? ORDER BY seq DESC LIMIT 1",
                                     (run,)).fetchone()
            disposition = "UNKNOWN_PAUSED" if action == ("EXECUTING",) else "DIRTY_NEEDS_RECOVERY"
            self._finish(run, json.loads(data), ("INCONCLUSIVE", "PARTIAL", disposition,
                                                  "Daemon stopped before a terminal result; action not replayed"),
                         completion="daemon_restart")

    def health(self):
        m, observed = self.project.manifest, self.bench.identity
        binding, revision = m["active_rig_binding"], m["eda_design"]["design_revision"]
        conflicts = identity_conflicts(m, observed)
        with self.lock:
            active = self.db.execute("SELECT id FROM runs WHERE phase!='DONE'").fetchone()
            disposition = self.db.execute("SELECT disposition FROM rig").fetchone()[0]
        return {"domain": "simulation", "rig_id": binding["rig_id"], "project_id": m["project_id"],
                "manifest_sha256": self.project.fingerprint, "board_revision": revision, "rig_disposition": disposition,
                "active_run": active[0] if active else None, "conflicts": conflicts}

    def get(self, run):
        with self.lock:
            row = self.db.execute("SELECT phase,data FROM runs WHERE id=?", (run,)).fetchone()
            if not row:
                raise KeyError(run)
            return {"phase": row[0], **json.loads(row[1])}

    def submit(self, request):
        validate("scenario", request)
        checksum = digest(canonical([self.project.fingerprint, request]))
        with self.lock, self.db:
            prior = self.db.execute("SELECT id,digest FROM runs WHERE key=?", (request["idempotency_key"],)).fetchone()
            if prior:
                if prior[1] != checksum:
                    raise Conflict("Idempotency key already used with different content")
                return {"run_id": prior[0]}
            health = self.health()
            if health["conflicts"] or health["active_run"] or health["rig_disposition"] != "READY":
                raise Conflict(f"Rig unavailable: {health}")
            if request["project_id"] != health["project_id"]:
                raise ValueError("Project identity mismatch")
            if request["build"] == "candidate":
                check_gate(request["gate"], self.project.fingerprint, self.get)
            symbols, image = self.project.artifacts(request["build"])
            for field, data in (("elf_sha256", symbols), ("flash_image_sha256", image)):
                if digest(data) != request[field]:
                    raise ValueError(f"Artifact changed: {field}")
                self.db.execute("INSERT OR IGNORE INTO artifacts VALUES(?,?)", (request[field], data))
            run = uuid.uuid4().hex
            result = dict(run_id=run, domain="simulation", project_id=health["project_id"],
                          design_revision=health["board_revision"], manifest_sha256=self.project.fingerprint,
                          expected_build_id=json.loads(symbols)["build_id"], observed_build_id=None,
                          elf_sha256=request["elf_sha256"], flash_image_sha256=request["flash_image_sha256"],
                          request_digest=checksum, challenge=secrets.SystemRandom().sample(range(1, 65536), 3),
                          peer_ready_at=None, deadline_ms=RECONNECT_WINDOW_MS, events=[], channel_health=Capture().health)
            self.db.execute("INSERT INTO runs VALUES(?,?,?,'ACCEPTED',?)",
                            (run, request["idempotency_key"], checksum, json.dumps(result)))
            nonce = secrets.token_hex(16)
            snapshot = {"request": request, "manifest": self.project.manifest,
                        "rig_identity": self.bench.identity, "boot_nonce": nonce}
            self.db.execute("INSERT INTO run_inputs(run_id,snapshot) VALUES(?,?)",
                            (run, json.dumps(snapshot)))
            self.db.commit()
            self.worker.submit(self._execute, run, request["fault"], result, nonce)
            return {"run_id": run}

    def evidence(self, run, project_id):
        with self.lock:
            result = self.get(run)
            if result["project_id"] != project_id:
                raise ValueError("Run belongs to a different project")
            if result.pop("phase") != "DONE":
                raise Conflict("Run is still active; evidence is available after completion")
            row = self.db.execute("SELECT snapshot,completion FROM run_inputs WHERE run_id=?", (run,)).fetchone()
            actions = [r[0] for r in self.db.execute("SELECT phase FROM actions WHERE run_id=? ORDER BY seq", (run,))]
            artifacts = {}
            for sha in {result["elf_sha256"], result["flash_image_sha256"]}:
                blob = self.db.execute("SELECT contents FROM artifacts WHERE digest=?", (sha,)).fetchone()
                if blob is None:
                    raise ValueError(f"Pinned artifact missing: {sha}")
                artifacts[sha] = base64.b64encode(blob[0]).decode("ascii")
            return {"record": {"result": result, "inputs": json.loads(row[0]) if row else None,
                               "completion": row[1] if row else "legacy", "actions": actions},
                    "artifacts": artifacts}

    def _checkpoint(self, run, phase, result):
        self.db.execute("UPDATE runs SET phase=?,data=? WHERE id=?", (phase, json.dumps(result), run))

    def _action(self, run, phase, result):
        with self.lock, self.db:
            self.db.execute("INSERT INTO actions(run_id,phase) VALUES(?,?)", (run, phase))
            self._checkpoint(run, phase, result)

    def _finish(self, run, result, outcome, completion):
        result.update(zip(("verdict", "evidence_status", "rig_disposition", "reason"), outcome))
        validate("run-result", result)
        self._checkpoint(run, "DONE", result)
        self.db.execute("UPDATE run_inputs SET completion=? WHERE run_id=?", (completion, run))
        self.db.execute("UPDATE rig SET disposition=?", (result["rig_disposition"],))

    def _execute(self, run, fault, result, nonce):
        capture = Capture()
        result.update(events=capture.events, channel_health=capture.health)
        completion = "capture"
        try:
            with self.lock, self.db:
                image = self.db.execute("SELECT contents FROM artifacts WHERE digest=?",
                                        (result["flash_image_sha256"],)).fetchone()[0]
                self._checkpoint(run, "PRECHECK", result)
            self.bench.boot(image, nonce, fault, capture)
            result["observed_build_id"], outcome = precheck(capture, nonce, result["expected_build_id"])
            if outcome is None:
                self._action(run, "INTENT_RECORDED", result)
                self._action(run, "EXECUTING", result)
                self.bench.reconnect(image, result["challenge"], fault, capture)
                self._action(run, "CONFIRMED", result)
                result["peer_ready_at"] = capture.peer_ready_at
                outcome = judge(capture, result["challenge"], result["peer_ready_at"], result["deadline_ms"])
        except Exception as exc:
            completion = "adapter_error"
            outcome = ("INCONCLUSIVE", "PARTIAL", "UNKNOWN_PAUSED", f"Adapter error: {exc}")
        with self.lock, self.db:
            self._finish(run, result, outcome, completion)
