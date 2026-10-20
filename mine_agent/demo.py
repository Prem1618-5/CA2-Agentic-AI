"""Demo controller: replays the synthetic 7-day subsidence scenario into a running system.

The scenario is anchored so that its last hour is "now" (start = now - 167 h). `advance(n)` ingests the next
`n` hourly batches through the normal ingestion path (validation, event bus, three agents), ticking the watchdog
in data time exactly like the integration tests do. This lets a tester walk a zone from GREEN to RED and watch
alerts, delivery fail-over, acknowledgement and escalation happen live.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

from .models import ReadingBatch, utcnow
from .orchestrator import MineSystem
from .simulator import generate_scenario

SCENARIO_HOURS = 168


class DemoController:
    def __init__(self, system: MineSystem) -> None:
        self.system = system
        self._batches: list[ReadingBatch] = []
        self.cursor = 0
        self._lock = asyncio.Lock()

    def _build(self) -> None:
        end = utcnow().replace(minute=0, second=0, microsecond=0)
        self._batches = generate_scenario(self.system.site, end, hours=SCENARIO_HOURS)
        self.cursor = 0

    def state(self) -> dict:
        if not self._batches:
            self._build()
        last_ts = None
        if self.cursor:
            last_ts = max(r.ts for r in self._batches[self.cursor - 1].readings).isoformat()
        return {"batches_total": len(self._batches), "batches_sent": self.cursor,
                "scenario_hour": self.cursor, "scenario_day": round(self.cursor / 24, 2),
                "finished": self.cursor >= len(self._batches), "last_data_time": last_ts}

    async def advance(self, hours: int) -> dict:
        async with self._lock:
            if not self._batches:
                self._build()
            sent = rejected = 0
            end = min(self.cursor + hours, len(self._batches))
            self.system.replaying = True
            self.system.alert_agent.hold_escalations = True
            try:
                for batch in self._batches[self.cursor:end]:
                    ts = max(r.ts for r in batch.readings)
                    res = await self.system.ingest(batch, "demo:controller", now=ts + timedelta(minutes=1))
                    await self.system.tick(ts)
                    await self.system.bus.drain()
                    sent += res.accepted
                    rejected += len(res.rejected)
            finally:
                self.system.alert_agent.hold_escalations = False
                self.system.replaying = False
                self._rearm_deadlines()
            advanced = end - self.cursor
            self.cursor = end
            return {"advanced_hours": advanced, "readings_accepted": sent, "readings_rejected": rejected,
                    **self.state()}

    def _rearm_deadlines(self) -> None:
        """Replayed alerts were raised in scenario time; give un-acknowledged ones a fresh wall-clock deadline so a
        tester has a full acknowledgement window (and then sees real escalation) after the replay ends."""
        now = utcnow()
        for alert in self.system.memory.open_alerts():
            alert.ack_deadline = now + timedelta(minutes=self.system.settings.ack_timeout_minutes)
            self.system.memory.save_alert(alert)

    async def reset(self) -> dict:
        async with self._lock:
            await self.system.bus.drain()
            wiped = self.system.memory.reset_operational_data()
            self.system.dispatcher.outbox.clear()
            self.system.bus.dead_letters.clear()
            self._build()
            self.system.memory.audit("demo.reset", "demo:controller", wiped)
            return {"wiped": wiped, **self.state()}
