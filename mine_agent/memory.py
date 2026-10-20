"""Temporal memory backed by SQLite.

Stores the raw sensor time series, every risk assessment, every alert and an
append-only audit log of events. Agents use it to reason over time:
sliding analysis windows, baseline comparisons, persistence of elevated risk,
hysteresis on de-escalation, alert cool-downs and crash recovery of
unacknowledged alerts after a restart.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .models import Alert, AlertStatus, RiskAssessment, SensorReading

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    sensor_id TEXT NOT NULL,
    ts REAL NOT NULL,
    value REAL NOT NULL,
    gateway_id TEXT NOT NULL,
    PRIMARY KEY (sensor_id, ts)
);
CREATE TABLE IF NOT EXISTS assessments (
    assessment_id TEXT PRIMARY KEY,
    zone_id TEXT NOT NULL,
    as_of REAL NOT NULL,
    score REAL NOT NULL,
    raw_level TEXT NOT NULL,
    level TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_assess_zone ON assessments(zone_id, as_of);
CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    zone_id TEXT NOT NULL,
    level TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    sensor_id TEXT,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_alert_zone ON alerts(zone_id, created_at);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    correlation_id TEXT,
    detail TEXT NOT NULL
);
"""


def _epoch(dt: datetime) -> float:
    return dt.astimezone(timezone.utc).timestamp()


def _dt(x: float) -> datetime:
    return datetime.fromtimestamp(x, tz=timezone.utc)


