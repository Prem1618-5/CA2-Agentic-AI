"""Tool registry: the single, validated entry point through which agents (and
the optional LLM assistant) invoke capabilities.

Each tool declares a pydantic input model. `ToolRegistry.call` validates the
arguments, enforces a timeout, retries transient failures, records metrics and
keeps an audit trail. The same declarations are exported as JSON schemas for
Claude tool calling, so the LLM and the deterministic agents share one contract.
"""
from __future__ import annotations

import asyncio
import inspect
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from ..monitoring import Metrics, correlation_id
from ..resilience import retry_async


class ToolError(Exception):
    """A tool failed while executing."""


class ToolValidationError(ToolError):
    """The arguments supplied to a tool did not satisfy its schema."""


class ToolNotFoundError(ToolError):
    pass


class TransientToolError(ToolError):
    """Raised by tools for errors worth retrying (I/O hiccups, timeouts)."""


@dataclass
class Tool:
    name: str
    description: str
    input_model: type[BaseModel]
    func: Callable[[Any], Any]
    timeout_s: float = 5.0
    attempts: int = 1
    tags: set[str] = field(default_factory=set)

    def json_schema(self) -> dict:
        schema = self.input_model.model_json_schema()
        schema.pop("title", None)
        return schema


class ToolRegistry:
    def __init__(self, metrics: Metrics, audit_size: int = 500) -> None:
        self.metrics = metrics
        self._tools: dict[str, Tool] = {}
        self.audit: deque[dict] = deque(maxlen=audit_size)

    def register(self, tool: Tool) -> Tool:
        if tool.name in self._tools:
            raise ValueError(f"tool {tool.name!r} already registered")
        self._tools[tool.name] = tool
        return tool

    def names(self, tag: str | None = None) -> list[str]:
        return sorted(n for n, t in self._tools.items() if tag is None or tag in t.tags)

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFoundError(f"unknown tool {name!r}") from None

    def anthropic_tools(self, names: list[str]) -> list[dict]:
        """Tool definitions in the shape the Claude Messages API expects."""
        return [
            {"name": t.name, "description": t.description, "input_schema": t.json_schema()}
            for t in (self.get(n) for n in names)
        ]

    async def call(self, name: str, args: dict | BaseModel, *, caller: str) -> Any:
        tool = self.get(name)
        try:
            params = args if isinstance(args, tool.input_model) else tool.input_model.model_validate(args)
        except ValidationError as exc:
            self.metrics.inc("tool_calls_total", tool=name, outcome="invalid")
            self._record(name, caller, "invalid", 0.0, str(exc.errors(include_url=False)[:3]))
            raise ToolValidationError(f"{name}: invalid arguments: {exc.errors(include_url=False)}") from exc

        async def run_once() -> Any:
            if inspect.iscoroutinefunction(tool.func):
                return await asyncio.wait_for(tool.func(params), timeout=tool.timeout_s)
            # CPU-light numeric tools run inline; they are bounded by input size limits.
            return tool.func(params)

        start = time.perf_counter()
        try:
            result = await retry_async(run_once, attempts=tool.attempts,
                                       retry_on=(TransientToolError, asyncio.TimeoutError),
                                       base_delay=0.01)
        except asyncio.TimeoutError as exc:
            self._fail(name, caller, start, "timeout", exc)
            raise ToolError(f"{name}: timed out after {tool.timeout_s}s") from exc
        except ToolError as exc:
            self._fail(name, caller, start, "error", exc)
            raise
        except Exception as exc:
            self._fail(name, caller, start, "error", exc)
            raise ToolError(f"{name}: {exc}") from exc
        elapsed = time.perf_counter() - start
        self.metrics.inc("tool_calls_total", tool=name, outcome="ok")
        self.metrics.observe("tool_seconds", elapsed, tool=name)
        self._record(name, caller, "ok", elapsed)
        return result

    def _fail(self, name: str, caller: str, start: float, outcome: str, exc: BaseException) -> None:
        self.metrics.inc("tool_calls_total", tool=name, outcome=outcome)
        self._record(name, caller, outcome, time.perf_counter() - start, repr(exc))

    def _record(self, name: str, caller: str, outcome: str, elapsed: float, error: str | None = None) -> None:
        self.audit.append({"tool": name, "caller": caller, "outcome": outcome,
                           "ms": round(elapsed * 1000, 3), "error": error,
                           "correlation_id": correlation_id.get()})
