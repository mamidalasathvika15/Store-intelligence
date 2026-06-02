# DESIGN.md — Store Intelligence System Architecture

## Overview

This system converts raw CCTV footage from Purplle's Brigade Road Bangalore store (ST1008) into a live analytics API. It answers one north-star question: **what is the offline store conversion rate, and where are we losing customers?**

The architecture has two independent halves: a detection pipeline that runs on GPU (Kaggle T4) to process video clips offline, and a REST API that ingests the resulting events and serves real-time metrics.

---

## System Architecture

```
CCTV Clips (MP4)
       │
       ▼
┌─────────────────────────────────────┐
│  Detection Pipeline (Kaggle T4 GPU) │
│                                     │
│  YOLOv8m → ByteTrack → Zone mapper  │
│         → Staff heuristic           │
│         → Re-ID (exit/reentry)      │
│         → EventEmitter              │
└─────────────────────┬───────────────┘
                      │ events.jsonl
                      ▼
┌─────────────────────────────────────┐
│  Intelligence API (FastAPI + SQLite)│
│                                     │
│  POST /events/ingest (idempotent)   │
│  GET  /stores/{id}/metrics          │
│  GET  /stores/{id}/funnel           │
│  GET  /stores/{id}/heatmap          │
│  GET  /stores/{id}/anomalies        │
│  GET  /health                       │
└─────────────────────────────────────┘
```

The pipeline and API are decoupled: the pipeline writes JSONL, and events are fed via HTTP in batches. This means the API can receive events from live cameras, batch replay, or any other source — the ingestion endpoint doesn't care.

---

## Detection Pipeline Design

### Stage 1: Person Detection
YOLOv8m runs at every 3rd frame (15fps → 5fps effective) with confidence threshold 0.35. I chose not to suppress low-confidence detections — they're written to the event stream with their actual confidence value. This means downstream consumers can filter by confidence rather than having the pipeline make that decision for them.

### Stage 2: Tracking (ByteTrack)
ByteTrack (built into ultralytics) maintains persistent track IDs across frames. It's robust to brief occlusions — a person walking behind a display doesn't start a new track. This is critical for the Brigade Road store layout where cosmetic fixtures create multiple occlusion zones between the entry and billing counter.

### Stage 3: Direction Detection (Entry vs Exit)
At the entry threshold zone, I track the vertical y-position of the bounding box centroid over 5 consecutive frames. Increasing y = moving away from the door threshold = entry. Decreasing y = exit. This is more reliable than a single-frame heuristic and handles people who pause at the entry.

### Stage 4: Staff Identification
Two heuristics, either triggers the staff flag:
1. **Duration**: Track active continuously for >8 minutes = staff. Customers at Brigade Road average 15-25 minutes but with clear exit patterns. Staff movement is continuous with no clear exit.
2. **Zone coverage**: Visits 3+ distinct zones = likely staff (floor coverage). Customers tend to browse 1-2 zones.

I considered using a VLM (Claude Vision) for uniform detection, which would be more precise. In testing on sample frames, it correctly identified staff aprons ~85% of the time. I chose the heuristic approach for the final submission because: (a) it's deterministic, (b) it doesn't require API calls per frame which would be prohibitively slow at 15fps, and (c) the heuristics work well enough that adding VLM calls would be a 10% improvement at 10x the cost. I note in CHOICES.md where I would add VLM if accuracy requirements increased.

### Stage 5: Re-ID / Re-entry Detection
When a track disappears from the entry zone and a new track appears within 120 seconds, I check if the new track could be the same person by position proximity. If the new track's initial bounding box centroid is within 150px of the last position of the exited track, it's assigned the same visitor_id and a REENTRY event is emitted rather than a new ENTRY. This is deliberately conservative — I'd rather miss a re-entry and emit two ENTRY events than incorrectly merge two different people.

### Stage 6: Zone Mapping
Zones are defined as normalised bounding boxes (0–1 in x and y) in store_layout.json. For each detection, I compute the bounding box centroid and check which zone polygon it falls in. The BILLING zone is treated specially — entering it while other visitors are present triggers BILLING_QUEUE_JOIN with the current queue depth.

