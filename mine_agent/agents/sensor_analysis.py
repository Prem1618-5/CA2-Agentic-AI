"""Sensor Analysis Agent.

Trigger: `sensor.batch.ingested` (new data) and `system.tick` (watchdog).
For every instrument it pulls a sliding window from temporal memory and calls
time-series tools to clean the data, estimate velocity / acceleration, detect
regime changes and forecast time-to-failure. Elevated instruments are then
clustered spatially with the geospatial tool. Emits `analysis.completed` and
`sensor.fault`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from ..config import Settings
from ..events import Event
from ..models import (Cluster, SensorAnalysis, SensorHealth, SensorMeta, SensorType, TypeThresholds)
from ..monitoring import log
from ..tools.registry import ToolError
from .base import BaseAgent

KINEMATIC_TYPES = {SensorType.SETTLEMENT, SensorType.CRACK, SensorType.TILT}
MIN_POINTS = 8


def severity_for(value: float | None, thr: TypeThresholds) -> int:
    if value is None:
        return 0
    v = abs(value) if thr.absolute else value
    if v >= thr.red:
        return 3
    if v >= thr.orange:
        return 2
    if v >= thr.yellow:
        return 1
    return 0


class SensorAnalysisAgent(BaseAgent):
    name = "sensor_analysis"

    def __init__(self, *, settings: Settings, **kw) -> None:
        super().__init__(**kw)
        self.settings = settings
        self.bus.subscribe("sensor.batch.ingested", self.on_batch, self.name)
        self.bus.subscribe("system.tick", self.on_tick, f"{self.name}.watchdog")

    # ------------------------------------------------------------ handlers
    async def on_batch(self, event: Event) -> None:
        as_of = datetime.fromisoformat(event.payload["as_of"])
        analyses = [await self.analyse_sensor(meta, as_of) for meta in self.site.sensors]
        for a in analyses:
            if a.health in (SensorHealth.STALE, SensorHealth.SUSPECT):
                await self.emit(event, "sensor.fault", {"sensor_id": a.sensor_id, "zone_id": a.zone_id,
                                                        "health": a.health.value, "notes": a.notes,
                                                        "as_of": as_of.isoformat()})
        clusters = await self.cluster(analyses)
        await self.emit(event, "analysis.completed", {
            "batch_id": event.payload.get("batch_id"),
            "as_of": as_of.isoformat(),
            "sensors": [a.model_dump(mode="json") for a in analyses],
            "clusters": [c.model_dump() for c in clusters],
        })
        self.beat()

    async def on_tick(self, event: Event) -> None:
        """Watchdog: detect instruments that went silent even when no batch arrives."""
        now = datetime.fromisoformat(event.payload["now"])
        last_seen = self.memory.last_seen()
        limit = timedelta(hours=self.settings.stale_after_hours)
        for meta in self.site.sensors:
            seen = last_seen.get(meta.sensor_id)
            if seen is None or now - seen > limit:
                await self.emit(event, "sensor.fault", {
                    "sensor_id": meta.sensor_id, "zone_id": meta.zone_id, "health": SensorHealth.STALE.value,
                    "notes": [f"no data since {seen.isoformat() if seen else 'never'}"], "as_of": now.isoformat()})
        self.beat()

    # ------------------------------------------------------------ analysis
    async def analyse_sensor(self, meta: SensorMeta, as_of: datetime) -> SensorAnalysis:
        thr = self.site.thresholds[meta.type]
        base = dict(sensor_id=meta.sensor_id, type=meta.type, zone_id=meta.zone_id, lat=meta.lat, lon=meta.lon)
        since = as_of - timedelta(hours=self.settings.lookback_hours)
        series = self.memory.series(meta.sensor_id, since, as_of)
        if not series or as_of - series[-1][0] > timedelta(hours=self.settings.stale_after_hours):
            last = series[-1][0].isoformat() if series else "never (in lookback window)"
            return SensorAnalysis(**base, health=SensorHealth.STALE, n_points=len(series),
                                  notes=[f"last reading {last}"])
        if len(series) < MIN_POINTS:
            return SensorAnalysis(**base, health=SensorHealth.INSUFFICIENT_DATA, n_points=len(series),
                                  notes=[f"only {len(series)} points in window"])

        t_days = [(ts - as_of).total_seconds() / 86400 for ts, _ in series]
        values = [v for _, v in series]
        try:
            return await self._analyse_series(meta, thr, base, t_days, values)
        except ToolError as exc:  # graceful degradation: a failed tool never kills the pipeline
            self.metrics.inc("analysis_failures_total", sensor=meta.sensor_id)
            log(self.logger, logging.WARNING, "sensor analysis failed", sensor=meta.sensor_id, error=str(exc))
            return SensorAnalysis(**base, health=SensorHealth.INSUFFICIENT_DATA, n_points=len(series),
                                  notes=[f"analysis failed: {exc}"])

    async def _analyse_series(self, meta, thr, base, t_days, values) -> SensorAnalysis:
        notes: list[str] = []
        clean = await self.call_tool("ts_clean", t_days=t_days, values=values, noise_floor=thr.noise_floor)
        t, y = clean["t_days"], clean["values"]
        health = SensorHealth.OK
        recent_spikes = [x for x in clean["outlier_t_days"] if x >= -0.25]
        if clean["n_outliers"] >= 2 or recent_spikes:
            health = SensorHealth.SUSPECT
            notes.append(f"{clean['n_outliers']} spike(s) removed - possible instrument fault")
        if clean["gaps"]:
            notes.append(f"{len(clean['gaps'])} data gap(s) in window")
        if len(y) < MIN_POINTS:
            return SensorAnalysis(**base, health=SensorHealth.INSUFFICIENT_DATA, n_points=len(y), notes=notes)

        kin = await self.call_tool("ts_kinematics", t_days=t, values=y, window_days=1.0)
        if thr.metric == "level":
            recent = [v for ti, v in zip(t, y) if ti >= -0.25] or y[-3:]
            metric = sum(recent) / len(recent)
        else:
            metric = kin["velocity"]
        sev = severity_for(metric, thr)

        forecast = None
        if meta.type in KINEMATIC_TYPES and sev >= 1:
            direction = -1.0 if (thr.absolute and (metric or 0) < 0) else 1.0
            iv = await self.call_tool("ts_inverse_velocity", t_days=t, values=[direction * v for v in y])
            if iv["accelerating"]:
                forecast = iv["forecast_hours"]
                notes.append(f"inverse-velocity trend r2={iv['r2']:.2f} -> failure window ~{forecast:.0f} h")

        change = False
        if meta.type in (SensorType.PIEZOMETER, SensorType.MICROSEISMIC) and len(y) >= 8:
            cp = await self.call_tool("ts_cusum", values=y, noise_floor=thr.noise_floor)
            change = bool(cp["change"] and cp["direction"] == "up")
            if change:
                notes.append("CUSUM regime shift (upward) detected")

        return SensorAnalysis(**base, health=health, n_points=len(y), outliers_removed=clean["n_outliers"],
                              latest_value=y[-1], metric_value=metric, acceleration=kin["acceleration"],
                              severity=sev, forecast_hours=forecast, change_point=change, notes=notes)

    async def cluster(self, analyses: list[SensorAnalysis]) -> list[Cluster]:
        elevated = [a for a in analyses if a.health is SensorHealth.OK and a.severity >= 1]
        if len(elevated) < 2:
            return []
        res = await self.call_tool("geo_cluster", points=[
            {"id": a.sensor_id, "lat": a.lat, "lon": a.lon, "value": float(a.severity)} for a in elevated],
            eps_m=400.0, min_points=2)
        return [Cluster(cluster_id=c["cluster_id"], sensor_ids=c["ids"], centroid_lat=c["centroid_lat"],
                        centroid_lon=c["centroid_lon"]) for c in res["clusters"]]
