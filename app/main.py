"""
Store Intelligence API — FastAPI entrypoint.
All requests log: trace_id, store_id, endpoint, latency_ms, event_count, status_code.
"""

from __future__ import annotations
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, Depends, Request, Response, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db, init_db, load_pos_from_csv
from ingestion import ingest_events
from metrics import compute_metrics
from funnel import compute_funnel
from heatmap import compute_heatmap
from anomalies import detect_anomalies
from health import get_health
from models import IngestRequest, IngestResponse
from logging_config import configure_logging, get_logger

configure_logging()
logger = get_logger(__name__)

POS_CSV_PATH = os.getenv("POS_CSV_PATH", "/app/data/pos_transactions.csv")
STORE_ID = os.getenv("STORE_ID", "ST1008")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    logger.info("database_initialized")
    # Seed POS data if CSV exists
    if os.path.exists(POS_CSV_PATH):
        try:
            load_pos_from_csv(POS_CSV_PATH, store_id=STORE_ID)
            logger.info("pos_data_seeded", path=POS_CSV_PATH)
        except Exception as e:
            logger.warning("pos_seed_failed", error=str(e))
    yield
    logger.info("api_shutdown")


app = FastAPI(
    title="Store Intelligence API",
    version="1.0.0",
    description="Real-time retail analytics from CCTV event streams",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Request logging middleware ─────────────────────────────────────────────
@app.middleware("http")
async def logging_middleware(request: Request, call_next):
    trace_id = str(uuid.uuid4())[:8]
    request.state.trace_id = trace_id
    start = time.perf_counter()

    try:
        response: Response = await call_next(request)
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        store_id = request.path_params.get("store_id", "-")
        logger.info(
            "request",
            trace_id=trace_id,
            store_id=store_id,
            endpoint=request.url.path,
            method=request.method,
            latency_ms=latency_ms,
            status_code=response.status_code,
        )
        return response
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.error(
            "request_error",
            trace_id=trace_id,
            endpoint=request.url.path,
            latency_ms=latency_ms,
            error=str(exc),
        )
        return JSONResponse(
            status_code=500,
            content={"error": "internal_server_error", "trace_id": trace_id},
        )


# ── Database availability guard ────────────────────────────────────────────
async def require_db(db: AsyncSession = Depends(get_db)):
    try:
        yield db
    except Exception as exc:
        logger.error("db_unavailable", error=str(exc))
        raise HTTPException(
            status_code=503,
            detail={"error": "database_unavailable", "message": str(exc)},
        )


# ── Endpoints ──────────────────────────────────────────────────────────────

@app.post("/events/ingest", response_model=IngestResponse, status_code=200)
async def ingest(
    request: Request,
    payload: IngestRequest,
    db: AsyncSession = Depends(require_db),
):
    """
    Ingest up to 500 events per call. Idempotent by event_id.
    Returns partial success if some events are malformed.
    """
    trace_id = getattr(request.state, "trace_id", "-")
    result = await ingest_events(payload.events, db, trace_id=trace_id)
    logger.info(
        "ingest_summary",
        trace_id=trace_id,
        event_count=len(payload.events),
        accepted=result.accepted,
        rejected=result.rejected,
        duplicate=result.duplicate,
    )
    return result


@app.get("/stores/{store_id}/metrics")
async def metrics(store_id: str, db: AsyncSession = Depends(require_db)):
    """
    Real-time store metrics: unique visitors, conversion rate,
    avg dwell per zone, queue depth, abandonment rate.
    """
    return await compute_metrics(store_id, db)


@app.get("/stores/{store_id}/funnel")
async def funnel(store_id: str, db: AsyncSession = Depends(require_db)):
    """
    Conversion funnel: Entry → Zone Visit → Billing Queue → Purchase.
    Session-level, re-entries deduplicated.
    """
    return await compute_funnel(store_id, db)


@app.get("/stores/{store_id}/heatmap")
async def heatmap(store_id: str, db: AsyncSession = Depends(require_db)):
    """
    Zone visit frequency + avg dwell, normalised 0–100.
    Includes data_confidence flag for low-traffic windows.
    """
    return await compute_heatmap(store_id, db)


@app.get("/stores/{store_id}/anomalies")
async def anomalies(store_id: str, db: AsyncSession = Depends(require_db)):
    """
    Active anomalies: queue spike, conversion drop, dead zone, stale feed.
    Each includes severity and suggested_action.
    """
    return await detect_anomalies(store_id, db)


@app.get("/health")
async def health(db: AsyncSession = Depends(require_db)):
    """
    Service health: last event per store, stale feed warnings.
    """
    return await get_health(db)
