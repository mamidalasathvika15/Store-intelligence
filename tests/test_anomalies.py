# PROMPT: Write pytest tests for retail store anomaly detection. Cover: queue spike (WARN at 5,
# CRITICAL at 10), dead zone detection (30 min no visits), conversion drop vs baseline,
# stale feed (>10 min since last event), severity levels INFO/WARN/CRITICAL,
# suggested_action present on each anomaly.
#
# CHANGES MADE:
# - AI generated stale feed test using mocked datetime — replaced with direct DB manipulation
# - Added test that verifies suggested_action is non-empty string (AI missed this spec requirement)
# - Added test that empty store does NOT raise anomalies for zero-data (AI's test would false-positive)
# - Parameterized severity test (AI wrote 3 separate identical tests)

import pytest
import uuid
from datetime import datetime, timezone, timedelta
from httpx import AsyncClient, ASGITransport

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../app"))


def billing_join_event(visitor_id: str, store_id: str, queue_depth: int,
                        minutes_ago: int = 5) -> dict:
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
    return {
        "event_id": str(uuid.uuid4()),
        "store_id": store_id,
        "camera_id": "CAM_BILLING_01",
        "visitor_id": visitor_id,
        "event_type": "BILLING_QUEUE_JOIN",
        "timestamp": ts.isoformat().replace("+00:00", "Z"),
        "zone_id": "BILLING",
        "dwell_ms": 0,
        "is_staff": False,
        "confidence": 0.88,
        "metadata": {"queue_depth": queue_depth, "sku_zone": "BILLING", "session_seq": 1},
    }


def zone_event_minutes_ago(visitor_id: str, store_id: str, zone: str, minutes_ago: int) -> dict:
    ts = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return {
        "event_id": str(uuid.uuid4()),
        "store_id": store_id,
        "camera_id": "CAM_FLOOR_01",
        "visitor_id": visitor_id,
        "event_type": "ZONE_ENTER",
        "timestamp": ts.isoformat().replace("+00:00", "Z"),
        "zone_id": zone,
        "dwell_ms": 0,
        "is_staff": False,
        "confidence": 0.82,
        "metadata": {"queue_depth": None, "sku_zone": zone, "session_seq": 1},
    }


@pytest.fixture
async def client():
    from main import app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


# ── Anomaly structure ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_anomalies_endpoint_structure(client):
    resp = await client.get("/stores/ST1008/anomalies")
    assert resp.status_code == 200
    body = resp.json()
    assert "anomalies" in body
    assert "checked_at" in body
    assert isinstance(body["anomalies"], list)


@pytest.mark.asyncio
async def test_each_anomaly_has_required_fields(client):
    """Every anomaly must include: anomaly_type, severity, suggested_action, description."""
    store_id = f"STORE_ANOM_{uuid.uuid4().hex[:4]}"
    # Create a queue spike condition
    events = [
        billing_join_event(f"VIS_{i:04x}", store_id, queue_depth=12, minutes_ago=2)
        for i in range(12)
    ]
    await client.post("/events/ingest", json={"events": events})

    resp = await client.get(f"/stores/{store_id}/anomalies")
    body = resp.json()

    for anomaly in body["anomalies"]:
        assert "anomaly_type" in anomaly
        assert "severity" in anomaly
        assert "suggested_action" in anomaly
        assert len(anomaly["suggested_action"]) > 0, "suggested_action must not be empty"
        assert "description" in anomaly
        assert anomaly["severity"] in ("INFO", "WARN", "CRITICAL")


# ── Queue spike ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("queue_depth,expected_severity", [
    (4,  None),       # Below threshold — no anomaly
    (6,  "WARN"),     # Above 5 threshold
    (11, "CRITICAL"), # Above 10 threshold
])
async def test_queue_spike_severity(client, queue_depth, expected_severity):
    store_id = f"STORE_Q_{uuid.uuid4().hex[:4]}"
    events = [
        billing_join_event(f"VIS_{i:04x}", store_id, queue_depth=queue_depth, minutes_ago=3)
        for i in range(queue_depth)
    ]
    await client.post("/events/ingest", json={"events": events})

    resp = await client.get(f"/stores/{store_id}/anomalies")
    body = resp.json()
    queue_anomalies = [a for a in body["anomalies"] if a["anomaly_type"] == "BILLING_QUEUE_SPIKE"]

    if expected_severity is None:
        assert len(queue_anomalies) == 0, f"Should not flag queue at depth {queue_depth}"
    else:
        assert len(queue_anomalies) == 1
        assert queue_anomalies[0]["severity"] == expected_severity


