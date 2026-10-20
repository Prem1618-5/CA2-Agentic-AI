"""Composition root: builds memory, tools, RAG, LLM, notifier, event bus and the
three agents, and exposes ingestion / tick / health operations to the API."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .agents import AlertCoordinatorAgent, RiskAssessmentAgent, SensorAnalysisAgent
from .assistant import OperatorAssistant
from .config import Settings
from .events import Event, EventBus
from .llm import AlertNarrator
from .memory import TemporalMemory
from .models import IngestResult, ReadingBatch, RejectedReading, SiteConfig, new_id, utcnow
from .monitoring import Metrics, configure_logging, get_logger, log
from .notify import Dispatcher
from .rag import ProcedureRetriever
from .tools import build_registry

logger = get_logger("orchestrator")

MAX_FUTURE_SKEW = timedelta(minutes=5)
MAX_BACKFILL = timedelta(days=30)


def load_site(path: str) -> SiteConfig:
    return SiteConfig.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))


class MineSystem:
    def __init__(self, settings: Settings | None = None, *, llm_client=None) -> None:
        configure_logging()
        self.settings = settings or Settings.from_env()
        self.settings.validate_for_production()
        self.metrics = Metrics()
        self.site = load_site(self.settings.site_config_path)
        self.memory = TemporalMemory(self.settings.db_path)
        self.rag = ProcedureRetriever(self.settings.knowledge_dir)
        self.tools = build_registry(self.metrics, self.memory, self.rag, self.site)
        self.bus = EventBus(self.metrics)
        self.bus.audit_hook = self._audit_event
        self.dispatcher = Dispatcher(self.settings, self.metrics)
        self.narrator = AlertNarrator(self.settings, self.metrics, client=llm_client)
        self.assistant = OperatorAssistant(self.settings, self.tools, self.metrics, client=llm_client)
        common = dict(bus=self.bus, tools=self.tools, memory=self.memory, site=self.site, metrics=self.metrics)
        self.sensor_agent = SensorAnalysisAgent(settings=self.settings, **common)
        self.risk_agent = RiskAssessmentAgent(settings=self.settings, **common)
        self.alert_agent = AlertCoordinatorAgent(settings=self.settings, rag=self.rag, narrator=self.narrator,
                                                 dispatcher=self.dispatcher, **common)
        self.agents = [self.sensor_agent, self.risk_agent, self.alert_agent]
        self._ticker: asyncio.Task | None = None
        self.replaying = False  # demo replay in progress: the wall-clock watchdog tick is skipped
        self.started_at = utcnow()

    # ------------------------------------------------------------ lifecycle
    async def start(self, *, ticker: bool = False) -> None:
        await self.bus.start()
        recovered = self.memory.open_alerts()
        if recovered:  # crash recovery: un-acked alerts keep their deadlines and will escalate
            log(logger, logging.WARNING, "recovered open alerts from memory", count=len(recovered))
        self.metrics.set("open_alerts_recovered", len(recovered))
        if ticker:
            self._ticker = asyncio.create_task(self._tick_loop(), name="watchdog-ticker")

    async def stop(self) -> None:
        if self._ticker:
            self._ticker.cancel()
            try:
                await self._ticker
            except asyncio.CancelledError:
                pass
        await self.bus.stop()

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.tick_interval_s)
            if self.replaying:
                continue
            try:
                await self.tick(utcnow())
            except Exception:
                logger.exception("tick failed")

    # ------------------------------------------------------------ operations
    def validate_batch(self, batch: ReadingBatch, now: datetime) -> tuple[list, list[RejectedReading]]:
        ok, rejected = [], []
        for i, r in enumerate(batch.readings):
            meta = self.site.sensor(r.sensor_id)
            reason = None
            if meta is None:
                reason = "unknown sensor"
            else:
                thr = self.site.thresholds[meta.type]
                if not thr.valid_min <= r.value <= thr.valid_max:
                    reason = f"value {r.value} outside physical range [{thr.valid_min}, {thr.valid_max}]"
                elif r.ts > now + MAX_FUTURE_SKEW:
                    reason = "timestamp is in the future"
                elif r.ts < now - MAX_BACKFILL:
                    reason = "timestamp older than backfill limit"
            if reason:
                rejected.append(RejectedReading(index=i, sensor_id=r.sensor_id, reason=reason))
                self.metrics.inc("readings_rejected_total", reason=reason.split(" ")[0])
            else:
                ok.append(r)
        return ok, rejected

    async def ingest(self, batch: ReadingBatch, actor: str, *, now: datetime | None = None) -> IngestResult:
        now = now or utcnow()
        valid, rejected = self.validate_batch(batch, now)
        inserted, dupes = self.memory.add_readings(valid, batch.gateway_id) if valid else (0, 0)
        self.metrics.inc("readings_ingested_total", inserted)
        self.metrics.inc("readings_duplicate_total", dupes)
        batch_id = new_id("BATCH")
        self.memory.audit("ingest", actor, {"batch_id": batch_id, "gateway": batch.gateway_id, "accepted": inserted,
                                            "duplicates": dupes, "rejected": len(rejected)})
        if inserted:
            as_of = max(r.ts for r in valid)
            await self.bus.publish(Event("sensor.batch.ingested", {"batch_id": batch_id, "as_of": as_of.isoformat(),
                                                                   "gateway_id": batch.gateway_id},
                                         source=f"gateway:{batch.gateway_id}"))
        return IngestResult(batch_id=batch_id, accepted=inserted, duplicates=dupes, rejected=rejected)

    async def tick(self, now: datetime) -> None:
        await self.bus.publish(Event("system.tick", {"now": now.astimezone(timezone.utc).isoformat()}))

    def _audit_event(self, event: Event) -> None:
        summary = {k: v for k, v in event.payload.items() if k not in ("sensors", "clusters")}
        if "assessment" in summary:
            a = summary.pop("assessment")
            summary.update(zone_id=a["zone_id"], level=a["level"], score=a["score"])
        self.memory.audit(f"event:{event.topic}", event.source, summary, event.correlation_id)

    def readiness(self) -> dict:
        checks = {"database": False, "event_bus": self.bus.running, "knowledge_base": len(self.rag.chunks) > 0}
        try:
            checks["database"] = self.memory.ping()
        except Exception:
            pass
        agents = {a.name: {"handled": a.handled,
                           "last_heartbeat": a.last_heartbeat.isoformat() if a.last_heartbeat else None}
                  for a in self.agents}
        return {"ready": all(checks.values()), "checks": checks, "agents": agents,
                "dead_letters": len(self.bus.dead_letters), "channels": self.dispatcher.breaker_states(),
                "llm": {"enabled": self.narrator.enabled, "breaker": self.narrator.breaker.state.value},
                "uptime_s": round((utcnow() - self.started_at).total_seconds(), 1)}
