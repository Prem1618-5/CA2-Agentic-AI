"""Synthetic sensor-data generator for demonstrations and tests.

Scenario (7 days, hourly):
* PANEL-B develops accelerating subsidence from day 4 following the
  Fukuzono hyperbolic creep law (failure time ~day 7.5): settlement, crack,
  tilt, rising pore pressure and micro-seismic rate all respond.
* PANEL-A is geologically quiet, but extensometer SET-A1 has intermittent
  electrical spikes (instrument fault - must NOT trigger an evacuation).
* HAUL-ROAD extensometer SET-H1 stops reporting after hour 130 (telemetry loss).
* ~2 % of readings are randomly missing.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

import numpy as np

from .models import ReadingBatch, SensorReading, SiteConfig

ONSET_D = 4.0
FAIL_D = 7.5
K = 0.3
SPIKE_HOURS = {30, 75, 140, 158}
DROPOUT = {"SET-H1": 130}


def hyperbolic_disp(d: float) -> float:
    """Cumulative displacement (mm) of accelerating creep, v = 1 / (K (tf - t))."""
    if d <= ONSET_D:
        return 0.0
    d = min(d, FAIL_D - 0.05)
    return (1.0 / K) * math.log((FAIL_D - ONSET_D) / (FAIL_D - d))


def generate_scenario(site: SiteConfig, end: datetime, hours: int = 168, seed: int = 42,
                      gateway_id: str = "GW-01", missing_rate: float = 0.02) -> list[ReadingBatch]:
    rng = np.random.default_rng(seed)
    start = end - timedelta(hours=hours - 1)
    batches = []
    for h in range(hours):
        ts = start + timedelta(hours=h)
        d = h / 24.0
        d_on = max(0.0, d - ONSET_D)
        hyp = hyperbolic_disp(d)
        readings = []
        for s in site.sensors:
            if s.sensor_id in DROPOUT and h >= DROPOUT[s.sensor_id]:
                continue
            if rng.random() < missing_rate:
                continue
            sid = s.sensor_id
            creep = 0.05 * d
            if sid.startswith("SET"):
                v = 10.0 + creep + rng.normal(0, 0.2)
                if sid == "SET-B1":
                    v += hyp
                elif sid == "SET-B2":
                    v += 0.6 * hyp
                elif sid == "SET-A1" and h in SPIKE_HOURS:
                    v += 60.0
            elif sid == "CRK-B1":
                v = 2.0 + 0.35 * hyp + rng.normal(0, 0.05)
            elif sid == "TLT-B1":
                v = 0.5 + 0.12 * hyp + rng.normal(0, 0.02)
            elif sid.startswith("PZ"):
                base = 250.0 if sid == "PZ-B1" else 180.0
                v = base + rng.normal(0, 1.0) + (10.0 * d_on ** 1.5 if sid == "PZ-B1" else 0.0)
            elif sid.startswith("MS"):
                lam = 1.0 + (5.0 * d_on ** 1.3 if sid == "MS-B1" else 0.0)
                v = float(rng.poisson(lam))
            else:
                v = rng.normal(0, 0.1)
            readings.append(SensorReading(sensor_id=sid, ts=ts, value=round(float(v), 4)))
        if readings:
            batches.append(ReadingBatch(gateway_id=gateway_id, readings=readings))
    return batches
