"""
Database layer — SQLite via SQLAlchemy async.
Single-file DB at /app/data/store_intelligence.db inside container.
"""

from __future__ import annotations
import os
from datetime import datetime
from sqlalchemy import (
    Column, String, Integer, Float, Boolean, DateTime,
    Text, Index, UniqueConstraint, create_engine
)
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./data/store_intelligence.db")
# Sync URL for migrations/init
SYNC_DATABASE_URL = DATABASE_URL.replace("sqlite+aiosqlite", "sqlite")

engine = create_async_engine(DATABASE_URL, echo=False, future=True)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


class Base(DeclarativeBase):
    pass


class EventRow(Base):
    __tablename__ = "events"

    event_id      = Column(String, primary_key=True)
    store_id      = Column(String, nullable=False, index=True)
    camera_id     = Column(String, nullable=False)
    visitor_id    = Column(String, nullable=False, index=True)
    event_type    = Column(String, nullable=False)
    timestamp     = Column(DateTime, nullable=False, index=True)
    zone_id       = Column(String, nullable=True)
    dwell_ms      = Column(Integer, default=0)
    is_staff      = Column(Boolean, default=False)
    confidence    = Column(Float, default=1.0)
    queue_depth   = Column(Integer, nullable=True)
    sku_zone      = Column(String, nullable=True)
    session_seq   = Column(Integer, default=0)

    __table_args__ = (
        Index("ix_events_store_ts", "store_id", "timestamp"),
        Index("ix_events_visitor", "visitor_id", "store_id"),
    )


class POSTransaction(Base):
    __tablename__ = "pos_transactions"

    transaction_id = Column(String, primary_key=True)
    store_id       = Column(String, nullable=False, index=True)
    timestamp      = Column(DateTime, nullable=False, index=True)
    basket_value   = Column(Float, nullable=False)
    order_id       = Column(String, nullable=True)

    __table_args__ = (
        Index("ix_pos_store_ts", "store_id", "timestamp"),
    )


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


async def init_db():
    """Create all tables on startup."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def load_pos_from_csv(csv_path: str, store_id: str = "ST1008"):
    """
    Seed POS transactions from the Brigade Bangalore CSV.
    Called once on startup if pos_transactions table is empty.
    """
    import pandas as pd
    from sqlalchemy.orm import Session
    from sqlalchemy import create_engine as sync_engine

    eng = sync_engine(SYNC_DATABASE_URL)
    df = pd.read_csv(csv_path)

    # Parse timestamp from order_date + order_time
    df["timestamp"] = pd.to_datetime(
        df["order_date"].astype(str) + " " + df["order_time"].astype(str),
        format="%d-%m-%Y %H:%M:%S",
        errors="coerce",
    )
    df = df.dropna(subset=["timestamp"])

    with Session(eng) as session:
        existing = session.query(POSTransaction).count()
        if existing > 0:
            return  # Already seeded

        for _, row in df.iterrows():
            txn = POSTransaction(
                transaction_id=str(row["order_id"]) + "_" + str(row.get("sku", "")),
                store_id=store_id,
                timestamp=row["timestamp"],
                basket_value=float(row.get("total_amount", 0)),
                order_id=str(row["order_id"]),
            )
            session.merge(txn)
        session.commit()
