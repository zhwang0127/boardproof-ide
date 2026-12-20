"""Virtual time and synthetic channels for the JSON model only."""
import json

from boardproof_core.reconnect import Capture, RECONNECT_WINDOW_MS, judge, precheck

__all__ = ["VirtualBench", "Capture", "RECONNECT_WINDOW_MS", "judge", "precheck"]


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
