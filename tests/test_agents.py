import asyncio
from datetime import timedelta

import pytest

from mine_agent.models import (AlertStatus, ReadingBatch, RiskLevel, SensorAnalysis, SensorHealth, SensorReading,
                               SensorType)
from mine_agent.orchestrator import MineSystem
from mine_agent.simulator import FAIL_D, generate_scenario

from .conftest import make_settings, replay, scenario_end


def run(c):
    return asyncio.run(c)


def sa(sid, typ, zone, sev, value=1.0, health=SensorHealth.OK, accel=0.0, forecast=None, lat=23.745, lon=86.416):
    return SensorAnalysis(sensor_id=sid, type=typ, zone_id=zone, lat=lat, lon=lon, health=health, n_points=50,
                          metric_value=value, acceleration=accel, severity=sev, forecast_hours=forecast)


# ---------------------------------------------------------------- end-to-end
def _levels(sysm, zone):
    return [h["level"] for h in sysm.memory.assessment_history(zone, 1000)]


def test_panel_b_escalates_in_order_and_before_failure(scenario_result):
    sysm, batches = scenario_result
    levels = _levels(sysm, "PANEL-B")
    firsts = {lv: levels.index(lv) for lv in ("YELLOW", "ORANGE", "RED")}
    assert firsts["YELLOW"] < firsts["ORANGE"] < firsts["RED"]
    lead_time_h = FAIL_D * 24 - firsts["RED"]
    assert lead_time_h >= 24, f"RED issued only {lead_time_h} h before failure"


def test_faulty_sensor_does_not_cause_false_alarm(scenario_result):
    sysm, _ = scenario_result
    assert set(_levels(sysm, "PANEL-A")) == {"GREEN"}
    maint = [a for a in sysm.memory.list_alerts(limit=500) if a.kind == "MAINTENANCE"]
    assert any(a.sensor_id == "SET-A1" for a in maint)
    assert any(a.sensor_id == "SET-H1" and "STALE" in a.message for a in maint)


def test_red_alert_content_delivery_and_escalation(scenario_result):
    sysm, _ = scenario_result
    red = [a for a in sysm.memory.list_alerts(limit=500) if a.kind == "RISK" and a.level is RiskLevel.RED]
    assert len(red) == 1, "same-level alerts must be de-duplicated"
    red = red[0]
    assert any(c.startswith("TARP_SUBSIDENCE §Level 3") for c in red.citations)
    assert any("Evacuate" in a for a in red.actions)
    assert {"siren", "radio", "sms"} <= {d.channel for d in red.deliveries}
    assert all(d.ok for d in red.deliveries)
    assert red.status is AlertStatus.ESCALATED and red.escalation_tier == 2  # nobody acknowledged
    assert "[RED] PANEL-B" in red.message
    ra = sysm.memory.latest_assessments()["PANEL-B"]
    assert "RAIL-1" in {a["asset_id"] for a in ra.exposed_assets}
    earlier = [a for a in sysm.memory.list_alerts(limit=500) if a.kind == "RISK" and a.level is not RiskLevel.RED]
    assert earlier and all(a.status is AlertStatus.SUPERSEDED for a in earlier)


def test_pipeline_had_no_dead_letters_and_used_tools(scenario_result):
    sysm, _ = scenario_result
    assert not sysm.bus.dead_letters
    for tool in ("ts_clean", "ts_kinematics", "ts_inverse_velocity", "ts_cusum", "geo_cluster", "geo_assets_within"):
        assert sysm.metrics.counter_value("tool_calls_total", tool=tool, outcome="ok") > 0, tool
    assert sysm.memory.audit_log(5, kind="event:risk.assessed")


# --------------------------------------------------------------- validation
def test_ingest_validation_and_idempotency(system):
    now = scenario_end()
    batch = ReadingBatch(gateway_id="GW-01", readings=[
        SensorReading(sensor_id="SET-B1", ts=now, value=10.0),
        SensorReading(sensor_id="SET-ZZ", ts=now, value=10.0),                       # unknown
        SensorReading(sensor_id="PZ-B1", ts=now, value=-5.0),                        # outside range
        SensorReading(sensor_id="SET-B2", ts=now + timedelta(hours=2), value=10.0),  # future
    ])

    async def go():
        await system.start()
        r1 = await system.ingest(batch, "t", now=now)
        r2 = await system.ingest(batch, "t", now=now)
        await system.bus.drain()
        await system.stop()
        return r1, r2

    r1, r2 = run(go())
    assert r1.accepted == 1 and [x.reason.split()[0] for x in r1.rejected] == ["unknown", "value", "timestamp"]
    assert r2.accepted == 0 and r2.duplicates == 1


def test_naive_timestamp_rejected():
    from datetime import datetime
    with pytest.raises(ValueError):
        SensorReading(sensor_id="SET-B1", ts=datetime(2026, 1, 1), value=1)


