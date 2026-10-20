"""Alert Coordinator Agent.

Trigger: `risk.assessed`, `sensor.fault`, `system.tick`.
Decides whether an alert is needed (new level, escalation, cool-down expiry,
all-clear), retrieves the governing emergency procedures with RAG, composes the
message (Claude or template), dispatches it over the level's channels with
fail-over, tracks acknowledgement and escalates unacknowledged alerts.
Emits `alert.dispatched` and `alert.escalated`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from ..config import Settings
from ..events import Event
from ..llm import AlertNarrator
from ..models import Alert, AlertStatus, RiskAssessment, RiskLevel, utcnow
from ..monitoring import log
from ..notify import Dispatcher
from ..rag import ProcedureRetriever
from .base import BaseAgent

RECIPIENTS = {
    RiskLevel.YELLOW: ["shift_supervisor", "geotech_engineer"],
    RiskLevel.ORANGE: ["shift_supervisor", "geotech_engineer", "mine_manager", "safety_officer"],
    RiskLevel.RED: ["shift_supervisor", "geotech_engineer", "mine_manager", "safety_officer",
                    "district_disaster_mgmt", "mines_safety_regulator"],
}
CHANNELS = {
    RiskLevel.YELLOW: ["email", "dashboard"],
    RiskLevel.ORANGE: ["sms", "email", "dashboard"],
    RiskLevel.RED: ["sms", "email", "dashboard"],
}
ESCALATION_TIERS = {1: ["mine_manager"], 2: ["mine_owner_agent", "mines_safety_regulator"]}
MAINT_RECIPIENTS = ["instrumentation_technician", "geotech_engineer"]
REQUIRES_ACK = {RiskLevel.ORANGE, RiskLevel.RED}
CLOSED = {AlertStatus.RESOLVED, AlertStatus.SUPERSEDED}
TARP_QUERY = {RiskLevel.YELLOW: "level 1 trigger YELLOW watch", RiskLevel.ORANGE: "level 2 trigger ORANGE warning",
              RiskLevel.RED: "level 3 trigger RED danger evacuate"}
CONTEXT_QUERIES = {
    "piezometer": "pore pressure water dewatering seepage",
    "microseismic": "micro-seismic event rate blasting",
    "crack": "surface tension cracks inspection",
    "tilt": "tilting structures poles inspection",
}
SAFE_DEFAULT_ACTIONS = ["Notify the mine manager and geotechnical engineer immediately",
                        "Follow the mine's approved Trigger Action Response Plan for this level"]


class AlertCoordinatorAgent(BaseAgent):
    name = "alert_coordinator"

    def __init__(self, *, settings: Settings, rag: ProcedureRetriever, narrator: AlertNarrator,
                 dispatcher: Dispatcher, **kw) -> None:
        super().__init__(**kw)
        self.settings = settings
        self.rag = rag
        self.narrator = narrator
        self.dispatcher = dispatcher
        self.hold_escalations = False  # set by the demo replay so simulated hours do not burn escalation tiers
        self.bus.subscribe("risk.assessed", self.on_risk, self.name)
        self.bus.subscribe("sensor.fault", self.on_fault, f"{self.name}.maintenance")
        self.bus.subscribe("system.tick", self.on_tick, f"{self.name}.escalation")

    # ------------------------------------------------------------ handlers
    async def on_risk(self, event: Event) -> None:
        ra = RiskAssessment.model_validate(event.payload["assessment"])
        zone_name = event.payload.get("zone_name", ra.zone_id)
        last = self.memory.last_alert(ra.zone_id, "RISK")
        active = last if last and last.status not in CLOSED else None

        if ra.level is RiskLevel.GREEN:
            if active:
                await self._all_clear(event, active, ra, zone_name)
            self.beat()
            return
        if active and active.level is ra.level:
            # Same level is already being handled; un-acked alerts are chased by escalation.
            self.metrics.inc("alerts_suppressed_total", zone=ra.zone_id, reason="same_level")
            self.beat()
            return

        alert = await self.compose_risk_alert(ra, zone_name)
        if active:  # escalation or de-escalation replaces the previous alert
            active.status = AlertStatus.SUPERSEDED
            active.updated_at = ra.as_of
            self.memory.save_alert(active)
        await self._dispatch(alert, CHANNELS[ra.level])
        self.memory.save_alert(alert)
        await self.emit(event, "alert.dispatched", _summary(alert))
        self.beat()

    async def on_fault(self, event: Event) -> None:
        p = event.payload
        as_of = datetime.fromisoformat(p["as_of"])
        last = self.memory.last_alert(p["zone_id"], "MAINTENANCE", sensor_id=p["sensor_id"])
        if (last and last.status not in CLOSED
                and as_of - last.created_at < timedelta(hours=self.settings.maintenance_reminder_hours)):
            self.metrics.inc("alerts_suppressed_total", zone=p["zone_id"], reason="maintenance_dedup")
            return
        query = ("instrument not reporting telemetry" if p["health"] == "STALE"
                 else "instrument spikes outliers fault")
        hits = self.rag.search(query, level="MAINT", top_k=1)
        actions = _actions(hits, 4) or ["Inspect the instrument and data logger"]
        msg = (f"[MAINTENANCE] {p['sensor_id']} in {p['zone_id']} is {p['health']}: "
               f"{'; '.join(p.get('notes', []))}. Actions: " + " ".join(f"{i}) {a}" for i, a in enumerate(actions, 1)))
        alert = Alert(kind="MAINTENANCE", zone_id=p["zone_id"], level=RiskLevel.YELLOW, created_at=as_of,
                      updated_at=as_of, status=AlertStatus.DISPATCHED, message=msg, actions=actions,
                      citations=[h["citation"] for h in hits], recipients=MAINT_RECIPIENTS, sensor_id=p["sensor_id"])
        await self._dispatch(alert, ["email", "dashboard"])
        self.memory.save_alert(alert)
        await self.emit(event, "alert.dispatched", _summary(alert))

    async def on_tick(self, event: Event) -> None:
        if self.hold_escalations:
            self.beat()
            return
        await self.check_escalations(datetime.fromisoformat(event.payload["now"]), event)
        self.beat()

    # ------------------------------------------------------------ logic
    async def compose_risk_alert(self, ra: RiskAssessment, zone_name: str) -> Alert:
        hits = self.retrieve_procedures(ra)
        actions = _actions(hits, 10) or SAFE_DEFAULT_ACTIONS
        if not hits:
            self.metrics.inc("rag_empty_total", level=ra.level.value)
        alert = Alert(zone_id=ra.zone_id, level=ra.level, created_at=ra.as_of, updated_at=ra.as_of,
                      status=AlertStatus.PENDING_ACK if ra.level in REQUIRES_ACK else AlertStatus.DISPATCHED,
                      message="", actions=actions, citations=[h["citation"] for h in hits],
                      recipients=list(RECIPIENTS[ra.level]), assessment_id=ra.assessment_id)
        if ra.level in REQUIRES_ACK:
            alert.ack_deadline = ra.as_of + timedelta(minutes=self.settings.ack_timeout_minutes)
        ctx = {"alert_id": alert.alert_id, "level": ra.level.value, "zone_id": ra.zone_id, "zone_name": zone_name,
               "score": ra.score, "confidence": ra.confidence, "reasons": ra.reasons, "flags": ra.flags,
               "exposed_assets": ra.exposed_assets, "actions": actions, "citations": alert.citations}
        alert.message, alert.message_source = await self.narrator.narrate(ctx)
        return alert

    def retrieve_procedures(self, ra: RiskAssessment) -> list[dict]:
        level = ra.level.value
        queries = [TARP_QUERY[ra.level]]  # most urgent first: TARP, evacuation, then context
        if ra.level is RiskLevel.RED:
            queries.append("evacuation execution sirens muster head count")
        if ra.level.rank >= RiskLevel.ORANGE.rank and any(a.get("kind") in {"village", "school"}
                                                          for a in ra.exposed_assets):
            queries.append("community evacuation village residents shelter")
        for t in ra.indicators.get("types", []):
            if t in CONTEXT_QUERIES:
                queries.append(CONTEXT_QUERIES[t])
        if any(f.startswith("DEGRADED_COVERAGE") for f in ra.flags):
            queries.append("degraded coverage instruments healthy")
        seen, hits = set(), []
        for q in queries:
            for h in self.rag.search(q, level=level, top_k=1):
                if h["chunk_id"] not in seen:
                    seen.add(h["chunk_id"])
                    hits.append(h)
        return hits

    async def _dispatch(self, alert: Alert, channels: list[str]) -> None:
        for recipient in alert.recipients:
            for ch in channels:
                alert.deliveries.append(await self.dispatcher.deliver(ch, recipient, alert.message))
        if alert.kind == "RISK" and alert.level is RiskLevel.RED:
            for ch in ("siren", "radio"):
                alert.deliveries.append(await self.dispatcher.deliver(ch, f"zone:{alert.zone_id}", alert.message))
        failed = [d for d in alert.deliveries if not d.ok]
        self.metrics.inc("alerts_dispatched_total", level=alert.level.value, kind=alert.kind)
        if failed:
            log(self.logger, logging.ERROR, "alert deliveries failed on all channels",
                alert=alert.alert_id, failed=len(failed))

    async def _all_clear(self, event: Event, active: Alert, ra: RiskAssessment, zone_name: str) -> None:
        hits = self.rag.search("de-escalation all-clear", level="GREEN", top_k=1)
        msg = (f"[ALL-CLEAR] {ra.zone_id} ({zone_name}) returned to GREEN after {active.level.value} alert "
               f"{active.alert_id}. Indicators below threshold for {self.settings.hysteresis_steps} assessments. "
               "Re-entry only after written clearance by the mine manager.")
        clear = Alert(kind="ALL_CLEAR", zone_id=ra.zone_id, level=RiskLevel.GREEN, created_at=ra.as_of,
                      updated_at=ra.as_of, status=AlertStatus.RESOLVED, message=msg, actions=_actions(hits, 3),
                      citations=[h["citation"] for h in hits], recipients=active.recipients,
                      assessment_id=ra.assessment_id)
        await self._dispatch(clear, ["email", "dashboard"])
        active.status = AlertStatus.RESOLVED
        active.updated_at = ra.as_of
        self.memory.save_alert(active)
        self.memory.save_alert(clear)
        await self.emit(event, "alert.dispatched", _summary(clear))

    async def check_escalations(self, now: datetime, event: Event | None = None) -> list[str]:
        escalated = []
        for alert in self.memory.open_alerts():
            if not alert.ack_deadline or now <= alert.ack_deadline:
                continue
            if alert.escalation_tier >= max(ESCALATION_TIERS):
                continue
            alert.escalation_tier += 1
            alert.status = AlertStatus.ESCALATED
            alert.updated_at = now
            alert.ack_deadline = now + timedelta(minutes=self.settings.ack_timeout_minutes)
            msg = (f"[ESCALATION tier {alert.escalation_tier}] UNACKNOWLEDGED {alert.level.value} alert "
                   f"{alert.alert_id} for {alert.zone_id}. {alert.message}")
            for r in ESCALATION_TIERS[alert.escalation_tier]:
                for ch in ("voice", "sms", "email"):
                    alert.deliveries.append(await self.dispatcher.deliver(ch, r, msg))
            self.memory.save_alert(alert)
            self.metrics.inc("alerts_escalated_total", zone=alert.zone_id)
            escalated.append(alert.alert_id)
            if event is not None:
                await self.emit(event, "alert.escalated", _summary(alert))
        return escalated

    def acknowledge(self, alert_id: str, user: str, note: str = "") -> Alert:
        alert = self.memory.get_alert(alert_id)
        if alert is None:
            raise KeyError(alert_id)
        if alert.status is AlertStatus.ACKNOWLEDGED or alert.status in CLOSED:
            return alert
        alert.status = AlertStatus.ACKNOWLEDGED
        alert.ack_by = user
        alert.ack_at = utcnow()
        alert.updated_at = alert.ack_at
        self.memory.save_alert(alert)
        self.memory.audit("alert.ack", user, {"alert_id": alert_id, "note": note[:500]})
        self.metrics.inc("alerts_acknowledged_total", zone=alert.zone_id)
        return alert


def _actions(hits: list[dict], limit: int) -> list[str]:
    out: list[str] = []
    for h in hits:
        for a in h["actions"]:
            if a not in out:
                out.append(a)
    return out[:limit]


def _summary(alert: Alert) -> dict:
    return {"alert_id": alert.alert_id, "kind": alert.kind, "zone_id": alert.zone_id, "level": alert.level.value,
            "status": alert.status.value, "message_source": alert.message_source,
            "deliveries_ok": sum(d.ok for d in alert.deliveries), "deliveries_failed": sum(not d.ok for d in alert.deliveries)}
