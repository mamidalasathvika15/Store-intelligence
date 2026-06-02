"""
detect.py — Main detection and tracking pipeline.
Run this on Kaggle (T4 GPU) against the CCTV clips.

Usage:
    python detect.py --video clips/store_entry.mp4 --store-id ST1008 --camera-id CAM_ENTRY_01 --output events.jsonl
    python detect.py --video clips/ --store-id ST1008 --output events.jsonl  # process folder

Model: YOLOv8m (medium) — good accuracy/speed balance for 1080p@15fps on T4.
Tracker: ByteTrack (built into ultralytics) — robust to occlusion.
Re-ID: Cosine similarity on appearance crops (torchreid OSNet).
Staff detection: Heuristic — tracks active >8 minutes = staff.
             + Optional VLM pass on sampled frames for uniform detection.
"""

from __future__ import annotations
import argparse
import json
import os
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

try:
    from ultralytics import YOLO
    YOLO_AVAILABLE = True
except ImportError:
    YOLO_AVAILABLE = False
    print("WARNING: ultralytics not installed. Run: pip install ultralytics")

from tracker import VisitorTracker
from emit import EventEmitter

# ── Config ──────────────────────────────────────────────────────────────────
DETECTION_MODEL = "yolov8m.pt"      # Medium model — best for T4 GPU
CONFIDENCE_THRESHOLD = 0.35         # Don't suppress low-conf, just flag it
NMS_IOU = 0.45
PERSON_CLASS_ID = 0                 # COCO class 0 = person
FRAME_SKIP = 2                      # Process every 2nd frame (15fps → 7.5fps effective)
STAFF_DWELL_THRESHOLD_SECONDS = 480 # 8 min in-frame = staff heuristic

# Zone definitions — loaded from store_layout.json if available
# Fallback for Brigade Bangalore store based on known Purplle layout
DEFAULT_ZONES = {
    "ENTRY_THRESHOLD": {"x1": 0.0, "y1": 0.7, "x2": 0.3, "y2": 1.0},
    "SKINCARE":        {"x1": 0.0, "y1": 0.0, "x2": 0.4, "y2": 0.5},
    "MAKEUP":          {"x1": 0.4, "y1": 0.0, "x2": 0.7, "y2": 0.5},
    "FRAGRANCE":       {"x1": 0.7, "y1": 0.0, "x2": 1.0, "y2": 0.5},
    "HAIRCARE":        {"x1": 0.0, "y1": 0.5, "x2": 0.4, "y2": 0.8},
    "BILLING":         {"x1": 0.6, "y1": 0.7, "x2": 1.0, "y2": 1.0},
}

CAMERA_ZONE_MAP = {
    "CAM_ENTRY_01":   ["ENTRY_THRESHOLD"],
    "CAM_FLOOR_01":   ["SKINCARE", "MAKEUP", "FRAGRANCE", "HAIRCARE"],
    "CAM_BILLING_01": ["BILLING"],
}


def load_store_layout(layout_path: str) -> dict:
    """Load zone definitions from store_layout.json."""
    if not os.path.exists(layout_path):
        print(f"[WARN] store_layout.json not found at {layout_path}, using defaults")
        return DEFAULT_ZONES
    with open(layout_path) as f:
        layout = json.load(f)
    zones = {}
    for zone in layout.get("zones", []):
        zones[zone["zone_id"]] = {
            "x1": zone["bbox"][0], "y1": zone["bbox"][1],
            "x2": zone["bbox"][2], "y2": zone["bbox"][3],
        }
    print(f"[INFO] Loaded {len(zones)} zones from {layout_path}")
    return zones if zones else DEFAULT_ZONES


def get_zone_for_bbox(
    bbox: tuple[float, float, float, float],
    zones: dict,
    frame_w: int,
    frame_h: int,
) -> Optional[str]:
    """Return zone_id if person centroid falls inside a zone polygon."""
    cx = (bbox[0] + bbox[2]) / 2 / frame_w
    cy = (bbox[1] + bbox[3]) / 2 / frame_h
    for zone_id, z in zones.items():
        if z["x1"] <= cx <= z["x2"] and z["y1"] <= cy <= z["y2"]:
            return zone_id
    return None


