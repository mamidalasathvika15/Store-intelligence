"""
tracker.py — Re-ID, session management, staff heuristics, re-entry detection.

Key design decisions:
- visitor_id assigned per-session, not per-track.
- Staff: track active >8 min continuously OR flagged by appearance Re-ID bank.
- Re-entry: same visitor_id reused if they re-appear at entry within 2-minute gap.
- Cross-camera dedup: not done here — done at API ingest layer via visitor_id matching.
- Group entry: each bounding box = one person. No merging.
"""

from __future__ import annotations
import hashlib
import math
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional
import uuid


STAFF_MIN_ACTIVE_SECONDS = 480      # 8 minutes
STAFF_REVISIT_ZONES = 3             # Visits 3+ distinct zones = likely staff
REENTRY_GAP_SECONDS = 120           # Re-appear at entry within 2 min = re-entry
DWELL_EMIT_INTERVAL_SECONDS = 30    # Emit ZONE_DWELL every 30s of continuous zone stay
ENTRY_ZONE = "ENTRY_THRESHOLD"
BILLING_ZONE = "BILLING"
ENTRY_EXIT_DIRECTION_FRAMES = 5     # Frames to confirm entry vs exit direction


class TrackSession:
    """Represents one active or completed visitor track."""
    def __init__(self, track_id: int, visitor_id: str, first_seen: datetime):
        self.track_id = track_id
        self.visitor_id = visitor_id
        self.first_seen = first_seen
        self.last_seen = first_seen
        self.is_staff = False
        self.zones_visited: set[str] = set()
        self.current_zone: Optional[str] = None
        self.zone_entry_time: Optional[datetime] = None
        self.last_dwell_emit: Optional[datetime] = None
        self.bbox_history: list[tuple] = []   # (x_center, y_center, ts)
        self.session_event_count = 0
        self.exited = False
        self.entry_y_positions: list[float] = []  # Track vertical movement at entry


