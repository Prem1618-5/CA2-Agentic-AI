from __future__ import annotations

from datetime import datetime
from typing import Any

from ..events import Event, EventBus
from ..memory import TemporalMemory
from ..models import SiteConfig, utcnow
from ..monitoring import Metrics, get_logger
from ..tools.registry import ToolRegistry


class BaseAgent:
    """Common plumbing: tool calling through the registry, event publishing and
    a heartbeat that the readiness probe inspects."""

    name = "agent"

    def __init__(self, *, bus: EventBus, tools: ToolRegistry, memory: TemporalMemory,
                 site: SiteConfig, metrics: Metrics) -> None:
        self.bus = bus
        self.tools = tools
        self.memory = memory
        self.site = site
        self.metrics = metrics
        self.logger = get_logger(self.name)
        self.last_heartbeat: datetime | None = None
        self.handled = 0

    async def call_tool(self, tool: str, **args) -> Any:
        return await self.tools.call(tool, args, caller=self.name)

    async def emit(self, parent: Event, topic: str, payload: dict) -> None:
        await self.bus.publish(parent.child(topic, payload, source=self.name))

    def beat(self) -> None:
        self.last_heartbeat = utcnow()
        self.handled += 1
        self.metrics.set("agent_last_heartbeat", self.last_heartbeat.timestamp(), agent=self.name)
