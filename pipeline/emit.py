"""
emit.py — Validate and write events to JSONL output.
Schema validation matches challenge spec exactly.
Low-confidence events are written with confidence value — never suppressed.
"""

from __future__ import annotations
import json
import uuid
from datetime import datetime
from typing import Optional


REQUIRED_FIELDS = [
    "event_id", "store_id", "camera_id", "visitor_id",
    "event_type", "timestamp", "is_staff", "confidence", "metadata"
]

VALID_EVENT_TYPES = {
    "ENTRY", "EXIT", "ZONE_ENTER", "ZONE_EXIT", "ZONE_DWELL",
    "BILLING_QUEUE_JOIN", "BILLING_QUEUE_ABANDON", "REENTRY"
}


def validate_event(event: dict) -> tuple[bool, Optional[str]]:
    """Returns (is_valid, error_message)."""
    for field in REQUIRED_FIELDS:
        if field not in event:
            return False, f"Missing required field: {field}"

    if event["event_type"] not in VALID_EVENT_TYPES:
        return False, f"Invalid event_type: {event['event_type']}"

    try:
        uuid.UUID(event["event_id"])
    except (ValueError, AttributeError):
        return False, f"Invalid event_id (must be UUID v4): {event['event_id']}"

    conf = event.get("confidence", -1)
    if not (0.0 <= conf <= 1.0):
        return False, f"Confidence out of range [0,1]: {conf}"

    meta = event.get("metadata", {})
    if not isinstance(meta, dict):
        return False, "metadata must be an object"

    # zone_id required for zone events
    zone_required_types = {"ZONE_ENTER", "ZONE_EXIT", "ZONE_DWELL",
                           "BILLING_QUEUE_JOIN", "BILLING_QUEUE_ABANDON"}
    if event["event_type"] in zone_required_types and not event.get("zone_id"):
        return False, f"zone_id required for {event['event_type']}"

    return True, None


class EventEmitter:
    """Writes validated events to a JSONL file. Thread-safe for single-process use."""

    def __init__(self, output_path: str, store_id: str, camera_id: str):
        self.output_path = output_path
        self.store_id = store_id
        self.camera_id = camera_id
        self._file = open(output_path, "a", encoding="utf-8")
        self._written = 0
        self._rejected = 0

    def emit(self, event: dict) -> bool:
        """Validate and write event. Returns True if written."""
        # Ensure required fields have defaults
        event.setdefault("event_id", str(uuid.uuid4()))
        event.setdefault("store_id", self.store_id)
        event.setdefault("camera_id", self.camera_id)
        event.setdefault("dwell_ms", 0)
        event.setdefault("zone_id", None)
        event.setdefault("metadata", {"queue_depth": None, "sku_zone": None, "session_seq": 0})

        is_valid, error = validate_event(event)
        if not is_valid:
            self._rejected += 1
            print(f"[WARN] Event rejected ({error}): {event.get('event_type')} / {event.get('visitor_id')}")
            return False

        self._file.write(json.dumps(event) + "\n")
        self._file.flush()
        self._written += 1
        return True

    def close(self):
        self._file.close()
        print(f"[INFO] EventEmitter: {self._written} events written, {self._rejected} rejected")

    def get_stats(self) -> dict:
        return {"written": self._written, "rejected": self._rejected}