# --------------------------------------------------------------- risk rules
def test_single_instrument_is_capped_at_yellow(system):
    ra = run(system.risk_agent.assess_zone("PANEL-B", [
        sa("SET-B1", SensorType.SETTLEMENT, "PANEL-B", 3, value=9.0, accel=5.0, forecast=10),
        sa("SET-B2", SensorType.SETTLEMENT, "PANEL-B", 0, value=0.1)], [], scenario_end()))
    assert ra.raw_level is RiskLevel.YELLOW
    assert any(f.startswith("UNCORROBORATED") for f in ra.flags)


def test_corroborated_accelerating_movement_is_red(system):
    ra = run(system.risk_agent.assess_zone("PANEL-B", [
        sa("SET-B1", SensorType.SETTLEMENT, "PANEL-B", 2, value=4.0, accel=3.0, forecast=30),
        sa("CRK-B1", SensorType.CRACK, "PANEL-B", 1, value=0.7, accel=0.5)], [], scenario_end()))
    assert ra.level is RiskLevel.RED and ra.exposed_assets


def test_suspect_sensor_is_ignored(system):
    ra = run(system.risk_agent.assess_zone("PANEL-A", [
        sa("SET-A1", SensorType.SETTLEMENT, "PANEL-A", 3, value=50, health=SensorHealth.SUSPECT),
        sa("SET-A2", SensorType.SETTLEMENT, "PANEL-A", 0, value=0.0)], [], scenario_end()))
    assert ra.level is RiskLevel.GREEN and "SET-A1 SUSPECT" in ra.flags


def test_hysteresis_de_escalates_slowly(system):
    t0 = scenario_end()
    red = [sa("SET-B1", SensorType.SETTLEMENT, "PANEL-B", 3, value=7, accel=2, forecast=20),
           sa("CRK-B1", SensorType.CRACK, "PANEL-B", 2, value=2, accel=1)]
    calm = [sa("SET-B1", SensorType.SETTLEMENT, "PANEL-B", 0, value=0.1),
            sa("CRK-B1", SensorType.CRACK, "PANEL-B", 0, value=0.0)]
    seq = []
    for i, analyses in enumerate([red] + [calm] * 4):
        ra = run(system.risk_agent.assess_zone("PANEL-B", analyses, [], t0 + timedelta(hours=i)))
        system.memory.add_assessment(ra)
        seq.append(ra.level.value)
    assert seq == ["RED", "RED", "RED", "ORANGE", "YELLOW"]


# ---------------------------------------------------------- failure recovery
def test_tool_failure_degrades_gracefully(system, monkeypatch):
    tool = system.tools.get("ts_kinematics")

    def broken(_):
        raise RuntimeError("numerical library crashed")

    monkeypatch.setattr(tool, "func", broken)
    batches = generate_scenario(system.site, scenario_end(), hours=24)
    run(replay(system, batches, tick=False))
    latest = system.memory.latest_assessments()
    assert set(latest) == {"PANEL-A", "PANEL-B", "HAUL-ROAD"}  # pipeline kept running
    assert system.metrics.counter_total("analysis_failures_total") > 0
    assert not system.bus.dead_letters


def test_crash_recovery_resumes_escalation(tmp_path):
    settings = make_settings(tmp_path)
    s1 = MineSystem(settings)
    t0 = scenario_end()
    ra = run(s1.risk_agent.assess_zone("PANEL-B", [
        sa("SET-B1", SensorType.SETTLEMENT, "PANEL-B", 3, value=7, accel=2, forecast=20),
        sa("CRK-B1", SensorType.CRACK, "PANEL-B", 2, value=2, accel=1)], [], t0))
    alert = run(s1.alert_agent.compose_risk_alert(ra, "Panel B"))
    s1.memory.save_alert(alert)
    s1.memory.close()  # "crash"

    s2 = MineSystem(settings)  # restart with the same database
    run(s2.start())
    assert s2.metrics.gauges[("open_alerts_recovered", ())] == 1
    escalated = run(s2.alert_agent.check_escalations(t0 + timedelta(hours=1)))
    run(s2.stop())
    assert escalated == [alert.alert_id]
    assert s2.memory.get_alert(alert.alert_id).status is AlertStatus.ESCALATED


def test_acknowledgement_stops_escalation(system):
    t0 = scenario_end()
    ra = run(system.risk_agent.assess_zone("PANEL-B", [
        sa("SET-B1", SensorType.SETTLEMENT, "PANEL-B", 3, value=7, accel=2, forecast=20),
        sa("CRK-B1", SensorType.CRACK, "PANEL-B", 2, value=2, accel=1)], [], t0))
    alert = run(system.alert_agent.compose_risk_alert(ra, "Panel B"))
    system.memory.save_alert(alert)
    system.alert_agent.acknowledge(alert.alert_id, "operator", "evacuation started")
    assert run(system.alert_agent.check_escalations(t0 + timedelta(hours=2))) == []
    assert system.memory.audit_log(1, kind="alert.ack")[0]["actor"] == "operator"
