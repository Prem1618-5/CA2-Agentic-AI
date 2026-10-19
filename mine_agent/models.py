"""Typed data contracts shared by the agents, tools, memory and API.

Every payload crossing a trust boundary (HTTP, event bus, LLM tool call) is a
pydantic model so malformed data is rejected at the edge instead of deep inside
an agent.
"""
from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class SensorType(str, Enum):
    SETTLEMENT = "settlement"      # cumulative vertical settlement, mm (downward +)
    TILT = "tilt"                  # tiltmeter, mrad
    PIEZOMETER = "piezometer"      # pore-water pressure, kPa
    CRACK = "crack"                # crack-meter opening, mm
    MICROSEISMIC = "microseismic"  # micro-seismic event rate, events / hour


class RiskLevel(str, Enum):
    GREEN = "GREEN"
    YELLOW = "YELLOW"
    ORANGE = "ORANGE"
    RED = "RED"

    @property
    def rank(self) -> int:
        return _LEVEL_RANK[self]

    @classmethod
    def from_rank(cls, rank: int) -> "RiskLevel":
        return _RANK_LEVEL[max(0, min(3, rank))]


_LEVEL_RANK = {RiskLevel.GREEN: 0, RiskLevel.YELLOW: 1, RiskLevel.ORANGE: 2, RiskLevel.RED: 3}
_RANK_LEVEL = {v: k for k, v in _LEVEL_RANK.items()}


class SensorHealth(str, Enum):
    OK = "OK"
    SUSPECT = "SUSPECT"                  # outliers / spikes -> possible instrument fault
    STALE = "STALE"                      # stopped reporting
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


# --------------------------------------------------------------------------
# Ingestion
# --------------------------------------------------------------------------
class SensorReading(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sensor_id: str = Field(pattern=r"^[A-Z0-9][A-Z0-9\-]{2,31}$")
    ts: datetime
    value: float

    @field_validator("ts")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("timestamp must include a timezone (ISO-8601 with offset)")
        return v.astimezone(timezone.utc)

    @field_validator("value")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("value must be a finite number")
        return v


class ReadingBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gateway_id: str = Field(pattern=r"^[A-Z0-9][A-Z0-9\-]{1,31}$")
    readings: list[SensorReading] = Field(min_length=1, max_length=5000)


class RejectedReading(BaseModel):
    index: int
    sensor_id: str
    reason: str


class IngestResult(BaseModel):
    batch_id: str
    accepted: int
    duplicates: int
    rejected: list[RejectedReading]


# --------------------------------------------------------------------------
# Site description
# --------------------------------------------------------------------------
class Zone(BaseModel):
    zone_id: str
    name: str
    polygon: list[tuple[float, float]]  # (lat, lon)


class SensorMeta(BaseModel):
    sensor_id: str
    type: SensorType
    zone_id: str
    lat: float
    lon: float


class Asset(BaseModel):
    asset_id: str
    name: str
    kind: str
    lat: float
    lon: float
    population: int = 0


class TypeThresholds(BaseModel):
    """Per-sensor-type validation range and severity thresholds."""

    valid_min: float
    valid_max: float
    metric: Literal["rate", "level"]  # rate = units/day, level = mean of recent values
    yellow: float
    orange: float
    red: float
    noise_floor: float  # minimum robust scale for spike detection
    absolute: bool = False  # tilt: either direction is dangerous


class SiteConfig(BaseModel):
    site_name: str
    zones: list[Zone]
    sensors: list[SensorMeta]
    assets: list[Asset]
    thresholds: dict[SensorType, TypeThresholds]
    _idx: dict[str, SensorMeta] | None = PrivateAttr(default=None)

    def sensor(self, sensor_id: str) -> SensorMeta | None:
        return self._sensor_index().get(sensor_id)

    def zone(self, zone_id: str) -> Zone | None:
        return next((z for z in self.zones if z.zone_id == zone_id), None)

    def _sensor_index(self) -> dict[str, SensorMeta]:
        if self._idx is None:
            self._idx = {s.sensor_id: s for s in self.sensors}
        return self._idx


# --------------------------------------------------------------------------
# Agent outputs
# --------------------------------------------------------------------------
class SensorAnalysis(BaseModel):
    sensor_id: str
    type: SensorType
    zone_id: str
    lat: float
    lon: float
    health: SensorHealth
    n_points: int = 0
    outliers_removed: int = 0
    latest_value: float | None = None
    metric_value: float | None = None   # velocity (units/day) or level
    acceleration: float | None = None   # units/day^2
    severity: int = 0                   # 0..3 (GREEN..RED)
    forecast_hours: float | None = None  # inverse-velocity time-to-failure
    change_point: bool = False
    notes: list[str] = Field(default_factory=list)


class Cluster(BaseModel):
    cluster_id: int
    sensor_ids: list[str]
    centroid_lat: float
    centroid_lon: float


class RiskAssessment(BaseModel):
    assessment_id: str = Field(default_factory=lambda: new_id("RA"))
    zone_id: str
    as_of: datetime
    score: float
    raw_level: RiskLevel
    level: RiskLevel
    confidence: float
    reasons: list[str]
    flags: list[str]
    indicators: dict
    exposed_assets: list[dict] = Field(default_factory=list)
    hotspot: tuple[float, float] | None = None


class AlertStatus(str, Enum):
    DISPATCHED = "DISPATCHED"
    PENDING_ACK = "PENDING_ACK"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    ESCALATED = "ESCALATED"
    RESOLVED = "RESOLVED"
    SUPERSEDED = "SUPERSEDED"  # replaced by a newer alert for the same zone


class Delivery(BaseModel):
    channel: str
    recipient: str
    ok: bool
    attempts: int
    via: str  # channel that finally delivered (after fail-over)
    error: str | None = None


class Alert(BaseModel):
    alert_id: str = Field(default_factory=lambda: new_id("AL"))
    kind: Literal["RISK", "MAINTENANCE", "ALL_CLEAR"] = "RISK"
    zone_id: str
    level: RiskLevel
    created_at: datetime
    updated_at: datetime
    status: AlertStatus
    message: str
    message_source: Literal["llm", "template"] = "template"
    actions: list[str] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    recipients: list[str] = Field(default_factory=list)
    deliveries: list[Delivery] = Field(default_factory=list)
    assessment_id: str | None = None
    ack_deadline: datetime | None = None
    ack_by: str | None = None
    ack_at: datetime | None = None
    escalation_tier: int = 0
    sensor_id: str | None = None
