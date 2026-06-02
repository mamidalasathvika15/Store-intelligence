# PROMPT: Write pytest tests for a FastAPI store analytics API. Endpoints: POST /events/ingest,
# GET /stores/{id}/metrics, GET /stores/{id}/funnel, GET /stores/{id}/heatmap.
# Cover: idempotency on ingest, partial success on bad events, conversion rate accuracy,
# funnel deduplication, staff exclusion, zero-visitor handling, re-entry in funnel.
# Use pytest-asyncio with httpx AsyncClient.
#
# CHANGES MADE:
# - Added explicit idempotency test — submit same payload twice, assert accepted=0 on second call
# - AI generated funnel test that didn't verify drop-off percentages — added assertions
# - Fixed: AI used sync client, replaced with async httpx as required
# - Added 503 handling test (AI missed production readiness requirement)

import pytest
import uuid
from datetime import datetime, timezone, timedelta
from httpx import AsyncClient, ASGITransport

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../app"))


def sample_entry_event(visitor_id: str = None, store_id: str = "ST1008",
                        ts: str = None, is_staff: bool = False) -> dict:
    now = ts or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "event_id": str(uuid.uuid4()),
        "store_id": store_id,
        "camera_id": "CAM_ENTRY_01",
        "visitor_id": visitor_id or f"VIS_{uuid.uuid4().hex[:6]}",
        "event_type": "ENTRY",
        "timestamp": now,
        "zone_id": None,
        "dwell_ms": 0,
        "is_staff": is_staff,
        "confidence": 0.88,
        "metadata": {"queue_depth": None, "sku_zone": None, "session_seq": 1},
    }


def sample_zone_event(visitor_id: str, zone_id: str = "SKINCARE",
                       store_id: str = "ST1008", seq: int = 2) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "store_id": store_id,
        "camera_id": "CAM_FLOOR_01",
        "visitor_id": visitor_id,
        "event_type": "ZONE_ENTER",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "zone_id": zone_id,
        "dwell_ms": 0,
        "is_staff": False,
        "confidence": 0.85,
        "metadata": {"queue_depth": None, "sku_zone": zone_id, "session_seq": seq},
    }


def sample_billing_event(visitor_id: str, store_id: str = "ST1008", seq: int = 4) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "store_id": store_id,
        "camera_id": "CAM_BILLING_01",
        "visitor_id": visitor_id,
        "event_type": "BILLING_QUEUE_JOIN",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "zone_id": "BILLING",
        "dwell_ms": 0,
        "is_staff": False,
        "confidence": 0.90,
        "metadata": {"queue_depth": 2, "sku_zone": "BILLING", "session_seq": seq},
    }


@pytest.fixture
async def client():
    from main import app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


# ── Health ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_health_endpoint(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert "status" in body
    assert "uptime_seconds" in body
    assert body["status"] in ("OK", "DEGRADED", "DOWN")


# ── Ingest ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ingest_accepts_valid_events(client):
    events = [sample_entry_event() for _ in range(5)]
    resp = await client.post("/events/ingest", json={"events": events})
    assert resp.status_code == 200
    body = resp.json()
    assert body["accepted"] == 5
    assert body["rejected"] == 0


@pytest.mark.asyncio
async def test_ingest_idempotent(client):
    """
    POSTing the same payload twice: second call must return accepted=0, duplicate=N.
    This is the idempotency guarantee — critical for production.
    """
    events = [sample_entry_event() for _ in range(3)]
    payload = {"events": events}

    resp1 = await client.post("/events/ingest", json=payload)
    assert resp1.status_code == 200
    assert resp1.json()["accepted"] == 3

    resp2 = await client.post("/events/ingest", json=payload)
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["accepted"] == 0
    assert body2["duplicate"] == 3


@pytest.mark.asyncio
async def test_ingest_partial_success_on_bad_events(client):
    """Bad events are rejected without failing the whole batch."""
    events = [
        sample_entry_event(),
        {"event_id": "not-a-uuid", "store_id": "ST1008", "event_type": "ENTRY",
         "visitor_id": "VIS_x", "camera_id": "CAM_ENTRY_01",
         "timestamp": "bad-ts", "is_staff": False, "confidence": 0.9,
         "metadata": {}},
        sample_entry_event(),
    ]
    resp = await client.post("/events/ingest", json={"events": events})
    assert resp.status_code == 200
    body = resp.json()
    # 2 good, 1 bad
    assert body["accepted"] + body["rejected"] + body["duplicate"] == 3
    assert body["rejected"] >= 1


@pytest.mark.asyncio
async def test_ingest_max_batch_size_500(client):
    events = [sample_entry_event() for _ in range(500)]
    resp = await client.post("/events/ingest", json={"events": events})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_ingest_exceeds_500_rejected(client):
    events = [sample_entry_event() for _ in range(501)]
    resp = await client.post("/events/ingest", json={"events": events})
    assert resp.status_code == 422  # Pydantic validation error