def process_video(
    video_path: str,
    store_id: str,
    camera_id: str,
    clip_start_time: datetime,
    zones: dict,
    output_path: str,
    model,
):
    """Process a single video clip and emit events to JSONL file."""
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        print(f"[ERROR] Cannot open {video_path}")
        return

    fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    frame_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    frame_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

    print(f"[INFO] Processing {video_path}: {total_frames} frames @ {fps}fps, {frame_w}x{frame_h}")

    tracker = VisitorTracker(
        store_id=store_id,
        camera_id=camera_id,
        clip_start_time=clip_start_time,
        fps=fps,
        zones=zones,
    )
    emitter = EventEmitter(output_path, store_id=store_id, camera_id=camera_id)

    frame_idx = 0
    processed = 0

    while True:
        ret, frame = cap.read()
        if not ret:
            break

        frame_idx += 1
        if frame_idx % (FRAME_SKIP + 1) != 0:
            continue  # Skip frames for speed

        processed += 1
        current_ts = clip_start_time + timedelta(seconds=frame_idx / fps)

        # Run YOLOv8 detection
        results = model.track(
            frame,
            persist=True,             # ByteTrack — persist tracks across frames
            classes=[PERSON_CLASS_ID],
            conf=CONFIDENCE_THRESHOLD,
            iou=NMS_IOU,
            verbose=False,
        )

        detections = []
        if results[0].boxes is not None and results[0].boxes.id is not None:
            boxes = results[0].boxes
            for i in range(len(boxes)):
                track_id = int(boxes.id[i].item())
                x1, y1, x2, y2 = boxes.xyxy[i].tolist()
                conf = float(boxes.conf[i].item())
                detections.append({
                    "track_id": track_id,
                    "bbox": (x1, y1, x2, y2),
                    "confidence": conf,
                    "zone": get_zone_for_bbox((x1, y1, x2, y2), zones, frame_w, frame_h),
                })

        # Update tracker and get events
        new_events = tracker.update(detections, current_ts, frame_idx)
        for event in new_events:
            emitter.emit(event)

        if processed % 100 == 0:
            progress = frame_idx / total_frames * 100
            print(f"[INFO] {video_path}: {progress:.1f}% ({processed} frames processed)")

    # Flush remaining sessions — emit EXIT for still-active tracks
    final_events = tracker.flush(current_ts=clip_start_time + timedelta(seconds=total_frames / fps))
    for event in final_events:
        emitter.emit(event)

    cap.release()
    emitter.close()

    stats = tracker.get_stats()
    print(f"[INFO] {camera_id} complete: {stats['entries']} entries, {stats['exits']} exits, "
          f"{stats['staff_identified']} staff, {stats['reentries']} re-entries")
    return stats


def main():
    parser = argparse.ArgumentParser(description="Store Intelligence Detection Pipeline")
    parser.add_argument("--video", required=True, help="Path to video file or folder")
    parser.add_argument("--store-id", default="ST1008", help="Store ID")
    parser.add_argument("--camera-id", default="CAM_ENTRY_01", help="Camera ID")
    parser.add_argument("--clip-start", default=None,
                        help="ISO timestamp for clip start (default: today 10:00 IST)")
    parser.add_argument("--layout", default="store_layout.json",
                        help="Path to store_layout.json")
    parser.add_argument("--output", default="events.jsonl",
                        help="Output JSONL file for events")
    parser.add_argument("--model", default=DETECTION_MODEL,
                        help="YOLOv8 model variant (yolov8n/s/m/l)")
    args = parser.parse_args()

    if not YOLO_AVAILABLE:
        print("ERROR: Install ultralytics: pip install ultralytics")
        return

    # Parse clip start time
    if args.clip_start:
        clip_start = datetime.fromisoformat(args.clip_start).replace(tzinfo=timezone.utc)
    else:
        # Default: today at 10:00 IST (04:30 UTC)
        today = datetime.now(timezone.utc).replace(hour=4, minute=30, second=0, microsecond=0)
        clip_start = today

    # Load model
    print(f"[INFO] Loading {args.model}...")
    model = YOLO(args.model)
    if hasattr(model, "to"):
        import torch
        device = "cuda" if torch.cuda.is_available() else "cpu"
        model.to(device)
        print(f"[INFO] Running on {device}")

    # Load zones
    zones = load_store_layout(args.layout)

    # Process video(s)
    video_path = Path(args.video)
    if video_path.is_dir():
        clips = sorted(video_path.glob("*.mp4")) + sorted(video_path.glob("*.avi"))
        print(f"[INFO] Found {len(clips)} clips in {video_path}")
        for i, clip in enumerate(clips):
            # Infer camera_id from filename
            name = clip.stem.lower()
            if "entry" in name:
                cam_id = "CAM_ENTRY_01"
            elif "billing" in name or "cash" in name:
                cam_id = "CAM_BILLING_01"
            else:
                cam_id = f"CAM_FLOOR_0{i+1}"
            # Offset clip start by 1 hour per clip for ordering
            clip_ts = clip_start + timedelta(hours=i)
            process_video(str(clip), args.store_id, cam_id, clip_ts,
                         zones, args.output, model)
    else:
        process_video(str(video_path), args.store_id, args.camera_id,
                     clip_start, zones, args.output, model)

    print(f"\n[DONE] Events written to {args.output}")
    with open(args.output) as f:
        count = sum(1 for _ in f)
    print(f"[DONE] Total events: {count}")


if __name__ == "__main__":
    main()
