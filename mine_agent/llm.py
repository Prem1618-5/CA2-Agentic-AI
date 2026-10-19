"""Optional Claude integration with deterministic fallbacks.

The safety-critical decisions (risk level, actions, recipients) are always made
by deterministic, testable code. Claude is used only to (a) phrase the alert
message for humans and (b) answer operator questions through read-only tools.
If no credentials are configured, the API fails, the circuit breaker is open,
or the output fails validation, the system falls back to templates, so an
outage of the LLM never blocks an early warning.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

from .config import Settings
from .monitoring import Metrics, get_logger, log
from .resilience import CircuitBreaker, CircuitOpenError

logger = get_logger("llm")

NARRATOR_SYSTEM = (
    "You write early-warning messages for a mine control room. Use only the facts in the JSON you are "
    "given; do not add actions, numbers or places that are not in it. Write at most 110 words, plain text, "
    "starting with the alert level in square brackets followed by the zone id. List the required actions "
    "exactly as given, most urgent first, and end with the acknowledgement instruction."
)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


def make_client(settings: Settings):
    """Return an AsyncAnthropic client, or None when the LLM is disabled/unavailable."""
    if not settings.llm_enabled:
        return None
    try:
        import anthropic
    except ImportError:  # optional dependency
        log(logger, logging.WARNING, "anthropic SDK not installed; LLM features disabled")
        return None
    return anthropic.AsyncAnthropic(timeout=settings.llm_timeout_s, max_retries=2)


def response_text(response) -> str:
    return "".join(b.text for b in response.content if getattr(b, "type", None) == "text").strip()


def template_message(ctx: dict) -> str:
    reasons = "; ".join(ctx.get("reasons", [])[:4]) or "indicators above threshold"
    assets = ", ".join(f"{a['name']} ({a['distance_m']:.0f} m)" for a in ctx.get("exposed_assets", [])[:4]) or "none identified"
    actions = " ".join(f"{i}) {a}" for i, a in enumerate(ctx.get("actions", [])[:6], 1))
    refs = ", ".join(ctx.get("citations", [])[:4])
    return (f"[{ctx['level']}] {ctx['zone_id']} ({ctx.get('zone_name', '')}) subsidence early warning. "
            f"Risk score {ctx['score']:.0f}/100, confidence {ctx['confidence'] * 100:.0f}%. "
            f"Evidence: {reasons}. Exposed: {assets}. Actions: {actions} Ref: {refs}. "
            f"Acknowledge in the control-room console (alert {ctx['alert_id']}).")


def validate_narrative(text: str, ctx: dict) -> bool:
    """Guardrail: the LLM text must name the level and zone, stay short, and not
    introduce numbers that were not present in the facts."""
    if not text or len(text) > 1200:
        return False
    if ctx["level"] not in text or ctx["zone_id"] not in text:
        return False
    facts = json.dumps(ctx)
    for num in re.findall(r"\d+(?:\.\d+)?", text):
        if num not in facts and len(num) > 1:  # single digits allowed for list numbering
            return False
    return True


class AlertNarrator:
    def __init__(self, settings: Settings, metrics: Metrics, client=None) -> None:
        self.settings = settings
        self.metrics = metrics
        self.client = client if client is not None else make_client(settings)
        self.breaker = CircuitBreaker("llm", failure_threshold=2, reset_timeout=120)

    @property
    def enabled(self) -> bool:
        return self.client is not None

    async def narrate(self, ctx: dict) -> tuple[str, str]:
        if not self.enabled:
            return template_message(ctx), "template"
        try:
            text = await self.breaker.call(lambda: self._call(ctx))
        except CircuitOpenError:
            self.metrics.inc("llm_calls_total", outcome="breaker_open")
            return template_message(ctx), "template"
        except Exception as exc:
            self.metrics.inc("llm_calls_total", outcome="error")
            log(logger, logging.WARNING, "LLM narration failed, using template", error=repr(exc))
            return template_message(ctx), "template"
        if text and validate_narrative(text, ctx):
            self.metrics.inc("llm_calls_total", outcome="ok")
            return text, "llm"
        self.metrics.inc("llm_calls_total", outcome="rejected")
        return template_message(ctx), "template"

    async def _call(self, ctx: dict) -> str:
        response = await asyncio.wait_for(
            self.client.beta.messages.create(
                model=self.settings.llm_model,
                max_tokens=4000,
                betas=[FALLBACK_BETA],
                fallbacks="default",
                output_config={"effort": "low"},
                system=NARRATOR_SYSTEM,
                messages=[{"role": "user", "content": "Facts:\n" + json.dumps(ctx, default=str)}],
            ),
            timeout=self.settings.llm_timeout_s,
        )
        if response.stop_reason == "refusal":
            return ""
        return response_text(response)
