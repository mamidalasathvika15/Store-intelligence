"""
Event schema and API models.
Mirrors the required output schema from the challenge spec exactly.
"""

from __future__ import annotations
from enum import Enum
from typing import Optional
from datetime import datetime
from pydantic import BaseModel, Field, field_validator
import uuid


class EventType(str, Enum):
    ENTRY = "ENTRY"
    EXIT = "EXIT"
    ZONE_ENTER = "ZONE_ENTER"
    ZONE_EXIT = "ZONE_EXIT"
    ZONE_DWELL = "ZONE_DWELL"
    BILLING_QUEUE_JOIN = "BILLING_QUEUE_JOIN"
    BILLING_QUEUE_ABANDON = "BILLING_QUEUE_ABANDON"
    REENTRY = "REENTRY"


class EventMetadata(BaseModel):
    queue_depth: Optional[int] = None
    sku_zone: Optional[str] = None
    session_seq: int = 0


class StoreEvent(BaseModel):
    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    store_id: str
    camera_id: str
    visitor_id: str
    event_type: EventType
    timestamp: datetime
    zone_id: Optional[str] = None
    dwell_ms: int = 0
    is_staff: bool = False
    confidence: float = Field(ge=0.0, le=1.0)
    metadata: EventMetadata = Field(default_factory=EventMetadata)

    @field_validator("confidence")
    @classmethod
    def confidence_not_suppressed(cls, v: float) -> float:
        # Per spec: do NOT suppress low-confidence events
        return round(v, 4)

    @field_validator("event_id")
    @classmethod
    def validate_uuid(cls, v: str) -> str:
        try:
            uuid.UUID(v)
        except ValueError:
            raise ValueError(f"event_id must be a valid UUID v4, got: {v}")
        return v


class IngestRequest(BaseModel):
    events: list[StoreEvent] = Field(max_length=500)


class IngestResponse(BaseModel):
    accepted: int
    rejected: int
    duplicate: int
    errors: list[dict] = []


class ZoneMetric(BaseModel):
    zone_id: str
    avg_dwell_ms: float
    visitor_count: int


class StoreMetrics(BaseModel):
    store_id: str
    unique_visitors: int
    conversion_rate: float          # 0.0–1.0
    avg_dwell_per_zone: list[ZoneMetric]
    queue_depth: int
    abandonment_rate: float
    computed_at: datetime


class FunnelStage(BaseModel):
    stage: str
    count: int
    drop_off_pct: float


class StoreFunnel(BaseModel):
    store_id: str
    stages: list[FunnelStage]
    window_start: Optional[datetime]
    window_end: Optional[datetime]


class ZoneHeatCell(BaseModel):
    zone_id: str
    visit_frequency: int
    avg_dwell_ms: float
    normalised_score: float         # 0–100
    data_confidence: bool           # False if <20 sessions


class StoreHeatmap(BaseModel):
    store_id: str
    zones: list[ZoneHeatCell]
    computed_at: datetime


class AnomalySeverity(str, Enum):
    INFO = "INFO"
    WARN = "WARN"
    CRITICAL = "CRITICAL"


class Anomaly(BaseModel):
    anomaly_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    anomaly_type: str
    severity: AnomalySeverity
    description: str
    suggested_action: str
    detected_at: datetime
    store_id: str


class AnomalyList(BaseModel):
    store_id: str
    anomalies: list[Anomaly]
    checked_at: datetime


class StoreHealth(BaseModel):
    status: str                     # "OK" | "DEGRADED" | "DOWN"
    last_event_per_store: dict[str, Optional[datetime]]
    stale_feeds: list[str]          # store_ids with >10 min lag
    uptime_seconds: float
    checked_at: datetime
