# Store Intelligence API

Real-time retail analytics from CCTV footage. Built for Purplle Brigade Road Bangalore (ST1008).

**North Star Metric**: Offline store conversion rate = customers who purchased ÷ total unique visitors.

---

## Quick Start (5 commands)

```bash
git clone <your-repo-url> store-intelligence
cd store-intelligence
cp data/Brigade_Bangalore_10_April_26.csv app/data/pos_transactions.csv   # copy your POS data
docker compose up --build
curl http://localhost:8000/stores/ST1008/metrics | python3 -m json.tool
```

The API is live at `http://localhost:8000`. The dashboard is at `http://localhost:3000`.

---

## Running the Detection Pipeline

### On Kaggle (recommended — free T4 GPU)

1. Upload your video clips as a Kaggle dataset named `store-cctv-clips`
2. Upload the `pipeline/` folder as a Kaggle dataset named `store-intelligence-pipeline`
3. Open `pipeline/kaggle_detection.ipynb` on Kaggle with **GPU T4 x2** enabled
4. Run all cells — this generates `events.jsonl`
5. Download `events.jsonl` and place it at `data/events.jsonl`

### Locally (CPU — slower)

```bash
cd pipeline
pip install -r requirements.txt
python detect.py \
    --video ../clips/ \
    --store-id ST1008 \
    --clip-start 2026-04-10T04:30:00Z \
    --layout ../data/store_layout.json \
    --output ../data/events.jsonl
```

### Feed events into the API

```bash
# Once the API is running via docker compose:
bash pipeline/run.sh ./clips http://localhost:8000

# Or feed the pre-generated JSONL directly:
python3 pipeline/feed_events.py --file data/events.jsonl --api http://localhost:8000
```

---

## API Endpoints

| Endpoint | Description |
|----------|-------------|
| `POST /events/ingest` | Ingest up to 500 events. Idempotent by `event_id`. |
| `GET /stores/{id}/metrics` | Unique visitors, conversion rate, zone dwell, queue depth |
| `GET /stores/{id}/funnel` | Entry → Zone → Billing → Purchase with drop-off % |
| `GET /stores/{id}/heatmap` | Zone visit frequency normalised 0–100 |
| `GET /stores/{id}/anomalies` | Queue spikes, dead zones, conversion drops, stale feeds |
| `GET /health` | Service status, last event per store, stale feed warnings |

### Example responses

```bash
# Metrics
curl http://localhost:8000/stores/ST1008/metrics

# Funnel
curl http://localhost:8000/stores/ST1008/funnel

# Anomalies
curl http://localhost:8000/stores/ST1008/anomalies

# Health
curl http://localhost:8000/health
```

---

## Live Dashboard

Terminal dashboard (updates every 3 seconds):

```bash
python dashboard/live.py --api http://localhost:8000 --store ST1008
```

Web dashboard is served at `http://localhost:3000` when running via `docker compose up`.

---

## Running Tests

```bash
cd store-intelligence
pip install -r app/requirements.txt
pytest tests/ -v --tb=short
```

Expected coverage: >70% of API business logic.

---

## Architecture

```
CCTV Clips
    │
    ▼
YOLOv8m + ByteTrack          ← detect.py, tracker.py
    │  (Kaggle T4 GPU)
    ▼
events.jsonl                  ← emit.py (validated JSONL)
    │
    ▼
POST /events/ingest           ← ingestion.py (idempotent, batched)
    │
    ├─→ SQLite DB             ← database.py
    │
    ├─→ GET /metrics          ← metrics.py (POS correlation)
    ├─→ GET /funnel           ← funnel.py (session dedup)
    ├─→ GET /heatmap          ← heatmap.py (normalised scores)
    ├─→ GET /anomalies        ← anomalies.py (real-time alerts)
    └─→ GET /health           ← health.py (stale feed detection)
```

Full architecture documentation: [docs/DESIGN.md](docs/DESIGN.md)  
Engineering decisions: [docs/CHOICES.md](docs/CHOICES.md)

---

## Project Structure

```
store-intelligence/
├── pipeline/
│   ├── detect.py               # Main detection + tracking script
│   ├── tracker.py              # Re-ID, staff heuristics, re-entry
│   ├── emit.py                 # Event schema validation + JSONL output
│   ├── kaggle_detection.ipynb  # Kaggle GPU notebook
│   ├── run.sh                  # One-command pipeline + ingest
│   └── requirements.txt
├── app/
│   ├── main.py                 # FastAPI entrypoint + middleware
│   ├── models.py               # Pydantic event schema
│   ├── database.py             # SQLAlchemy + SQLite
│   ├── ingestion.py            # Ingest + idempotency
│   ├── metrics.py              # Real-time metric computation
│   ├── funnel.py               # Conversion funnel
│   ├── heatmap.py              # Zone heatmap
│   ├── anomalies.py            # Anomaly detection
│   ├── health.py               # Health endpoint
│   ├── logging_config.py       # Structured JSON logging
│   ├── Dockerfile
│   └── requirements.txt
├── tests/
│   ├── test_pipeline.py        # Schema, edge cases, group entry
│   ├── test_metrics.py         # API endpoints, idempotency, staff exclusion
│   └── test_anomalies.py       # Queue spike, dead zone, stale feed
├── dashboard/
│   ├── live.py                 # Terminal dashboard
│   └── Dockerfile
├── docs/
│   ├── DESIGN.md               # Architecture + AI-assisted decisions
│   └── CHOICES.md              # 3 engineering decisions with full reasoning
├── data/
│   ├── store_layout.json       # Zone definitions for ST1008
│   └── sample_events.jsonl     # 10 example events for validation
├── docker-compose.yml
├── pytest.ini
└── README.md
```

---

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/store_intelligence.db` | DB connection |
| `POS_CSV_PATH` | `/app/data/pos_transactions.csv` | Path to POS transactions CSV |
| `STORE_ID` | `ST1008` | Default store ID for POS seeding |
| `LOG_LEVEL` | `INFO` | Log level (DEBUG/INFO/WARNING) |