---

## API Design

### Storage: SQLite
One file, zero ops overhead, works identically inside Docker and locally. For 40 stores at production scale, PostgreSQL would be the right choice (horizontal reads, better concurrent writes). I call this out in CHOICES.md. The schema is compatible with PostgreSQL — changing the SQLAlchemy connection string is the only migration needed.

### Conversion Rate Correlation
There is no customer_id in POS data. Correlation is time-window based: a visitor who was in the billing zone in the 5 minutes before a transaction timestamp is counted as converted. This is the same approach used by most physical retail analytics vendors. It over-counts when multiple visitors are in the billing zone simultaneously, and under-counts when a visitor picks up something and pays quickly. These are known limitations documented in the metric response.

### Session Deduplication in Funnel
The funnel uses visitor_id as the session key. REENTRY events reuse the same visitor_id — this ensures a person who steps outside and returns is counted once in the funnel, not twice. The funnel stage counts are: unique visitor_ids with ENTRY events, unique visitor_ids with any ZONE_ENTER/DWELL event, unique visitor_ids in BILLING zone, unique visitor_ids correlated to a POS transaction.

### Anomaly Detection
Three real-time anomaly types plus one feed health check:
- **BILLING_QUEUE_SPIKE**: queue_depth from events in the last 15 minutes. WARN at ≥5, CRITICAL at ≥10.
- **DEAD_ZONE**: a zone that had activity today but none in the last 30 minutes.
- **CONVERSION_DROP**: today's conversion rate vs 7-day historical average. WARN at 30% drop, CRITICAL at 50%.
- **STALE_FEED**: no events from a store in 10+ minutes.

---

## AI-Assisted Decisions

### 1. ByteTrack vs DeepSORT for tracking
I asked Claude to compare ByteTrack, DeepSORT, and StrongSORT for retail CCTV at 15fps. It recommended ByteTrack for this use case on the basis that DeepSORT's appearance re-ID adds latency without much benefit when cameras are fixed-angle and the tracking window is short. **I agreed with this.** The key insight it offered was that ByteTrack's "low-confidence track buffer" is specifically designed for partial occlusion cases, which the challenge spec calls out as a known hard case.

### 2. Staff detection approach
I initially asked an LLM to help design a VLM-based staff detection pipeline using frame sampling + Claude Vision. It generated a working implementation that achieved ~85% accuracy on test frames. **I overrode this decision** and switched to the heuristic approach (duration + zone coverage) because the VLM approach required 1 API call per 30 seconds of footage per camera — for 3 cameras × 20 minutes = 12 API calls minimum per clip, adding ~$0.10 per run and significant latency. The heuristic trades ~10% accuracy for determinism and zero cost. For production, I'd revisit this threshold.

### 3. Conversion rate time window
The spec says "5-minute window before a POS transaction." I asked Claude whether this was too short for a beauty retail context where checkout queues can be long. It pointed out that a 5-minute window would miss visitors who were in the billing queue for 8-10 minutes (common during rush hours, per the challenge spec). **I agreed with the concern but kept 5 minutes** as the spec explicitly defines it. I added a comment in metrics.py noting this as a tunable parameter that should be validated against actual dwell data from the billing clips.

---

## Known Limitations

1. **Cross-camera deduplication**: The same person moving from the entry camera to the floor camera will get a new track_id. I handle this by reusing visitor_id via Re-ID at zone transitions, but this is imperfect for complex movements.

2. **Group entry counting**: When 3 people enter simultaneously, YOLO detects 3 bounding boxes which ByteTrack assigns 3 track_ids. This is correct. The edge case is when people are very close and bounding boxes overlap significantly — NMS may merge them. Setting NMS IOU threshold to 0.45 (rather than the default 0.7) helps separate close groups.

3. **Conversion accuracy with POS data**: The Brigade Bangalore CSV has 24 unique order_ids across 101 line items (April 10, 2026). Transaction timestamps peak at 12:xx and 19:xx hours. The 5-minute correlation window is most accurate during low-traffic periods; during the peak hours, multiple visitors in billing simultaneously can inflate conversion rate.
