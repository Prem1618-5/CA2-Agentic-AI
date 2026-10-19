"""Time-series analysis tools for geotechnical sensor streams.

* `ts_clean`      - sort, de-duplicate, Hampel-filter spikes, report data gaps
* `ts_kinematics` - velocity (units/day) and acceleration (units/day^2)
* `ts_inverse_velocity` - Fukuzono inverse-velocity time-to-failure forecast
* `ts_cusum`      - CUSUM change-point (regime shift) detection

All functions are pure and numpy based so they are deterministic and testable.
"""
from __future__ import annotations

import math

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_POINTS = 20_000


class SeriesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    t_days: list[float] = Field(min_length=3, max_length=MAX_POINTS,
                                description="Sample times in days (any origin), same length as values")
    values: list[float] = Field(min_length=3, max_length=MAX_POINTS, description="Sensor values")

    @model_validator(mode="after")
    def _check(self):
        if len(self.t_days) != len(self.values):
            raise ValueError("t_days and values must have the same length")
        if not all(math.isfinite(x) for x in self.t_days + self.values):
            raise ValueError("series contains NaN/inf")
        return self


class CleanInput(SeriesInput):
    z_thresh: float = Field(6.0, gt=1.0, le=50.0, description="Hampel threshold in robust sigmas")
    noise_floor: float = Field(0.1, gt=0, description="Minimum robust scale (sensor resolution)")
    half_window: int = Field(3, ge=1, le=25)
    gap_days: float = Field(0.25, gt=0, description="Spacing that counts as a data gap")


class KinematicsInput(SeriesInput):
    window_days: float = Field(1.0, gt=0, le=30)


class InverseVelocityInput(SeriesInput):
    window_days: float = Field(0.5, gt=0, le=10, description="Velocity estimation window")
    step_days: float = Field(0.125, gt=0, le=5)
    lookback_days: float = Field(1.5, gt=0, le=30)
    min_points: int = Field(5, ge=3, le=200)
    min_velocity: float = Field(0.05, gt=0, description="Ignore velocities below this (noise)")
    min_r2: float = Field(0.6, ge=0, le=1)


class CusumInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    values: list[float] = Field(min_length=8, max_length=MAX_POINTS)
    baseline_fraction: float = Field(0.5, gt=0.1, lt=0.9)
    k: float = Field(0.5, ge=0, description="Allowed drift in sigmas")
    h: float = Field(8.0, gt=0, description="Decision threshold in sigmas")
    noise_floor: float = Field(0.1, gt=0)


def _linfit(t: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    """Least-squares line. Returns (slope, intercept, r2)."""
    if len(t) < 2 or np.ptp(t) == 0:
        return 0.0, float(y.mean()) if len(y) else 0.0, 0.0
    slope, intercept = np.polyfit(t, y, 1)
    pred = slope * t + intercept
    ss_res = float(((y - pred) ** 2).sum())
    ss_tot = float(((y - y.mean()) ** 2).sum())
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0
    return float(slope), float(intercept), r2


def clean_series(p: CleanInput) -> dict:
    t = np.asarray(p.t_days, dtype=float)
    y = np.asarray(p.values, dtype=float)
    order = np.argsort(t, kind="stable")
    t, y = t[order], y[order]
    keep = np.concatenate([[True], np.diff(t) > 0])  # drop duplicate timestamps
    duplicates = int((~keep).sum())
    t, y = t[keep], y[keep]

    n = len(y)
    outlier = np.zeros(n, dtype=bool)
    h = p.half_window
    for i in range(n):
        lo, hi = max(0, i - h), min(n, i + h + 1)
        win = y[lo:hi]
        med = np.median(win)
        mad = np.median(np.abs(win - med))
        scale = max(1.4826 * mad, p.noise_floor)
        if abs(y[i] - med) > p.z_thresh * scale:
            outlier[i] = True

    gaps = []
    if n > 1:
        d = np.diff(t)
        for i in np.nonzero(d > p.gap_days)[0]:
            gaps.append([float(t[i]), float(t[i + 1])])

    return {
        "t_days": t[~outlier].tolist(),
        "values": y[~outlier].tolist(),
        "outlier_t_days": t[outlier].tolist(),
        "n_outliers": int(outlier.sum()),
        "n_duplicates": duplicates,
        "gaps": gaps,
    }


def kinematics(p: KinematicsInput) -> dict:
    """Velocity = linear slope over the last window; acceleration = change of
    that slope relative to the preceding window (robust to sensor noise)."""
    t = np.asarray(p.t_days, dtype=float)
    y = np.asarray(p.values, dtype=float)
    t_end = t.max()
    cur = t >= t_end - p.window_days
    prev = (t >= t_end - 2 * p.window_days) & (t < t_end - p.window_days)
    if cur.sum() < 3:
        return {"velocity": None, "acceleration": None, "r2": 0.0, "n": int(cur.sum())}
    v, _, r2 = _linfit(t[cur], y[cur])
    accel = None
    if prev.sum() >= 3:
        v_prev, _, _ = _linfit(t[prev], y[prev])
        accel = (v - v_prev) / p.window_days
    return {"velocity": v, "acceleration": accel, "r2": r2, "n": int(cur.sum())}


def inverse_velocity(p: InverseVelocityInput) -> dict:
    """Fukuzono (1985) inverse-velocity method.

    For accelerating creep, 1/v decreases ~linearly with time; extrapolating the
    trend to 1/v = 0 estimates the time of failure. Velocities are estimated over
    sliding windows and time-stamped at the window midpoint.
    """
    t = np.asarray(p.t_days, dtype=float)
    y = np.asarray(p.values, dtype=float)
    t_end = t.max()
    ends = np.arange(t_end, t_end - p.lookback_days - 1e-9, -p.step_days)[::-1]
    mids, inv = [], []
    for e in ends:
        m = (t >= e - p.window_days) & (t <= e)
        if m.sum() < 3:
            continue
        v, _, _ = _linfit(t[m], y[m])
        if v > p.min_velocity:
            mids.append(e - p.window_days / 2)
            inv.append(1.0 / v)
    result = {"accelerating": False, "forecast_hours": None, "r2": 0.0, "n": len(inv)}
    if len(inv) < p.min_points:
        return result
    slope, intercept, r2 = _linfit(np.asarray(mids), np.asarray(inv))
    result["r2"] = r2
    if slope >= 0 or r2 < p.min_r2:
        return result
    t_fail = -intercept / slope
    result["accelerating"] = True
    result["forecast_hours"] = max(0.0, (t_fail - t_end) * 24.0)
    return result


def cusum(p: CusumInput) -> dict:
    y = np.asarray(p.values, dtype=float)
    nb = max(4, int(len(y) * p.baseline_fraction))
    base = y[:nb]
    mu = float(base.mean())
    sigma = max(float(base.std(ddof=1)), p.noise_floor)
    z = (y - mu) / sigma
    s_hi = s_lo = 0.0
    for i in range(nb, len(z)):
        s_hi = max(0.0, s_hi + z[i] - p.k)
        s_lo = max(0.0, s_lo - z[i] - p.k)
        if s_hi > p.h:
            return {"change": True, "index": i, "direction": "up", "baseline_mean": mu, "baseline_sigma": sigma}
        if s_lo > p.h:
            return {"change": True, "index": i, "direction": "down", "baseline_mean": mu, "baseline_sigma": sigma}
    return {"change": False, "index": None, "direction": None, "baseline_mean": mu, "baseline_sigma": sigma}
