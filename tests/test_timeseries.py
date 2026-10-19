import math

import numpy as np
import pytest
from pydantic import ValidationError

from mine_agent.simulator import FAIL_D, hyperbolic_disp
from mine_agent.tools import timeseries as ts


def test_kinematics_linear_velocity():
    t = list(np.arange(0, 2, 1 / 24))
    y = [10 + 2.5 * x for x in t]
    out = ts.kinematics(ts.KinematicsInput(t_days=t, values=y, window_days=1.0))
    assert out["velocity"] == pytest.approx(2.5, rel=1e-6)
    assert out["acceleration"] == pytest.approx(0.0, abs=1e-6)
    assert out["r2"] == pytest.approx(1.0)


def test_kinematics_detects_acceleration():
    t = list(np.arange(0, 2, 1 / 24))
    y = [x ** 2 for x in t]  # v = 2t, a = 2
    out = ts.kinematics(ts.KinematicsInput(t_days=t, values=y, window_days=1.0))
    assert out["acceleration"] == pytest.approx(2.0, rel=0.05)


def test_hampel_removes_spikes_but_keeps_trend():
    rng = np.random.default_rng(0)
    t = list(np.arange(0, 3, 1 / 24))
    y = [5 * x + rng.normal(0, 0.1) for x in t]
    y[20] += 50
    y[50] -= 40
    out = ts.clean_series(ts.CleanInput(t_days=t, values=y, noise_floor=0.3))
    assert out["n_outliers"] == 2
    assert len(out["values"]) == len(y) - 2


def test_step_change_is_not_treated_as_spike():
    t = list(np.arange(0, 2, 1 / 24))
    y = [0.0 if x < 1 else 20.0 for x in t]  # a real, persistent step
    out = ts.clean_series(ts.CleanInput(t_days=t, values=y, noise_floor=0.3))
    assert out["n_outliers"] == 0


def test_clean_reports_duplicates_and_gaps():
    out = ts.clean_series(ts.CleanInput(t_days=[0, 0.1, 0.1, 0.2, 1.0, 1.1, 1.2],
                                        values=[1, 1, 1, 1, 1, 1, 1]))
    assert out["n_duplicates"] == 1
    assert out["gaps"] == [[0.2, 1.0]]


def test_inverse_velocity_forecasts_failure_time():
    t = np.arange(4.0, 7.0, 1 / 24)
    y = [hyperbolic_disp(x) for x in t]
    out = ts.inverse_velocity(ts.InverseVelocityInput(t_days=list(t - t[-1]), values=y))
    assert out["accelerating"]
    true_hours = (FAIL_D - t[-1]) * 24
    assert out["forecast_hours"] == pytest.approx(true_hours, abs=6)


def test_inverse_velocity_not_triggered_by_steady_creep():
    t = list(np.arange(0, 3, 1 / 24))
    out = ts.inverse_velocity(ts.InverseVelocityInput(t_days=t, values=[2 * x for x in t]))
    assert not out["accelerating"] and out["forecast_hours"] is None


def test_cusum_detects_upward_shift():
    vals = [10.0] * 40 + [16.0] * 20
    out = ts.cusum(ts.CusumInput(values=vals, noise_floor=1.0))
    assert out["change"] and out["direction"] == "up" and out["index"] >= 40


@pytest.mark.parametrize("bad", [
    {"t_days": [0, 1, 2], "values": [1, 2]},                 # length mismatch
    {"t_days": [0, 1, math.nan], "values": [1, 2, 3]},       # NaN
    {"t_days": [0, 1], "values": [1, 2]},                    # too short
    {"t_days": [0, 1, 2], "values": [1, 2, 3], "x": 1},      # unknown field
])
def test_series_input_validation(bad):
    with pytest.raises(ValidationError):
        ts.SeriesInput(**bad)
