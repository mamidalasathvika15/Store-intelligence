"""
Zone heatmap — visit frequency + avg dwell, normalised 0–100.
Sets data_confidence=False if fewer than 20 sessions in window.
"""

from __future__ import annotations
from datetime import datetime, date
from sqlalchemy import select, func, and_, distinct
from sqlalchemy.ext.asyncio import AsyncSession

from models import StoreHeatmap, ZoneHeatCell
from database import EventRow
from logging_config import get_logger

logger = get_logger(__name__)

MIN_SESSIONS_FOR_CONFIDENCE = 20


async def compute_heatmap(store_id: str, db: AsyncSession) -> StoreHeatmap:
    now = datetime.utcnow()
    today_start = datetime.combine(date.today(), datetime.min.time())

    # Aggregate: per zone — visit count and avg dwell
    zone_q = await db.execute(
        select(
            EventRow.zone_id,
            func.count(EventRow.visitor_id).label("visit_count"),
            func.avg(EventRow.dwell_ms).label("avg_dwell"),
        )
        .where(
            and_(
                EventRow.store_id == store_id,
                EventRow.event_type.in_(["ZONE_DWELL", "ZONE_ENTER"]),
                EventRow.is_staff == False,
                EventRow.zone_id.isnot(None),
                EventRow.timestamp >= today_start,
            )
        )
        .group_by(EventRow.zone_id)
    )
    rows = zone_q.fetchall()

    if not rows:
        return StoreHeatmap(store_id=store_id, zones=[], computed_at=now)

    # Total unique sessions today
    session_q = await db.execute(
        select(func.count(distinct(EventRow.visitor_id)))
        .where(and_(
            EventRow.store_id == store_id,
            EventRow.event_type == "ENTRY",
            EventRow.is_staff == False,
            EventRow.timestamp >= today_start,
        ))
    )
    total_sessions = session_q.scalar() or 0
    high_confidence = total_sessions >= MIN_SESSIONS_FOR_CONFIDENCE

    # Normalise visit_count to 0–100
    max_visits = max(r[1] for r in rows) or 1

    zones = []
    for zone_id, visit_count, avg_dwell in rows:
        normalised = round((visit_count / max_visits) * 100, 1)
        zones.append(ZoneHeatCell(
            zone_id=zone_id,
            visit_frequency=visit_count,
            avg_dwell_ms=round(avg_dwell or 0, 1),
            normalised_score=normalised,
            data_confidence=high_confidence,
        ))

    # Sort descending by score for easy rendering
    zones.sort(key=lambda z: z.normalised_score, reverse=True)

    logger.info("heatmap_computed", store_id=store_id, zones=len(zones))
    return StoreHeatmap(store_id=store_id, zones=zones, computed_at=now)
