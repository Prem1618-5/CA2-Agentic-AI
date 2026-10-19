"""Observability: structured JSON logging, correlation ids and Prometheus metrics."""
from __future__ import annotations

import contextvars
import json
import logging
import sys
import threading
import time
from collections import defaultdict
from contextlib import contextmanager

correlation_id: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + "Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "correlation_id": correlation_id.get(),
        }
        extra = getattr(record, "fields", None)
        if extra:
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger("mine_agent")
    if any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(level)
    root.propagate = False


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"mine_agent.{name}")


def log(logger: logging.Logger, level: int, msg: str, **fields) -> None:
    logger.log(level, msg, extra={"fields": fields})


_BUCKETS = (0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0)


class Metrics:
    """Tiny thread-safe metrics registry with Prometheus text exposition."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.counters: dict[tuple[str, tuple], float] = defaultdict(float)
        self.gauges: dict[tuple[str, tuple], float] = {}
        self.hist: dict[tuple[str, tuple], list] = {}

    @staticmethod
    def _key(name: str, labels: dict | None) -> tuple[str, tuple]:
        return name, tuple(sorted((labels or {}).items()))

    def inc(self, name: str, value: float = 1.0, **labels) -> None:
        with self._lock:
            self.counters[self._key(name, labels)] += value

    def set(self, name: str, value: float, **labels) -> None:
        with self._lock:
            self.gauges[self._key(name, labels)] = value

    def observe(self, name: str, value: float, **labels) -> None:
        with self._lock:
            h = self.hist.setdefault(self._key(name, labels), [0, 0.0, [0] * len(_BUCKETS)])
            h[0] += 1
            h[1] += value
            for i, b in enumerate(_BUCKETS):
                if value <= b:
                    h[2][i] += 1

    @contextmanager
    def timer(self, name: str, **labels):
        start = time.perf_counter()
        try:
            yield
        finally:
            self.observe(name, time.perf_counter() - start, **labels)

    def counter_value(self, name: str, **labels) -> float:
        return self.counters.get(self._key(name, labels), 0.0)

    def counter_total(self, name: str) -> float:
        return sum(v for (n, _), v in self.counters.items() if n == name)

    def render_prometheus(self) -> str:
        def fmt(labels: tuple, extra: dict | None = None) -> str:
            items = list(labels) + sorted((extra or {}).items())
            if not items:
                return ""
            inner = ",".join(f'{k}="{str(v)}"'.replace("\n", " ") for k, v in items)
            return "{" + inner + "}"

        lines: list[str] = []
        with self._lock:
            for (name, labels), v in sorted(self.counters.items()):
                lines.append(f"mine_{name}{fmt(labels)} {v}")
            for (name, labels), v in sorted(self.gauges.items()):
                lines.append(f"mine_{name}{fmt(labels)} {v}")
            for (name, labels), (count, total, buckets) in sorted(self.hist.items()):
                for b, c in zip(_BUCKETS, buckets):
                    lines.append(f"mine_{name}_bucket{fmt(labels, {'le': b})} {c}")
                lines.append(f"mine_{name}_bucket{fmt(labels, {'le': '+Inf'})} {count}")
                lines.append(f"mine_{name}_count{fmt(labels)} {count}")
                lines.append(f"mine_{name}_sum{fmt(labels)} {total:.6f}")
        return "\n".join(lines) + "\n"