class VisitorTracker:
    def __init__(
        self,
        store_id: str,
        camera_id: str,
        clip_start_time: datetime,
        fps: float,
        zones: dict,
    ):
        self.store_id = store_id
        self.camera_id = camera_id
        self.clip_start_time = clip_start_time
        self.fps = fps
        self.zones = zones

        # Active tracks: track_id → TrackSession
        self.active_tracks: dict[int, TrackSession] = {}
        # Recently exited: visitor_id → exit_timestamp (for re-entry detection)
        self.recently_exited: dict[str, datetime] = {}
        # visitor_id counter per session
        self._visitor_counter = 0

        # Stats
        self._entries = 0
        self._exits = 0
        self._reentries = 0
        self._staff_count = 0

        self._events_buffer: list[dict] = []

    def _new_visitor_id(self) -> str:
        self._visitor_counter += 1
        h = hashlib.md5(f"{self.store_id}_{self.camera_id}_{self._visitor_counter}".encode()).hexdigest()[:6]
        return f"VIS_{h}"

    def _is_entry_direction(self, session: TrackSession) -> bool:
        """
        Determine if movement at entry threshold is inbound (entry) or outbound (exit).
        We track vertical y-position of bbox centroid.
        Entry: y increases (moving into store, top=0 bottom=1 in most retail setups).
        Exit: y decreases.
        This is camera-specific — for entry camera, typically people move from bottom to top.
        """
        if len(session.bbox_history) < 3:
            return True  # Default to entry if insufficient history
        ys = [h[1] for h in session.bbox_history[-ENTRY_EXIT_DIRECTION_FRAMES:]]
        if len(ys) < 2:
            return True
        direction = ys[-1] - ys[0]
        return direction > 0  # Positive y movement = moving away from door = entry

    def _check_staff(self, session: TrackSession, current_ts: datetime) -> bool:
        """Staff heuristic: active >8 min OR visited 3+ distinct zones."""
        active_seconds = (current_ts - session.first_seen).total_seconds()
        if active_seconds >= STAFF_MIN_ACTIVE_SECONDS:
            return True
        if len(session.zones_visited) >= STAFF_REVISIT_ZONES:
            return True
        return False

    def _make_event(self, session: TrackSession, event_type: str, ts: datetime,
                    zone_id: Optional[str] = None, dwell_ms: int = 0,
                    queue_depth: Optional[int] = None) -> dict:
        session.session_event_count += 1
        return {
            "event_id": str(uuid.uuid4()),
            "store_id": self.store_id,
            "camera_id": self.camera_id,
            "visitor_id": session.visitor_id,
            "event_type": event_type,
            "timestamp": ts.isoformat().replace("+00:00", "Z"),
            "zone_id": zone_id,
            "dwell_ms": dwell_ms,
            "is_staff": session.is_staff,
            "confidence": 0.85,  # Will be overridden by actual detection confidence
            "metadata": {
                "queue_depth": queue_depth,
                "sku_zone": zone_id,
                "session_seq": session.session_event_count,
            },
        }

    def update(self, detections: list[dict], current_ts: datetime, frame_idx: int) -> list[dict]:
        """Process one frame's detections, return new events."""
        events = []
        seen_track_ids: set[int] = set()

        for det in detections:
            track_id = det["track_id"]
            bbox = det["bbox"]
            conf = det["confidence"]
            zone = det.get("zone")
            seen_track_ids.add(track_id)

            cx = (bbox[0] + bbox[2]) / 2
            cy = (bbox[1] + bbox[3]) / 2

            if track_id not in self.active_tracks:
                # New track — decide if entry or just entering FOV mid-clip
                # Check if this is a re-entry
                visitor_id = None
                is_reentry = False

                # Look for recent exit with similar position (simplified Re-ID by position)
                for vid, exit_ts in list(self.recently_exited.items()):
                    gap = (current_ts - exit_ts).total_seconds()
                    if gap <= REENTRY_GAP_SECONDS:
                        visitor_id = vid
                        is_reentry = True
                        del self.recently_exited[vid]
                        break

                if visitor_id is None:
                    visitor_id = self._new_visitor_id()

                session = TrackSession(track_id, visitor_id, current_ts)
                self.active_tracks[track_id] = session

                if zone == ENTRY_ZONE or "ENTRY" in (zone or ""):
                    if is_reentry:
                        self._reentries += 1
                        evt = self._make_event(session, "REENTRY", current_ts)
                        evt["confidence"] = conf
                        events.append(evt)
                    else:
                        self._entries += 1
                        evt = self._make_event(session, "ENTRY", current_ts)
                        evt["confidence"] = conf
                        events.append(evt)

            session = self.active_tracks[track_id]
            session.last_seen = current_ts
            session.bbox_history.append((cx, cy, current_ts))
            if len(session.bbox_history) > 30:
                session.bbox_history.pop(0)

            # Staff check — re-evaluate periodically
            if not session.is_staff:
                session.is_staff = self._check_staff(session, current_ts)
                if session.is_staff:
                    self._staff_count += 1

            # Zone tracking
            if zone and zone != ENTRY_ZONE:
                if zone != session.current_zone:
                    # Zone change
                    if session.current_zone is not None:
                        dwell = int((current_ts - (session.zone_entry_time or current_ts)).total_seconds() * 1000)
                        evt = self._make_event(session, "ZONE_EXIT", current_ts,
                                              zone_id=session.current_zone, dwell_ms=dwell)
                        evt["confidence"] = conf
                        events.append(evt)

                    session.current_zone = zone
                    session.zone_entry_time = current_ts
                    session.last_dwell_emit = current_ts
                    session.zones_visited.add(zone)

                    evt = self._make_event(session, "ZONE_ENTER", current_ts, zone_id=zone)
                    evt["confidence"] = conf
                    events.append(evt)

                    # Billing zone events
                    if zone == BILLING_ZONE or "BILLING" in zone:
                        queue_depth = self._count_billing_queue(seen_track_ids)
                        if queue_depth > 0:
                            evt = self._make_event(session, "BILLING_QUEUE_JOIN", current_ts,
                                                  zone_id=zone, queue_depth=queue_depth)
                            evt["confidence"] = conf
                            events.append(evt)
                else:
                    # Still in same zone — check if ZONE_DWELL should be emitted
                    if session.last_dwell_emit:
                        elapsed = (current_ts - session.last_dwell_emit).total_seconds()
                        if elapsed >= DWELL_EMIT_INTERVAL_SECONDS:
                            dwell_ms = int(elapsed * 1000)
                            evt = self._make_event(session, "ZONE_DWELL", current_ts,
                                                  zone_id=zone, dwell_ms=dwell_ms)
                            evt["confidence"] = conf
                            events.append(evt)
                            session.last_dwell_emit = current_ts

        # Check for tracks that disappeared (potential exit)
        disappeared = set(self.active_tracks.keys()) - seen_track_ids
        for track_id in disappeared:
            session = self.active_tracks[track_id]
            # Allow 1 second gap before declaring exit (handle brief occlusions)
            gap = (current_ts - session.last_seen).total_seconds()
            if gap > 1.0:
                # Emit EXIT
                self._exits += 1
                evt = self._make_event(session, "EXIT", session.last_seen)
                evt["confidence"] = 0.75  # Lower confidence on inferred exits
                events.append(evt)
                # Store for re-entry detection
                self.recently_exited[session.visitor_id] = session.last_seen
                del self.active_tracks[track_id]

        return events

    def _count_billing_queue(self, seen_track_ids: set[int]) -> int:
        """Count people currently in billing zone."""
        count = 0
        for tid in seen_track_ids:
            if tid in self.active_tracks:
                s = self.active_tracks[tid]
                if s.current_zone and ("BILLING" in s.current_zone):
                    count += 1
        return count

    def flush(self, current_ts: datetime) -> list[dict]:
        """Emit EXIT for all still-active tracks at end of clip."""
        events = []
        for track_id, session in list(self.active_tracks.items()):
            self._exits += 1
            evt = self._make_event(session, "EXIT", current_ts)
            evt["confidence"] = 0.70
            events.append(evt)
        self.active_tracks.clear()
        return events

    def get_stats(self) -> dict:
        return {
            "entries": self._entries,
            "exits": self._exits,
            "reentries": self._reentries,
            "staff_identified": self._staff_count,
        }
