"""Notification channels with retry, circuit breakers and fail-over.

Real deployments plug in an SMS gateway, e-mail relay, PA/siren controller and
a webhook to the mine's incident system. Here the SMS / siren / e-mail / radio
channels are simulated (they record to an outbox), while the webhook channel
performs a real signed HTTPS POST when configured.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
import time
from dataclasses import dataclass, field

import httpx

from .config import Settings
from .models import Delivery
from .monitoring import Metrics
from .resilience import CircuitBreaker, CircuitOpenError, retry_async


class DeliveryError(Exception):
    pass


@dataclass
class OutboxMessage:
    channel: str
    recipient: str
    message: str
    ts: float = field(default_factory=time.time)


class Channel:
    name = "base"

    def __init__(self, outbox: list[OutboxMessage]) -> None:
        self.outbox = outbox

    async def send(self, recipient: str, message: str) -> None:
        self.outbox.append(OutboxMessage(self.name, recipient, message))


class DashboardChannel(Channel):
    name = "dashboard"


class EmailChannel(Channel):
    name = "email"


class RadioChannel(Channel):
    name = "radio"


class VoiceCallChannel(Channel):
    name = "voice"


class SirenChannel(Channel):
    name = "siren"


class SimulatedSmsChannel(Channel):
    """SMS gateway simulator with configurable failure rate for resilience demos."""

    name = "sms"

    def __init__(self, outbox: list[OutboxMessage], failure_rate: float = 0.0, seed: int = 7) -> None:
        super().__init__(outbox)
        self.failure_rate = failure_rate
        self._rng = random.Random(seed)
        self.forced_down = False

    async def send(self, recipient: str, message: str) -> None:
        if self.forced_down or self._rng.random() < self.failure_rate:
            raise DeliveryError("SMS gateway unavailable")
        await super().send(recipient, message[:480])


class WebhookChannel(Channel):
    name = "webhook"

    def __init__(self, outbox: list[OutboxMessage], url: str, secret: str, timeout: float = 5.0) -> None:
        super().__init__(outbox)
        self.url, self.secret, self.timeout = url, secret, timeout

    async def send(self, recipient: str, message: str) -> None:
        body = json.dumps({"recipient": recipient, "message": message}).encode()
        ts = str(int(time.time()))
        sig = hmac.new(self.secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(self.url, content=body, headers={
                "Content-Type": "application/json", "X-Timestamp": ts, "X-Signature": sig})
        if resp.status_code >= 300:
            raise DeliveryError(f"webhook returned {resp.status_code}")
        await super().send(recipient, message)


# Channel -> fallback channel when it is down. Dashboard is the final sink.
FALLBACKS = {"sms": "voice", "voice": "radio", "siren": "radio", "email": "dashboard",
             "webhook": "dashboard", "radio": "dashboard"}


class Dispatcher:
    def __init__(self, settings: Settings, metrics: Metrics) -> None:
        self.metrics = metrics
        self.outbox: list[OutboxMessage] = []
        self.channels: dict[str, Channel] = {
            c.name: c for c in (
                DashboardChannel(self.outbox), EmailChannel(self.outbox), RadioChannel(self.outbox),
                VoiceCallChannel(self.outbox), SirenChannel(self.outbox),
                SimulatedSmsChannel(self.outbox, settings.sms_failure_rate))
        }
        if settings.webhook_url:
            self.channels["webhook"] = WebhookChannel(self.outbox, settings.webhook_url, settings.webhook_secret)
        self.breakers = {name: CircuitBreaker(f"channel:{name}", failure_threshold=3, reset_timeout=60)
                         for name in self.channels}

    async def deliver(self, channel: str, recipient: str, message: str) -> Delivery:
        attempts = 0
        errors = []
        current: str | None = channel
        visited = set()
        while current and current not in visited:
            visited.add(current)
            ch, breaker = self.channels.get(current), self.breakers.get(current)
            if ch is None:
                errors.append(f"{current}: not configured")
                current = FALLBACKS.get(current)
                continue

            async def attempt(ch=ch, breaker=breaker):
                nonlocal attempts
                attempts += 1
                return await breaker.call(lambda: ch.send(recipient, message))

            try:
                await retry_async(attempt, attempts=3, base_delay=0.01, no_retry_on=(CircuitOpenError,))
                self.metrics.inc("notifications_total", channel=current, outcome="ok")
                if current != channel:
                    self.metrics.inc("notification_failovers_total", primary=channel, fallback=current)
                return Delivery(channel=channel, recipient=recipient, ok=True, attempts=attempts, via=current,
                                error="; ".join(errors) or None)
            except Exception as exc:
                errors.append(f"{current}: {exc}")
                self.metrics.inc("notifications_total", channel=current, outcome="failed")
                current = FALLBACKS.get(current)
        return Delivery(channel=channel, recipient=recipient, ok=False, attempts=attempts, via="none",
                        error="; ".join(errors))

    def breaker_states(self) -> dict[str, str]:
        return {name: b.state.value for name, b in self.breakers.items()}
