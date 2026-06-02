"""
Event ingestion — idempotent by event_id, partial success on bad events.
Accepts batches up to 500 events per POST /events/ingest.
"""

from __future__ import annotations
from datetime import datetime
from typing import Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from models import StoreEvent, IngestResponse
from database import EventRow
from logging_config import get_logger

logger = get_logger(__name__)


async def ingest_events(
    events: list[StoreEvent],
    db: AsyncSession,
    trace_id: str = "",
) -> IngestResponse:
    accepted = 0
    rejected = 0
    duplicate = 0
    errors: list[dict] = []

    for evt in events:
        try:
            # Idempotent upsert — if event_id already exists, skip silently
            stmt = (
                sqlite_insert(EventRow)
                .values(
                    event_id=evt.event_id,
                    store_id=evt.store_id,
                    camera_id=evt.camera_id,
                    visitor_id=evt.visitor_id,
                    event_type=evt.event_type.value,
                    timestamp=evt.timestamp.replace(tzinfo=None),
                    zone_id=evt.zone_id,
                    dwell_ms=evt.dwell_ms,
                    is_staff=evt.is_staff,
                    confidence=evt.confidence,
                    queue_depth=evt.metadata.queue_depth,
                    sku_zone=evt.metadata.sku_zone,
                    session_seq=evt.metadata.session_seq,
                )
                .on_conflict_do_nothing(index_elements=["event_id"])
            )
            result = await db.execute(stmt)
            if result.rowcount == 0:
                duplicate += 1
                logger.debug(
                    "duplicate_event",
                    trace_id=trace_id,
                    event_id=evt.event_id,
                )
            else:
                accepted += 1

        except Exception as exc:
            rejected += 1
            errors.append({"event_id": evt.event_id, "error": str(exc)})
            logger.warning(
                "event_rejected",
                trace_id=trace_id,
                event_id=evt.event_id,
                error=str(exc),
            )

    await db.commit()

    logger.info(
        "ingest_complete",
        trace_id=trace_id,
        accepted=accepted,
        rejected=rejected,
        duplicate=duplicate,
    )

    return IngestResponse(
        accepted=accepted,
        rejected=rejected,
        duplicate=duplicate,
        errors=errors,
    )