# ── Dead zone ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_dead_zone_detected(client):
    """A zone with no visits in 30+ minutes should be flagged as DEAD_ZONE."""
    store_id = f"STORE_DEAD_{uuid.uuid4().hex[:4]}"
    # Add zone event 35 minutes ago
    old_event = zone_event_minutes_ago("VIS_old", store_id, "FRAGRANCE", minutes_ago=35)
    await client.post("/events/ingest", json={"events": [old_event]})

    resp = await client.get(f"/stores/{store_id}/anomalies")
    body = resp.json()
    dead_zone_anomalies = [a for a in body["anomalies"] if a["anomaly_type"] == "DEAD_ZONE"]
    assert len(dead_zone_anomalies) >= 1
    zone_names = [a["description"] for a in dead_zone_anomalies]
    assert any("FRAGRANCE" in d for d in zone_names)


@pytest.mark.asyncio
async def test_active_zone_not_dead(client):
    """A zone with a recent visit should NOT be flagged."""
    store_id = f"STORE_ACTIVE_{uuid.uuid4().hex[:4]}"
    recent = zone_event_minutes_ago("VIS_active", store_id, "SKINCARE", minutes_ago=5)
    await client.post("/events/ingest", json={"events": [recent]})

    resp = await client.get(f"/stores/{store_id}/anomalies")
    body = resp.json()
    skincare_dead = [
        a for a in body["anomalies"]
        if a["anomaly_type"] == "DEAD_ZONE" and "SKINCARE" in a["description"]
    ]
    assert len(skincare_dead) == 0


# ── Stale feed ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stale_feed_detected_for_old_events(client):
    """If last event was >10 min ago, STALE_FEED anomaly should be raised."""
    store_id = f"STORE_STALE_{uuid.uuid4().hex[:4]}"
    old_entry = {
        "event_id": str(uuid.uuid4()),
        "store_id": store_id,
        "camera_id": "CAM_ENTRY_01",
        "visitor_id": "VIS_stale",
        "event_type": "ENTRY",
        "timestamp": (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat().replace("+00:00", "Z"),
        "zone_id": None,
        "dwell_ms": 0,
        "is_staff": False,
        "confidence": 0.85,
        "metadata": {"queue_depth": None, "sku_zone": None, "session_seq": 1},
    }
    await client.post("/events/ingest", json={"events": [old_entry]})

    resp = await client.get(f"/stores/{store_id}/anomalies")
    body = resp.json()
    stale = [a for a in body["anomalies"] if a["anomaly_type"] == "STALE_FEED"]
    assert len(stale) == 1
    assert stale[0]["severity"] == "CRITICAL"


# ── Empty store — no false positives ─────────────────────────────────────

@pytest.mark.asyncio
async def test_new_store_no_false_anomalies(client):
    """
    A brand-new store with zero events should not generate anomalies
    (except potentially STALE_FEED if we consider no feed = stale).
    Importantly: must NOT crash or return 5xx.
    """
    store_id = f"STORE_NEW_{uuid.uuid4().hex[:4]}"
    resp = await client.get(f"/stores/{store_id}/anomalies")
    assert resp.status_code == 200
    body = resp.json()
    # Should return valid structure even for empty store
    assert "anomalies" in body
    # No queue spikes or dead zones for zero-data store
    spurious = [
        a for a in body["anomalies"]
        if a["anomaly_type"] in ("BILLING_QUEUE_SPIKE", "DEAD_ZONE")
    ]
    assert len(spurious) == 0, f"New store should not have spurious anomalies: {spurious}"
