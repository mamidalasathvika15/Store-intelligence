"""
Conversion funnel: Entry → Zone Visit → Billing Queue → Purchase.
Unit is session (visitor_id), not raw events.
Re-entries do NOT double-count — we use first ENTRY per visitor_id.
"""

from __future__ import annotations
from datetime import datetime, timedelta, date
from sqlalchemy import select, func, and_, distinct, or_
from sqlalchemy.ext.asyncio import AsyncSession

from models import StoreFunnel, FunnelStage
from database import EventRow, POSTransaction
from logging_config import get_logger

logger = get_logger(__name__)

BILLING_ZONES = {"BILLING", "BILLING_COUNTER", "CHECKOUT", "CASHIER", "CASH_COUNTER"}
CONVERSION_WINDOW_MINUTES = 5


async def compute_funnel(store_id: str, db: AsyncSession) -> StoreFunnel:
    today_start = datetime.combine(date.today(), datetime.min.time())
    now = datetime.utcnow()

    # Stage 1: Unique visitors who ENTERed (customer only, not re-entry duplicates)
    # Use ENTRY events — REENTRY events don't create new sessions
    entry_q = await db.execute(
        select(distinct(EventRow.visitor_id))
        .where(
            and_(
                EventRow.store_id == store_id,
                EventRow.event_type == "ENTRY",
                EventRow.is_staff == False,
                EventRow.timestamp >= today_start,
            )
        )
    )
    entered_visitors = {row[0] for row in entry_q.fetchall()}
    stage_entry = len(entered_visitors)

    if stage_entry == 0:
        return StoreFunnel(
            store_id=store_id,
            stages=[
                FunnelStage(stage="Entry", count=0, drop_off_pct=0.0),
                FunnelStage(stage="Zone Visit", count=0, drop_off_pct=0.0),
                FunnelStage(stage="Billing Queue", count=0, drop_off_pct=0.0),
                FunnelStage(stage="Purchase", count=0, drop_off_pct=0.0),
            ],
            window_start=today_start,
            window_end=now,
        )

    # Stage 2: Visitors who visited at least one named zone
    zone_q = await db.execute(
        select(distinct(EventRow.visitor_id))
        .where(
            and_(
                EventRow.store_id == store_id,
                EventRow.event_type.in_(["ZONE_ENTER", "ZONE_DWELL"]),
                EventRow.is_staff == False,
                EventRow.visitor_id.in_(list(entered_visitors)),
                EventRow.timestamp >= today_start,
            )
        )
    )
    zone_visitors = {row[0] for row in zone_q.fetchall()}
    stage_zone = len(zone_visitors)

    # Stage 3: Visitors who joined billing queue or entered billing zone
    billing_q = await db.execute(
        select(distinct(EventRow.visitor_id))
        .where(
            and_(
                EventRow.store_id == store_id,
                or_(
                    EventRow.event_type == "BILLING_QUEUE_JOIN",
                    and_(
                        EventRow.event_type.in_(["ZONE_ENTER", "ZONE_DWELL"]),
                        EventRow.zone_id.in_(list(BILLING_ZONES)),
                    ),
                ),
                EventRow.is_staff == False,
                EventRow.visitor_id.in_(list(entered_visitors)),
                EventRow.timestamp >= today_start,
            )
        )
    )
    billing_visitors = {row[0] for row in billing_q.fetchall()}
    stage_billing = len(billing_visitors)

    # Stage 4: Converted visitors — in billing zone within 5 min before a POS txn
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

    purchased_visitors: set[str] = set()
    for txn_ts in txn_timestamps:
        window_start = txn_ts - timedelta(minutes=CONVERSION_WINDOW_MINUTES)
        conv_q = await db.execute(
            select(distinct(EventRow.visitor_id))
            .where(
                and_(
                    EventRow.store_id == store_id,
                    EventRow.zone_id.in_(list(BILLING_ZONES)),
                    EventRow.is_staff == False,
                    EventRow.visitor_id.in_(list(entered_visitors)),
                    EventRow.timestamp >= window_start,
                    EventRow.timestamp <= txn_ts,
                )
            )
        )
        for row in conv_q.fetchall():
            purchased_visitors.add(row[0])
    stage_purchase = len(purchased_visitors)

    def drop_off(current: int, previous: int) -> float:
        if previous == 0:
            return 0.0
        return round((1 - current / previous) * 100, 1)

    stages = [
        FunnelStage(stage="Entry",         count=stage_entry,   drop_off_pct=0.0),
        FunnelStage(stage="Zone Visit",    count=stage_zone,    drop_off_pct=drop_off(stage_zone, stage_entry)),
        FunnelStage(stage="Billing Queue", count=stage_billing, drop_off_pct=drop_off(stage_billing, stage_zone)),
        FunnelStage(stage="Purchase",      count=stage_purchase,drop_off_pct=drop_off(stage_purchase, stage_billing)),
    ]

    logger.info("funnel_computed", store_id=store_id, stages={s.stage: s.count for s in stages})

    return StoreFunnel(
        store_id=store_id,
        stages=stages,
        window_start=today_start,
        window_end=now,
    )
