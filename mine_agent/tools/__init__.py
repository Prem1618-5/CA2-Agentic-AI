"""Tool catalogue. `build_registry` registers the analytical tools used by the
agents and the read-only query tools exposed to the operator assistant."""
from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field

from ..memory import TemporalMemory
from ..models import AlertStatus, SiteConfig
from ..monitoring import Metrics
from ..rag import ProcedureRetriever
from . import geospatial as geo
from . import timeseries as ts
from .registry import Tool, ToolError, ToolRegistry, ToolValidationError

__all__ = ["build_registry", "ToolRegistry", "ToolError", "ToolValidationError"]


class ZoneStatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zone_id: str | None = Field(None, description="Zone id such as PANEL-B; omit for all zones")


class SearchProceduresInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=3, max_length=300, description="What the operator needs to do or know")
    level: str | None = Field(None, pattern=r"^(GREEN|YELLOW|ORANGE|RED|MAINT)$")
    top_k: int = Field(3, ge=1, le=6)


class SensorHealthInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zone_id: str | None = None


class RecentAlertsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: AlertStatus | None = None
    limit: int = Field(10, ge=1, le=50)


def build_registry(metrics: Metrics, memory: TemporalMemory | None = None, rag: ProcedureRetriever | None = None,
                   site: SiteConfig | None = None) -> ToolRegistry:
    r = ToolRegistry(metrics)
    analytic = {"analysis"}
    r.register(Tool("ts_clean", "Sort, de-duplicate and Hampel-filter a sensor series; reports spikes and gaps.",
                    ts.CleanInput, ts.clean_series, tags=analytic))
    r.register(Tool("ts_kinematics", "Velocity (units/day) and acceleration (units/day^2) over a trailing window.",
                    ts.KinematicsInput, ts.kinematics, tags=analytic))
    r.register(Tool("ts_inverse_velocity", "Fukuzono inverse-velocity time-to-failure forecast for accelerating creep.",
                    ts.InverseVelocityInput, ts.inverse_velocity, tags=analytic))
    r.register(Tool("ts_cusum", "CUSUM change-point detection relative to the baseline part of a series.",
                    ts.CusumInput, ts.cusum, tags=analytic))
    r.register(Tool("geo_cluster", "DBSCAN clustering of points by great-circle distance (metres).",
                    geo.ClusterInput, geo.cluster_points, tags=analytic))
    r.register(Tool("geo_idw_surface", "Inverse-distance-weighted risk surface over a bounding box with hotspot.",
                    geo.IdwInput, geo.idw_surface, tags=analytic))
    r.register(Tool("geo_assets_within", "Surface assets (villages, rail, schools) within a radius of a point.",
                    geo.AssetsWithinInput, geo.assets_within, tags=analytic))

    if memory is not None and site is not None:
        def zone_status(p: ZoneStatusInput) -> dict:
            latest = memory.latest_assessments()
            zones = [z for z in site.zones if p.zone_id in (None, z.zone_id)]
            if p.zone_id and not zones:
                raise ToolError(f"unknown zone {p.zone_id}")
            out = []
            for z in zones:
                a = latest.get(z.zone_id)
                out.append({"zone_id": z.zone_id, "name": z.name,
                            **({"level": a.level.value, "score": a.score, "confidence": a.confidence,
                                "as_of": a.as_of.isoformat(), "reasons": a.reasons[:5], "flags": a.flags[:5],
                                "exposed_assets": [x["name"] for x in a.exposed_assets]} if a else
                               {"level": "UNKNOWN"})})
            return {"zones": out}

        def sensor_health(p: SensorHealthInput) -> dict:
            seen = memory.last_seen()
            now = datetime.now(timezone.utc)
            return {"sensors": [{"sensor_id": s.sensor_id, "type": s.type.value, "zone_id": s.zone_id,
                                 "last_seen": seen[s.sensor_id].isoformat() if s.sensor_id in seen else None,
                                 "minutes_since": round((now - seen[s.sensor_id]).total_seconds() / 60, 1)
                                 if s.sensor_id in seen else None}
                                for s in site.sensors if p.zone_id in (None, s.zone_id)]}

        def recent_alerts(p: RecentAlertsInput) -> dict:
            return {"alerts": [{"alert_id": a.alert_id, "kind": a.kind, "zone_id": a.zone_id, "level": a.level.value,
                                "status": a.status.value, "created_at": a.created_at.isoformat(),
                                "message": a.message[:400]} for a in memory.list_alerts(p.status, p.limit)]}

        query = {"query"}
        r.register(Tool("zone_status", "Current risk level, score, reasons and exposed assets per mine zone.",
                        ZoneStatusInput, zone_status, tags=query))
        r.register(Tool("sensor_health", "Last-seen time of each instrument (detects silent sensors).",
                        SensorHealthInput, sensor_health, tags=query))
        r.register(Tool("recent_alerts", "Most recent alerts, optionally filtered by status.",
                        RecentAlertsInput, recent_alerts, tags=query))
    if rag is not None:
        def search_procedures(p: SearchProceduresInput) -> dict:
            hits = rag.search(p.query, level=p.level, top_k=p.top_k)
            return {"results": [{k: h[k] for k in ("citation", "score", "text")} for h in hits]}

        r.register(Tool("search_procedures", "Search the approved emergency procedures (RAG); returns cited sections.",
                        SearchProceduresInput, search_procedures, tags={"query"}))
    return r
