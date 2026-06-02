"""
Anomaly detection — real-time operational alerts.
Types: BILLING_QUEUE_SPIKE, CONVERSION_DROP, DEAD_ZONE, STALE_FEED.
Severities: INFO / WARN / CRITICAL.
"""

from __future__ import annotations
from datetime import datetime, timedelta, date
from sqlalchemy import select, func, and_, distinct
from sqlalchemy.ext.asyncio import AsyncSession

from models import AnomalyList, Anomaly, AnomalySeverity
from database import EventRow, POSTransaction
from logging_config import get_logger

logger = get_logger(__name__)

QUEUE_SPIKE_THRESHOLD = 5          # >5 people in queue = WARN, >10 = CRITICAL
DEAD_ZONE_MINUTES = 30             # No zone visits in 30 min
CONVERSION_DROP_THRESHOLD = 0.3    # 30% drop vs 7-day avg = WARN
STALE_FEED_MINUTES = 10


async def detect_anomalies(store_id: str, db: AsyncSession) -> AnomalyList:
    now = datetime.utcnow()
    today_start = datetime.combine(date.today(), datetime.min.time())
    anomalies: list[Anomaly] = []

    # ── 1. Billing queue spike ─────────────────────────────────────────────
    queue_q = await db.execute(
        select(func.max(EventRow.queue_depth))
        .where(
            and_(
                EventRow.store_id == store_id,
                EventRow.event_type == "BILLING_QUEUE_JOIN",
                EventRow.timestamp >= now - timedelta(minutes=15),
            )
        )
    )
    current_queue = queue_q.scalar() or 0

    if current_queue >= 10:
        anomalies.append(Anomaly(
            anomaly_type="BILLING_QUEUE_SPIKE",
            severity=AnomalySeverity.CRITICAL,
            description=f"Queue depth reached {current_queue} in last 15 minutes.",
            suggested_action="Open additional billing counter immediately. Consider calling floor staff to assist.",
            detected_at=now,
            store_id=store_id,
        ))
    elif current_queue >= QUEUE_SPIKE_THRESHOLD:
        anomalies.append(Anomaly(
            anomaly_type="BILLING_QUEUE_SPIKE",
            severity=AnomalySeverity.WARN,
            description=f"Queue depth at {current_queue}. Approaching threshold.",
            suggested_action="Monitor billing counter. Prepare to open second counter if depth reaches 10.",
            detected_at=now,
            store_id=store_id,
        ))

    # ── 2. Conversion drop vs 7-day avg ───────────────────────────────────
    # Today's conversion rate
    unique_today_q = await db.execute(
        select(func.count(distinct(EventRow.visitor_id)))
        .where(and_(
            EventRow.store_id == store_id,
            EventRow.event_type == "ENTRY",
            EventRow.is_staff == False,
            EventRow.timestamp >= today_start,
        ))
    )
    visitors_today = unique_today_q.scalar() or 0

    pos_today_q = await db.execute(
        select(func.count())
        .where(and_(
            POSTransaction.store_id == store_id,
            POSTransaction.timestamp >= today_start,
        ))
    )
    txns_today = pos_today_q.scalar() or 0
    conversion_today = txns_today / visitors_today if visitors_today > 0 else None

    # 7-day historical avg (approximate: use all data before today)
    week_ago = today_start - timedelta(days=7)
    unique_week_q = await db.execute(
        select(func.count(distinct(EventRow.visitor_id)))
        .where(and_(
            EventRow.store_id == store_id,
            EventRow.event_type == "ENTRY",
            EventRow.is_staff == False,
            EventRow.timestamp >= week_ago,
            EventRow.timestamp < today_start,
        ))
    )
    visitors_week = unique_week_q.scalar() or 0
    pos_week_q = await db.execute(
        select(func.count())
        .where(and_(
            POSTransaction.store_id == store_id,
            POSTransaction.timestamp >= week_ago,
            POSTransaction.timestamp < today_start,
        ))
    )
    txns_week = pos_week_q.scalar() or 0
    conversion_week = txns_week / visitors_week if visitors_week > 0 else None

    if conversion_today is not None and conversion_week is not None and conversion_week > 0:
        drop = (conversion_week - conversion_today) / conversion_week
        if drop >= 0.5:
            anomalies.append(Anomaly(
                anomaly_type="CONVERSION_DROP",
                severity=AnomalySeverity.CRITICAL,
                description=f"Conversion rate {conversion_today:.1%} is {drop:.0%} below 7-day avg of {conversion_week:.1%}.",
                suggested_action="Review staffing levels, check for POS system issues, inspect billing zone for friction.",
                detected_at=now,
                store_id=store_id,
            ))
        elif drop >= CONVERSION_DROP_THRESHOLD:
            anomalies.append(Anomaly(
                anomaly_type="CONVERSION_DROP",
                severity=AnomalySeverity.WARN,
                description=f"Conversion rate {conversion_today:.1%} is {drop:.0%} below 7-day avg of {conversion_week:.1%}.",
                suggested_action="Check if any product zones are under-staffed or have empty shelves.",
                detected_at=now,
                store_id=store_id,
            ))

    # ── 3. Dead zone — no visits in last 30 min ────────────────────────────
    active_zones_q = await db.execute(
        select(distinct(EventRow.zone_id))
        .where(and_(
            EventRow.store_id == store_id,
            EventRow.event_type.in_(["ZONE_ENTER", "ZONE_DWELL"]),
            EventRow.is_staff == False,
            EventRow.timestamp >= now - timedelta(minutes=DEAD_ZONE_MINUTES),
            EventRow.zone_id.isnot(None),
        ))
    )
    recently_active = {row[0] for row in active_zones_q.fetchall()}

    all_zones_q = await db.execute(
        select(distinct(EventRow.zone_id))
        .where(and_(
            EventRow.store_id == store_id,
            EventRow.zone_id.isnot(None),
            EventRow.timestamp >= today_start,
        ))
    )
    all_zones = {row[0] for row in all_zones_q.fetchall()}
    dead_zones = all_zones - recently_active

    for zone in dead_zones:
        anomalies.append(Anomaly(
            anomaly_type="DEAD_ZONE",
            severity=AnomalySeverity.INFO,
            description=f"Zone '{zone}' has had no customer visits in the last {DEAD_ZONE_MINUTES} minutes.",
            suggested_action=f"Consider relocating promotional display or sending staff to engage customers near {zone}.",
            detected_at=now,
            store_id=store_id,
        ))

    # ── 4. Stale feed check ────────────────────────────────────────────────
    last_event_q = await db.execute(
        select(func.max(EventRow.timestamp))
        .where(EventRow.store_id == store_id)
    )
    last_event_ts = last_event_q.scalar()
    if last_event_ts and (now - last_event_ts).total_seconds() > STALE_FEED_MINUTES * 60:
        lag_minutes = int((now - last_event_ts).total_seconds() / 60)
        anomalies.append(Anomaly(
            anomaly_type="STALE_FEED",
            severity=AnomalySeverity.CRITICAL,
            description=f"No events received in {lag_minutes} minutes. Last event at {last_event_ts.isoformat()}.",
            suggested_action="Check camera feeds and detection pipeline. Verify network connectivity.",
            detected_at=now,
            store_id=store_id,
        ))

    logger.info("anomalies_detected", store_id=store_id, count=len(anomalies))
    return AnomalyList(store_id=store_id, anomalies=anomalies, checked_at=now)
