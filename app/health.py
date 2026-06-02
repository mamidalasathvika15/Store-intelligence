"""
/health endpoint — last event timestamp per store, STALE_FEED warning.
This is what an on-call engineer checks first.
"""

from __future__ import annotations
import time
from datetime import datetime, timedelta
from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from models import StoreHealth
from database import EventRow
from logging_config import get_logger

logger = get_logger(__name__)

START_TIME = time.time()
STALE_THRESHOLD_MINUTES = 10


async def get_health(db: AsyncSession) -> StoreHealth:
    now = datetime.utcnow()

    try:
        q = await db.execute(
            select(EventRow.store_id, func.max(EventRow.timestamp))
            .group_by(EventRow.store_id)
        )
        rows = q.fetchall()
    except Exception:
        # Tables may not exist yet on fresh startup
        rows = []

    last_event_per_store: dict[str, datetime | None] = {}
    stale_feeds: list[str] = []

    for store_id, last_ts in rows:
        last_event_per_store[store_id] = last_ts
        if last_ts is None:
            stale_feeds.append(store_id)
        elif (now - last_ts).total_seconds() > STALE_THRESHOLD_MINUTES * 60:
            stale_feeds.append(store_id)

    status = "OK" if not stale_feeds else "DEGRADED"

    return StoreHealth(
        status=status,
        last_event_per_store={k: v for k, v in last_event_per_store.items()},
        stale_feeds=stale_feeds,
        uptime_seconds=round(time.time() - START_TIME, 1),
        checked_at=now,
    )
