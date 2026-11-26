"""Virtual time and synthetic channels. The oracle only sees the captured observations."""
import json
from dataclasses import dataclass, field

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


class VirtualBench:
    def __init__(self, identity, after_power=None):
        self.identity = identity
        self.after_power = after_power

    def boot(self, image, nonce, fault, capture):
        firmware = json.loads(image)
        if fault == "boot_reset":
            capture.add("rig", 5, "reset_loop")
            return
        build = "rolled-back-image" if fault == "old_active" else firmware["build_id"]
        capture.add("report_out", 10, "boot_response", {"nonce": nonce, "build_id": build})

    def reconnect(self, image, sequence, fault, capture):
        if self.after_power:
            self.after_power()
        peer_ready_at = 100
        capture.add("rig", peer_ready_at, "peer_ready")
        capture.health["aux_debug"]["daemon_ringbuffer_dropped_bytes"] = 24
        if fault in {"bridge_disconnect", "cdc_disconnect"}:
            capture.health["report_out"]["disconnect_events"] += 1
            capture.add("report_out", 106, "disconnect", fault)
            if fault == "bridge_disconnect":
                capture.add("rig", 112, "independent_heartbeat")
        elif fault == "aux_replay":
            for i, value in enumerate(sequence):
                capture.add("aux_debug", 120 + i, "sample", value)
        elif json.loads(image)["resubscribe"]:
            for i, value in enumerate(sequence):
                capture.add("report_out", 120 + i, "sample", value)
        capture.add("rig", peer_ready_at + RECONNECT_WINDOW_MS, "capture_closed")


def precheck(capture, nonce, expected):
    if any(e["kind"] == "reset_loop" for e in capture.events):
        return None, ("FIRMWARE_FAIL", "COMPLETE", "READY", "Repeated resets during startup")
    for event in capture.events:
        if event["channel"] == "report_out" and event["kind"] == "boot_response":
            reply = event["value"]
            if reply["nonce"] == nonce:
                if reply["build_id"] == expected:
                    return expected, None
                return reply["build_id"], ("ACTIVE_IMAGE_MISMATCH", "COMPLETE", "READY", "Active build differs")
    return None, ("INCONCLUSIVE", "INSUFFICIENT", "READY", "No fresh boot response")


def judge(capture, challenge, ready, window):
    health = capture.health["report_out"]
    if health["disconnect_events"] or health["daemon_ringbuffer_dropped_bytes"]:
        alive = any(e["kind"] == "independent_heartbeat" and e["channel"] == "rig" for e in capture.events)
        external = any(e["kind"] == "disconnect" and e["value"] == "bridge_disconnect"
                       and e["channel"] == "report_out" for e in capture.events)
        if alive and external:
            return "RIG_FAULT", "PARTIAL", "OFFLINE_MANUAL_INTERVENTION", "External bridge lost while target was alive"
        return "INCONCLUSIVE", "INSUFFICIENT", "OFFLINE_MANUAL_INTERVENTION", "Required channel unavailable"
    if ready is None:
        return "INCONCLUSIVE", "INSUFFICIENT", "READY", "Peer readiness was not observed"
    samples = [e["value"] for e in capture.events if e["channel"] == "report_out"
               and e["kind"] == "sample" and ready <= e["at_ms"] <= ready + window]
    if samples == challenge:
        return "PASS", "COMPLETE", "READY", "Ordered fresh samples arrived on report_out"
    closed = any(e["channel"] == "rig" and e["kind"] == "capture_closed" and e["at_ms"] >= ready + window
                 for e in capture.events)
    if not closed:
        return "INCONCLUSIVE", "PARTIAL", "READY", "Observation ended before deadline"
    return "FIRMWARE_FAIL", "COMPLETE", "READY", "Required sequence missing at peer-ready deadline"
