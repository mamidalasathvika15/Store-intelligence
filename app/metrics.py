"""
Real-time store metrics computation.
Conversion rate uses POS correlation: visitor in billing zone
within 5 min before a transaction = converted.
"""

from __future__ import annotations
from datetime import datetime, timedelta, date
from typing import Optional
from sqlalchemy import select, func, and_, distinct
from sqlalchemy.ext.asyncio import AsyncSession

from models import StoreMetrics, ZoneMetric
from database import EventRow, POSTransaction
from logging_config import get_logger

logger = get_logger(__name__)

BILLING_ZONES = {"BILLING", "BILLING_COUNTER", "CHECKOUT", "CASHIER", "CASH_COUNTER"}
CONVERSION_WINDOW_MINUTES = 5


async def compute_metrics(store_id: str, db: AsyncSession) -> StoreMetrics:
    now = datetime.utcnow()
    today_start = datetime.combine(date.today(), datetime.min.time())

    # ── 1. Unique customer visitors today ──────────────────────────────────
    unique_visitors_q = await db.execute(
        select(func.count(distinct(EventRow.visitor_id)))
        .where(
            and_(
                EventRow.store_id == store_id,
                EventRow.event_type == "ENTRY",
                EventRow.is_staff == False,
                EventRow.timestamp >= today_start,
            )
        )
    )
    unique_visitors = unique_visitors_q.scalar() or 0

    # ── 2. Zone dwell averages ─────────────────────────────────────────────
    zone_dwell_q = await db.execute(
        select(EventRow.zone_id, func.avg(EventRow.dwell_ms), func.count(EventRow.visitor_id))
        .where(
            and_(
                EventRow.store_id == store_id,
                EventRow.event_type.in_(["ZONE_DWELL", "ZONE_EXIT"]),
                EventRow.is_staff == False,
                EventRow.zone_id.isnot(None),
                EventRow.timestamp >= today_start,
            )
        )
        .group_by(EventRow.zone_id)
    )
    zone_rows = zone_dwell_q.fetchall()
    avg_dwell_per_zone = [
        ZoneMetric(
            zone_id=row[0],
            avg_dwell_ms=round(row[1] or 0, 1),
            visitor_count=row[2],
        )
        for row in zone_rows if row[0]
    ]

    # ── 3. Current queue depth ─────────────────────────────────────────────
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
    queue_depth = queue_q.scalar() or 0

    # ── 4. Abandonment rate ────────────────────────────────────────────────
    join_q = await db.execute(
        select(func.count())
        .where(
            and_(
                EventRow.store_id == store_id,
                EventRow.event_type == "BILLING_QUEUE_JOIN",
                EventRow.is_staff == False,
                EventRow.timestamp >= today_start,
            )
        )
    )
    abandon_q = await db.execute(
        select(func.count())
        .where(
            and_(
                EventRow.store_id == store_id,
                EventRow.event_type == "BILLING_QUEUE_ABANDON",
                EventRow.is_staff == False,
                EventRow.timestamp >= today_start,
            )
        )
    )
    joins = join_q.scalar() or 0
    abandons = abandon_q.scalar() or 0
    abandonment_rate = round(abandons / joins, 4) if joins > 0 else 0.0

    # ── 5. Conversion rate via POS correlation ─────────────────────────────
    # Get all POS transactions for this store today
    pos_q = await db.execute(
        select(POSTransaction.timestamp)
        .where(
            and_(
                POSTransaction.store_id == store_id,
                POSTransaction.timestamp >= today_start,
            )
        )
    )
    txn_timestamps = [row[0] for row in pos_q.fetchall()]

    converted_visitors: set[str] = set()
    for txn_ts in txn_timestamps:
        window_start = txn_ts - timedelta(minutes=CONVERSION_WINDOW_MINUTES)
        billing_q = await db.execute(
            select(distinct(EventRow.visitor_id))
            .where(
                and_(
                    EventRow.store_id == store_id,
                    EventRow.zone_id.in_(list(BILLING_ZONES)),
                    EventRow.is_staff == False,
                    EventRow.timestamp >= window_start,
                    EventRow.timestamp <= txn_ts,
                )
            )
        )
        for row in billing_q.fetchall():
            converted_visitors.add(row[0])

    conversion_rate = (
        round(len(converted_visitors) / unique_visitors, 4)
        if unique_visitors > 0
        else 0.0
    )
    # Cap at 1.0 — edge case: multiple txns in window can inflate
    conversion_rate = min(conversion_rate, 1.0)

    logger.info(
        "metrics_computed",
        store_id=store_id,
        unique_visitors=unique_visitors,
        conversion_rate=conversion_rate,
        queue_depth=queue_depth,
    )

    return StoreMetrics(
        store_id=store_id,
        unique_visitors=unique_visitors,
        conversion_rate=conversion_rate,
        avg_dwell_per_zone=avg_dwell_per_zone,
        queue_depth=queue_depth,
        abandonment_rate=abandonment_rate,
        computed_at=now,
    )
