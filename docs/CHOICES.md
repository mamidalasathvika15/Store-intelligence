# CHOICES.md — Engineering Decision Log

Three decisions that shaped the architecture, with full reasoning.

---

## Decision 1: Detection Model — YOLOv8m

### Options Considered

| Model | Pros | Cons |
|-------|------|------|
| YOLOv8n (nano) | Fastest, smallest | Accuracy drops on partial occlusions, misses small persons at distance |
| YOLOv8m (medium) | Good accuracy/speed balance | ~300ms per frame on CPU |
| YOLOv8l/x (large) | Best accuracy | Too slow for real-time; 800ms+ per frame on T4 for 1080p |
| RT-DETR | Transformer-based, excellent accuracy | Slower than YOLO at inference, harder to integrate ByteTrack |
| MediaPipe Pose | Lightweight | Not designed for multi-person counting in crowded scenes |

### What AI Suggested
I asked Claude to evaluate these models for a retail CCTV use case at 1080p/15fps on a T4 GPU. It recommended YOLOv8s (small) as a starting point for speed, with an upgrade to YOLOv8m if accuracy was insufficient. It specifically called out that YOLOv8n struggles with partial occlusion cases — which the challenge spec explicitly lists as a known hard case in the footage.

### What I Chose and Why
**YOLOv8m.** The pipeline runs offline (Kaggle GPU, not live inference), so I don't have a strict latency budget. I care more about accuracy than processing speed for this batch workload. The 20-minute clips at 15fps = 18,000 frames per camera. Processing every 3rd frame at ~150ms each on T4 = ~15 minutes total processing time per clip — acceptable.

I rejected YOLOv8l because the marginal accuracy gain over YOLOv8m doesn't justify 2.5× the inference time for our person-detection task. The hard cases (partial occlusion, group entry) are better handled by improving the tracker and NMS settings than by using a larger backbone.

**Key parameter tuning**: I lowered the NMS IOU threshold to 0.45 (default is 0.7). This prevents adjacent people from being merged into one bounding box during group entry, which is the most common source of under-counting in retail environments.

---

## Decision 2: Event Schema Design

### The Core Question
Should zone_id be nullable for all events, or required for zone-type events? Should confidence be a threshold gate or always emitted? Should re-entry be a new ENTRY or a separate event type?

### Options Considered

**On confidence:**
- Option A: Only emit events with confidence ≥ 0.5 (cleaner stream, less noise)
- Option B: Emit all events with actual confidence value, let consumers filter

**On re-entry:**
- Option A: REENTRY = new ENTRY with same visitor_id
- Option B: REENTRY = distinct event type, doesn't start a new session

**On zone_id:**
- Option A: Always nullable, zone inferred by consumers
- Option B: Required for zone events, null for ENTRY/EXIT

### What AI Suggested
The LLM suggested Option A for confidence (threshold gate at 0.5) to keep the event stream clean for downstream analytics. It argued that low-confidence events add noise without value.

**I disagreed and chose Option B (emit everything).** My reasoning: confidence thresholding is a policy decision that belongs at the consumer layer, not the producer layer. If I gate at 0.5 in the pipeline, a downstream team that wants to retrain on borderline cases loses that data permanently. The challenge spec also explicitly says "do not suppress low-confidence events" — but even if it hadn't, this is the right engineering decision for a data pipeline.

For re-entry, I chose Option B (distinct REENTRY event type). This makes it unambiguous in the event stream that a session continuation occurred vs a fresh visit. The funnel logic uses ENTRY events to count unique visitors — REENTRY events don't increment the visitor count.

For zone_id, I chose Option B (required for zone events). Nullable zone_id on a ZONE_ENTER event is a schema bug, not a valid state. Better to fail validation at emit time than have null zone events reach the API.

### The Schema I Settled On
The metadata object carries optional enrichments (queue_depth, sku_zone, session_seq) rather than top-level fields. This keeps the core event schema stable and allows adding new metadata fields without breaking consumers that don't care about them.

---

## Decision 3: SQLite vs PostgreSQL for the API

### Options Considered

| Option | Pros | Cons |
|--------|------|------|
| SQLite | Zero ops, works in Docker with no additional services, simple for single-process | No concurrent writes, no horizontal scaling |
| PostgreSQL | Production-grade, concurrent writes, better query planner for complex analytics | Adds a service dependency, more setup |
| TimescaleDB | Designed for time-series, fast range queries on timestamp | Significant complexity, another service |
| DuckDB | Excellent analytical query performance | Less standard, no async driver |

### What AI Suggested
I asked Claude what storage engine to use for a retail analytics API that needs to answer range queries over event timestamps in real time. It recommended PostgreSQL with TimescaleDB extension for production, but SQLite for the challenge submission because "the acceptance gate tests will run on a single machine and TimescaleDB adds unnecessary setup friction."

**I agreed with the SQLite choice for the submission, but for a slightly different reason.** My reason: the evaluation is automated (`docker compose up`) and the reviewer has 10 minutes per submission. Any dependency beyond the Docker compose file is a submission risk. SQLite runs in-process with no network dependencies and zero configuration. If the DB file gets corrupted or the path is wrong, the error message is clear. With PostgreSQL, the API failing because the pg container isn't ready yet is a harder-to-diagnose timing issue.

### The Migration Path I'd Take for Production
The SQLAlchemy ORM layer makes this a one-line change in `database.py`:
```python
# Current
DATABASE_URL = "sqlite+aiosqlite:///./data/store_intelligence.db"

# Production
DATABASE_URL = "postgresql+asyncpg://user:pass@db:5432/store_intelligence"
```

All queries use SQLAlchemy ORM — no raw SQL strings. The only schema change needed for PostgreSQL is replacing `sqlite_insert(...).on_conflict_do_nothing()` in ingestion.py with the PostgreSQL equivalent (`insert(...).on_conflict_do_nothing()`), which is nearly identical syntax.

For 40 live stores, the bottleneck would be the conversion rate query (multiple correlated subqueries per transaction timestamp). I'd add a materialized view refreshed every 5 minutes for historical conversion data, and keep only the real-time delta computation in the hot path.

### One Thing I'd Change
The current `metrics.py` runs an O(T) loop over all POS transactions to compute conversion rate, where T = number of transactions today. For high-traffic stores with hundreds of transactions, this becomes expensive. I'd replace it with a pre-aggregated `converted_visitors` table updated by a trigger on POSTransaction inserts. I noted this in a TODO comment in `metrics.py` but didn't implement it for the submission — it's a performance optimisation, not a correctness issue.
