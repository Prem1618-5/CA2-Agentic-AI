"""Risk Assessment Agent.

Trigger: `analysis.completed`. Fuses per-instrument evidence into a zone risk
score, applies validation rules (corroboration, coverage), uses temporal memory
for persistence and de-escalation hysteresis, and computes surface-asset
exposure with the geospatial tool. Emits `risk.assessed` for every zone.

Scoring (0-100):
  primary kinematics   max healthy severity -> 0/20/40/60
  corroboration        +5 per additional elevated instrument (max +15)
  multi-modal          +10 if >= 2 instrument types are elevated
  acceleration         +10 if an elevated kinematic sensor is accelerating
  failure forecast     +20 if inverse velocity < 48 h, +10 if < 120 h
  spatial cluster      +5 if a cluster of >= 3 instruments exists
  persistence          +5 if the previous 3 assessments were already elevated
Level: <25 GREEN, <50 YELLOW, <75 ORANGE, >=75 RED.
"""
from __future__ import annotations

from datetime import datetime

from ..config import Settings
from ..events import Event
from ..models import (Cluster, RiskAssessment, RiskLevel, SensorAnalysis, SensorHealth, SensorType)
from .base import BaseAgent
from .sensor_analysis import KINEMATIC_TYPES

EXPOSURE_RADIUS_M = {RiskLevel.YELLOW: 300.0, RiskLevel.ORANGE: 600.0, RiskLevel.RED: 1000.0}


def level_for_score(score: float) -> RiskLevel:
    if score >= 75:
        return RiskLevel.RED
    if score >= 50:
        return RiskLevel.ORANGE
    if score >= 25:
        return RiskLevel.YELLOW
    return RiskLevel.GREEN


