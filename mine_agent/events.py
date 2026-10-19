"""Asynchronous publish/subscribe event bus.

Agents never call each other directly; they react to events. This keeps them
decoupled and lets the bus provide cross-cutting guarantees:

* per-handler retries with back-off,
* a dead-letter queue (DLQ) for events a handler could not process, with replay,
* correlation ids propagated through every downstream event,
* an audit hook so every event is persisted in temporal memory.
"""
from __future__ import annotations

import asyncio
import logging
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Awaitable, Callable

from .models import utcnow
from .monitoring import Metrics, correlation_id, get_logger, log
from .resilience import retry_async

logger = get_logger("events")

Handler = Callable[["Event"], Awaitable[None]]


@dataclass
class Event:
    topic: str
    payload: dict
    correlation_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: datetime = field(default_factory=utcnow)
    source: str = "system"

    def child(self, topic: str, payload: dict, source: str) -> "Event":
        """Derive a downstream event that keeps the same correlation id."""
        return Event(topic=topic, payload=payload, correlation_id=self.correlation_id, source=source)


@dataclass
class DeadLetter:
    event: Event
    handler: str
    error: str
    failed_at: datetime = field(default_factory=utcnow)


@dataclass
class _Subscription:
    name: str
    handler: Handler


class EventBus:
    def __init__(self, metrics: Metrics, *, handler_attempts: int = 3, base_delay: float = 0.01) -> None:
        self.metrics = metrics
        self.handler_attempts = handler_attempts
        self.base_delay = base_delay
        self._subs: dict[str, list[_Subscription]] = {}
        self._queue: asyncio.Queue[Event] | None = None
        self._worker: asyncio.Task | None = None
        self.dead_letters: list[DeadLetter] = []
        self.audit_hook: Callable[[Event], None] | None = None

    # -- wiring -----------------------------------------------------------
    def subscribe(self, topic: str, handler: Handler, name: str) -> None:
        self._subs.setdefault(topic, []).append(_Subscription(name, handler))

    def topics(self) -> dict[str, list[str]]:
        return {t: [s.name for s in subs] for t, subs in self._subs.items()}

    @property
    def queue(self) -> asyncio.Queue[Event]:
        if self._queue is None:
            self._queue = asyncio.Queue()
        return self._queue

    @property
    def running(self) -> bool:
        return self._worker is not None and not self._worker.done()

    # -- lifecycle --------------------------------------------------------
    async def start(self) -> None:
        if not self.running:
            self._worker = asyncio.create_task(self._run(), name="event-bus-worker")

    async def stop(self) -> None:
        if self._worker:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None

    async def drain(self) -> None:
        """Wait until every queued event (and the events they spawn) is handled."""
        await self.queue.join()

    # -- publishing -------------------------------------------------------
    async def publish(self, event: Event) -> None:
        self.metrics.inc("events_published_total", topic=event.topic)
        if self.audit_hook:
            try:
                self.audit_hook(event)
            except Exception:  # auditing must never break the pipeline
                logger.exception("audit hook failed")
        await self.queue.put(event)
        self.metrics.set("event_queue_depth", self.queue.qsize())

    # -- dispatch ---------------------------------------------------------
    async def _run(self) -> None:
        while True:
            event = await self.queue.get()
            try:
                await self._dispatch(event)
            except Exception:  # pragma: no cover - _dispatch already guards
                logger.exception("dispatch crashed")
            finally:
                self.queue.task_done()
                self.metrics.set("event_queue_depth", self.queue.qsize())

    async def _dispatch(self, event: Event) -> None:
        token = correlation_id.set(event.correlation_id)
        try:
            for sub in self._subs.get(event.topic, []):
                await self._deliver(sub, event)
        finally:
            correlation_id.reset(token)

    async def _deliver(self, sub: _Subscription, event: Event) -> bool:
        def on_retry(attempt: int, exc: BaseException) -> None:
            self.metrics.inc("handler_retries_total", handler=sub.name)
            log(logger, logging.WARNING, "handler failed, retrying", handler=sub.name,
                topic=event.topic, attempt=attempt, error=repr(exc))

        try:
            with self.metrics.timer("handler_seconds", handler=sub.name):
                await retry_async(lambda: sub.handler(event), attempts=self.handler_attempts,
                                  base_delay=self.base_delay, on_retry=on_retry)
            self.metrics.inc("events_handled_total", handler=sub.name)
            return True
        except Exception as exc:
            self.dead_letters.append(DeadLetter(event, sub.name, f"{exc!r}\n{traceback.format_exc(limit=3)}"))
            self.metrics.inc("dead_letters_total", handler=sub.name)
            self.metrics.set("dead_letter_queue_size", len(self.dead_letters))
            log(logger, logging.ERROR, "handler exhausted retries -> DLQ", handler=sub.name,
                topic=event.topic, error=repr(exc))
            return False

    async def replay_dead_letters(self) -> dict:
        """Re-deliver dead-lettered events to the handler that failed them."""
        pending, self.dead_letters = self.dead_letters, []
        recovered = 0
        for dl in pending:
            sub = next((s for s in self._subs.get(dl.event.topic, []) if s.name == dl.handler), None)
            if sub is None:
                self.dead_letters.append(dl)
                continue
            token = correlation_id.set(dl.event.correlation_id)
            try:
                if await self._deliver(sub, dl.event):
                    recovered += 1
            finally:
                correlation_id.reset(token)
        self.metrics.set("dead_letter_queue_size", len(self.dead_letters))
        return {"replayed": len(pending), "recovered": recovered, "remaining": len(self.dead_letters)}