class TemporalMemory:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def ping(self) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1").fetchone()[0] == 1

    def reset_operational_data(self) -> dict:
        """Delete readings, assessments and alerts (the audit log is kept). Used by the demo controls."""
        with self._lock:
            counts = {}
            for table in ("readings", "assessments", "alerts"):
                counts[table] = self._db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                self._db.execute(f"DELETE FROM {table}")
        return counts

    # -- readings -------------------------------------------------------
    def add_readings(self, readings: list[SensorReading], gateway_id: str) -> tuple[int, int]:
        """Idempotent insert. Returns (inserted, duplicates)."""
        rows = [(r.sensor_id, _epoch(r.ts), r.value, gateway_id) for r in readings]
        with self._lock:
            before = self._db.total_changes
            self._db.execute("BEGIN")
            self._db.executemany(
                "INSERT OR IGNORE INTO readings(sensor_id, ts, value, gateway_id) VALUES (?,?,?,?)", rows)
            self._db.execute("COMMIT")
            inserted = self._db.total_changes - before
        return inserted, len(rows) - inserted

    def series(self, sensor_id: str, since: datetime, until: datetime) -> list[tuple[datetime, float]]:
        with self._lock:
            cur = self._db.execute(
                "SELECT ts, value FROM readings WHERE sensor_id=? AND ts>=? AND ts<=? ORDER BY ts",
                (sensor_id, _epoch(since), _epoch(until)))
            return [(_dt(ts), v) for ts, v in cur.fetchall()]

    def last_seen(self) -> dict[str, datetime]:
        with self._lock:
            cur = self._db.execute("SELECT sensor_id, MAX(ts) FROM readings GROUP BY sensor_id")
            return {sid: _dt(ts) for sid, ts in cur.fetchall()}

    def latest_reading_time(self) -> datetime | None:
        with self._lock:
            row = self._db.execute("SELECT MAX(ts) FROM readings").fetchone()
        return _dt(row[0]) if row and row[0] is not None else None

    # -- assessments ----------------------------------------------------
    def add_assessment(self, a: RiskAssessment) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO assessments VALUES (?,?,?,?,?,?,?)",
                (a.assessment_id, a.zone_id, _epoch(a.as_of), a.score, a.raw_level.value,
                 a.level.value, a.model_dump_json()))

    def recent_assessments(self, zone_id: str, n: int = 10) -> list[RiskAssessment]:
        """Most recent first."""
        with self._lock:
            cur = self._db.execute(
                "SELECT body FROM assessments WHERE zone_id=? ORDER BY as_of DESC LIMIT ?", (zone_id, n))
            return [RiskAssessment.model_validate_json(b) for (b,) in cur.fetchall()]

    def latest_assessments(self) -> dict[str, RiskAssessment]:
        with self._lock:
            cur = self._db.execute(
                "SELECT a.body FROM assessments a JOIN (SELECT zone_id, MAX(as_of) m FROM assessments "
                "GROUP BY zone_id) l ON a.zone_id=l.zone_id AND a.as_of=l.m")
            out = {}
            for (b,) in cur.fetchall():
                ra = RiskAssessment.model_validate_json(b)
                out[ra.zone_id] = ra
            return out

    def assessment_history(self, zone_id: str, limit: int = 500) -> list[dict]:
        with self._lock:
            cur = self._db.execute(
                "SELECT as_of, score, raw_level, level FROM assessments WHERE zone_id=? "
                "ORDER BY as_of DESC LIMIT ?", (zone_id, limit))
            rows = cur.fetchall()
        return [{"as_of": _dt(t).isoformat(), "score": s, "raw_level": r, "level": lv} for t, s, r, lv in rows][::-1]

    # -- alerts ---------------------------------------------------------
    def save_alert(self, alert: Alert) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(alert_id) DO UPDATE SET "
                "level=excluded.level, status=excluded.status, body=excluded.body",
                (alert.alert_id, alert.kind, alert.zone_id, alert.level.value, alert.status.value,
                 _epoch(alert.created_at), alert.sensor_id, alert.model_dump_json()))

    def get_alert(self, alert_id: str) -> Alert | None:
        with self._lock:
            row = self._db.execute("SELECT body FROM alerts WHERE alert_id=?", (alert_id,)).fetchone()
        return Alert.model_validate_json(row[0]) if row else None

    def list_alerts(self, status: AlertStatus | None = None, limit: int = 100) -> list[Alert]:
        q = "SELECT body FROM alerts"
        args: tuple = ()
        if status:
            q += " WHERE status=?"
            args = (status.value,)
        q += " ORDER BY created_at DESC LIMIT ?"
        with self._lock:
            rows = self._db.execute(q, args + (limit,)).fetchall()
        return [Alert.model_validate_json(b) for (b,) in rows]

    def last_alert(self, zone_id: str, kind: str = "RISK", sensor_id: str | None = None) -> Alert | None:
        q = "SELECT body FROM alerts WHERE zone_id=? AND kind=?"
        args: tuple = (zone_id, kind)
        if sensor_id is not None:
            q += " AND sensor_id=?"
            args += (sensor_id,)
        with self._lock:
            row = self._db.execute(q + " ORDER BY created_at DESC LIMIT 1", args).fetchone()
        return Alert.model_validate_json(row[0]) if row else None

    def open_alerts(self) -> list[Alert]:
        with self._lock:
            rows = self._db.execute(
                "SELECT body FROM alerts WHERE status IN (?,?) ORDER BY created_at",
                (AlertStatus.PENDING_ACK.value, AlertStatus.ESCALATED.value)).fetchall()
        return [Alert.model_validate_json(b) for (b,) in rows]

    # -- audit ----------------------------------------------------------
    def audit(self, kind: str, actor: str, detail: dict, correlation_id: str | None = None,
              ts: datetime | None = None) -> None:
        ts = ts or datetime.now(timezone.utc)
        with self._lock:
            self._db.execute(
                "INSERT INTO audit(ts, kind, actor, correlation_id, detail) VALUES (?,?,?,?,?)",
                (_epoch(ts), kind, actor, correlation_id, json.dumps(detail, default=str)))

    def audit_log(self, limit: int = 100, kind: str | None = None) -> list[dict]:
        q = "SELECT ts, kind, actor, correlation_id, detail FROM audit"
        args: tuple = ()
        if kind:
            q += " WHERE kind=?"
            args = (kind,)
        with self._lock:
            rows = self._db.execute(q + " ORDER BY id DESC LIMIT ?", args + (limit,)).fetchall()
        return [{"ts": _dt(t).isoformat(), "kind": k, "actor": a, "correlation_id": c, "detail": json.loads(d)}
                for t, k, a, c, d in rows]
