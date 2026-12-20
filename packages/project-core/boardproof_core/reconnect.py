"""sensor-reconnect/v2 observations and deterministic verdicts. No device or model dependencies."""
from dataclasses import dataclass, field
from typing import NamedTuple

RECONNECT_WINDOW_MS = 8000


@dataclass
class Capture:
    events: list = field(default_factory=list)
    health: dict = field(default_factory=lambda: {
        channel: {"daemon_ringbuffer_dropped_bytes": 0, "disconnect_events": 0}
        for channel in ("report_out", "aux_debug")})

    def add(self, channel, at_ms, kind, value=None):
        self.events.append(dict(id=f"e{len(self.events) + 1}", channel=channel,
                                at_ms=at_ms, kind=kind, value=value))

    @property
    def peer_ready_at(self):
        return next((e["at_ms"] for e in self.events if e["channel"] == "rig" and e["kind"] == "peer_ready"), None)


class Outcome(NamedTuple):
    verdict: str
    evidence_status: str
    rig_disposition: str
    reason_code: str


REASONS = {
    "BOOT_RESET": "Repeated resets during startup",
    "IMAGE_MISMATCH": "Active build differs",
    "NO_BOOT_RESPONSE": "No fresh boot response",
    "BRIDGE_LOST": "External bridge lost while target was alive",
    "REPORT_UNAVAILABLE": "Required channel unavailable",
    "NO_PEER_READY": "Peer readiness was not observed",
    "SEQUENCE_RECEIVED": "Ordered fresh samples arrived on report_out",
    "CAPTURE_INCOMPLETE": "Observation ended before deadline",
    "RECONNECT_TIMEOUT": "Required sequence missing at peer-ready deadline",
    "DAEMON_RESTART": "Daemon stopped before a terminal result; action not replayed",
    "ADAPTER_ERROR": "Adapter error",
}


def precheck(capture, nonce, expected):
    if any(e["channel"] == "rig" and e["kind"] == "reset_loop" for e in capture.events):
        return None, Outcome("FIRMWARE_FAIL", "COMPLETE", "READY", "BOOT_RESET")
    for event in capture.events:
        if event["channel"] == "report_out" and event["kind"] == "boot_response":
            reply = event["value"]
            if isinstance(reply, dict) and reply.get("nonce") == nonce and isinstance(reply.get("build_id"), str):
                if reply["build_id"] == expected:
                    return expected, None
                return reply["build_id"], Outcome("ACTIVE_IMAGE_MISMATCH", "COMPLETE", "READY", "IMAGE_MISMATCH")
    return None, Outcome("INCONCLUSIVE", "INSUFFICIENT", "READY", "NO_BOOT_RESPONSE")


def report_lost(capture):
    health = capture.health["report_out"]
    return (health["disconnect_events"] > 0 or health["daemon_ringbuffer_dropped_bytes"] > 0
            or any(e["channel"] == "report_out" and e["kind"] == "disconnect" for e in capture.events))


def judge(capture, challenge, ready, window):
    if report_lost(capture):
        alive = any(e["kind"] == "independent_heartbeat" and e["channel"] == "rig" for e in capture.events)
        external = any(e["channel"] == "report_out" and e["kind"] == "disconnect"
                       and e["value"] == "bridge_disconnect" for e in capture.events)
        if alive and external:
            return Outcome("RIG_FAULT", "PARTIAL", "OFFLINE_MANUAL_INTERVENTION", "BRIDGE_LOST")
        return Outcome("INCONCLUSIVE", "INSUFFICIENT", "OFFLINE_MANUAL_INTERVENTION", "REPORT_UNAVAILABLE")
    if ready is None:
        return Outcome("INCONCLUSIVE", "INSUFFICIENT", "READY", "NO_PEER_READY")
    end = ready + window
    samples = [e["value"] for e in capture.events if e["channel"] == "report_out"
               and e["kind"] == "sample" and ready <= e["at_ms"] <= end]
    if all(type(value) is int for value in samples) and samples == challenge:
        return Outcome("PASS", "COMPLETE", "READY", "SEQUENCE_RECEIVED")
    if any(e["channel"] == "rig" and e["kind"] == "capture_closed" and e["at_ms"] >= end
           for e in capture.events):
        return Outcome("FIRMWARE_FAIL", "COMPLETE", "READY", "RECONNECT_TIMEOUT")
    return Outcome("INCONCLUSIVE", "PARTIAL", "READY", "CAPTURE_INCOMPLETE")