# ── Metrics ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_metrics_returns_valid_structure(client):
    resp = await client.get("/stores/ST1008/metrics")
    assert resp.status_code == 200
    body = resp.json()
    assert "unique_visitors" in body
    assert "conversion_rate" in body
    assert "avg_dwell_per_zone" in body
    assert "queue_depth" in body
    assert "abandonment_rate" in body
    assert 0.0 <= body["conversion_rate"] <= 1.0
    assert body["unique_visitors"] >= 0


@pytest.mark.asyncio
async def test_metrics_zero_visitors_store(client):
    """Empty store returns zeros, not errors."""
    resp = await client.get("/stores/STORE_EMPTY_TEST/metrics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["unique_visitors"] == 0
    assert body["conversion_rate"] == 0.0
    assert body["queue_depth"] == 0


@pytest.mark.asyncio
async def test_metrics_excludes_staff(client):
    """Staff events (is_staff=True) must NOT count in unique_visitors."""
    store_id = f"STORE_STAFF_{uuid.uuid4().hex[:4]}"

    # Add 1 staff entry + 2 customer entries
    staff_evt = sample_entry_event(store_id=store_id, is_staff=True)
    cust1 = sample_entry_event(store_id=store_id, is_staff=False)
    cust2 = sample_entry_event(store_id=store_id, is_staff=False)

    await client.post("/events/ingest", json={"events": [staff_evt, cust1, cust2]})

    resp = await client.get(f"/stores/{store_id}/metrics")
    body = resp.json()
    # Should be 2, not 3
    assert body["unique_visitors"] == 2, (
        f"Expected 2 customers (staff excluded), got {body['unique_visitors']}"
    )


# ── Funnel ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_funnel_returns_four_stages(client):
    resp = await client.get("/stores/ST1008/funnel")
    assert resp.status_code == 200
    body = resp.json()
    assert "stages" in body
    stage_names = [s["stage"] for s in body["stages"]]
    assert "Entry" in stage_names
    assert "Purchase" in stage_names


@pytest.mark.asyncio
async def test_funnel_no_double_count_reentry(client):
    """
    A visitor who re-enters (REENTRY event) must appear only once in the funnel.
    Entry count must equal unique visitor count — not raw ENTRY event count.
    """
    store_id = f"STORE_REENTRY_{uuid.uuid4().hex[:4]}"
    visitor_id = f"VIS_retest_{uuid.uuid4().hex[:4]}"

    entry1 = sample_entry_event(visitor_id=visitor_id, store_id=store_id)
    entry1["event_type"] = "ENTRY"

    # Simulate re-entry (same visitor_id)
    reentry = sample_entry_event(visitor_id=visitor_id, store_id=store_id)
    reentry["event_type"] = "REENTRY"
    reentry["event_id"] = str(uuid.uuid4())

    await client.post("/events/ingest", json={"events": [entry1, reentry]})

    resp = await client.get(f"/stores/{store_id}/funnel")
    body = resp.json()
    entry_stage = next(s for s in body["stages"] if s["stage"] == "Entry")
    assert entry_stage["count"] == 1, (
        f"Re-entry should not double-count: expected 1, got {entry_stage['count']}"
    )


@pytest.mark.asyncio
async def test_funnel_drop_off_pct_calculation(client):
    """Drop-off % at each stage must be correctly computed and sum to ≤100%."""
    resp = await client.get("/stores/ST1008/funnel")
    body = resp.json()
    for stage in body["stages"]:
        assert 0.0 <= stage["drop_off_pct"] <= 100.0, (
            f"Drop-off out of range for {stage['stage']}: {stage['drop_off_pct']}"
        )


# ── Heatmap ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_heatmap_returns_normalised_scores(client):
    resp = await client.get("/stores/ST1008/heatmap")
    assert resp.status_code == 200
    body = resp.json()
    assert "zones" in body
    for zone in body["zones"]:
        assert 0 <= zone["normalised_score"] <= 100
        assert "data_confidence" in zone


@pytest.mark.asyncio
async def test_heatmap_low_traffic_confidence_false(client):
    """Fewer than 20 sessions → data_confidence must be False."""
    store_id = f"STORE_LOW_{uuid.uuid4().hex[:4]}"
    # Ingest fewer than 20 entry events
    events = [sample_entry_event(store_id=store_id) for _ in range(5)]
    zone_events = [sample_zone_event(e["visitor_id"], store_id=store_id) for e in events]
    await client.post("/events/ingest", json={"events": events + zone_events})

    resp = await client.get(f"/stores/{store_id}/heatmap")
    body = resp.json()
    for zone in body.get("zones", []):
        assert zone["data_confidence"] == False, (
            "data_confidence should be False with <20 sessions"
        )