class RiskAssessmentAgent(BaseAgent):
    name = "risk_assessment"

    def __init__(self, *, settings: Settings, **kw) -> None:
        super().__init__(**kw)
        self.settings = settings
        self.bus.subscribe("analysis.completed", self.on_analysis, self.name)

    async def on_analysis(self, event: Event) -> None:
        as_of = datetime.fromisoformat(event.payload["as_of"])
        sensors = [SensorAnalysis.model_validate(s) for s in event.payload["sensors"]]
        clusters = [Cluster.model_validate(c) for c in event.payload["clusters"]]
        for zone in self.site.zones:
            zs = [s for s in sensors if s.zone_id == zone.zone_id]
            ra = await self.assess_zone(zone.zone_id, zs, clusters, as_of)
            self.memory.add_assessment(ra)
            self.metrics.set("zone_risk_score", ra.score, zone=zone.zone_id)
            self.metrics.set("zone_risk_level", ra.level.rank, zone=zone.zone_id)
            await self.emit(event, "risk.assessed", {"assessment": ra.model_dump(mode="json"),
                                                     "zone_name": zone.name})
        self.beat()

    async def assess_zone(self, zone_id: str, sensors: list[SensorAnalysis], clusters: list[Cluster],
                          as_of: datetime) -> RiskAssessment:
        thresholds = self.site.thresholds
        healthy = [s for s in sensors if s.health is SensorHealth.OK]
        elevated = [s for s in healthy if s.severity >= 1]
        coverage = len(healthy) / len(sensors) if sensors else 0.0
        reasons: list[str] = []
        flags: list[str] = []
        score = 0.0

        max_sev = max((s.severity for s in healthy), default=0)
        score += {0: 0, 1: 20, 2: 40, 3: 60}[max_sev]
        for s in sorted(elevated, key=lambda s: -s.severity):
            unit = "events/h" if s.type is SensorType.MICROSEISMIC else "/day"
            reasons.append(f"{s.sensor_id} ({s.type.value}) {s.metric_value:.2f} {unit} "
                           f"-> {RiskLevel.from_rank(s.severity).value}")

        if len(elevated) > 1:
            score += min(len(elevated) - 1, 3) * 5
        types = {s.type for s in elevated}
        if len(types) >= 2:
            score += 10
            reasons.append(f"multi-instrument corroboration ({', '.join(sorted(t.value for t in types))})")

        accelerating = [s for s in elevated if s.type in KINEMATIC_TYPES and s.acceleration is not None
                        and abs(s.acceleration) > 0.25 * thresholds[s.type].yellow
                        and (s.acceleration > 0) == ((s.metric_value or 0) >= 0)]
        if accelerating:
            score += 10
            reasons.append("accelerating displacement at " + ", ".join(s.sensor_id for s in accelerating))

        forecasts = [s.forecast_hours for s in elevated if s.forecast_hours is not None]
        min_forecast = min(forecasts) if forecasts else None
        if min_forecast is not None:
            if min_forecast < 48:
                score += 20
            elif min_forecast < 120:
                score += 10
            reasons.append(f"inverse-velocity failure forecast ~{min_forecast:.0f} h")

        zone_clusters = [c for c in clusters if any(sid in {s.sensor_id for s in sensors} for sid in c.sensor_ids)]
        biggest = max(zone_clusters, key=lambda c: len(c.sensor_ids), default=None)
        if biggest and len(biggest.sensor_ids) >= 3:
            score += 5
            reasons.append(f"spatial cluster of {len(biggest.sensor_ids)} instruments")

        history = self.memory.recent_assessments(zone_id, max(3, self.settings.hysteresis_steps))
        if len(history) >= 3 and all(h.raw_level.rank >= 1 for h in history[:3]) and elevated:
            score += 5
            reasons.append("elevated for 3+ consecutive assessments")

        score = min(100.0, score)
        raw = level_for_score(score)

        # --- validation rules ------------------------------------------------
        if len(elevated) == 1 and raw.rank > RiskLevel.YELLOW.rank:
            raw = RiskLevel.YELLOW
            flags.append("UNCORROBORATED: single instrument - field verification required before escalation")
        elif len(elevated) == 1:
            flags.append("UNCORROBORATED: single instrument")
        if coverage < 0.5:
            flags.append(f"DEGRADED_COVERAGE: only {len(healthy)}/{len(sensors)} instruments healthy")
        for s in sensors:
            if s.health is not SensorHealth.OK:
                flags.append(f"{s.sensor_id} {s.health.value}")

        # --- hysteresis: escalate immediately, de-escalate slowly -----------
        level = raw
        if history:
            prev = history[0].level
            if raw.rank < prev.rank:
                window = [raw] + [h.raw_level for h in history[: self.settings.hysteresis_steps - 1]]
                if len(window) >= self.settings.hysteresis_steps and all(r.rank < prev.rank for r in window):
                    level = RiskLevel.from_rank(prev.rank - 1)
                    flags.append(f"de-escalated from {prev.value} after {len(window)} lower assessments")
                else:
                    level = prev
                    flags.append(f"holding {prev.value} (hysteresis)")
            if coverage < 0.5 and level.rank < prev.rank:
                level = prev  # never relax a level while blind
                flags.append("level held: degraded coverage")

        confidence = coverage * (0.5 + 0.5 * min(len(elevated), 3) / 3) if elevated else coverage

        hotspot = None
        exposed: list[dict] = []
        if level is not RiskLevel.GREEN:
            if biggest:
                hotspot = (biggest.centroid_lat, biggest.centroid_lon)
            elif elevated:
                w = [s.severity for s in elevated]
                hotspot = (sum(s.lat * wi for s, wi in zip(elevated, w)) / sum(w),
                           sum(s.lon * wi for s, wi in zip(elevated, w)) / sum(w))
            elif history and history[0].hotspot:
                hotspot = history[0].hotspot
            if hotspot:
                res = await self.call_tool("geo_assets_within", lat=hotspot[0], lon=hotspot[1],
                                           radius_m=EXPOSURE_RADIUS_M[level],
                                           assets=[a.model_dump() for a in self.site.assets])
                exposed = res["assets"]

        return RiskAssessment(
            zone_id=zone_id, as_of=as_of, score=round(score, 1), raw_level=raw, level=level,
            confidence=round(confidence, 3), reasons=reasons, flags=flags, hotspot=hotspot,
            exposed_assets=exposed,
            indicators={"max_severity": max_sev, "elevated": [s.sensor_id for s in elevated],
                        "types": sorted(t.value for t in types), "min_forecast_h": min_forecast,
                        "coverage": round(coverage, 3), "accelerating": [s.sensor_id for s in accelerating]})
