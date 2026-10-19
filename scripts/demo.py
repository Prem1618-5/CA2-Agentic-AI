"""End-to-end demonstration of the Mine-Subsidence Early-Warning Agent.

    python scripts/demo.py            # full demo, writes demo_output/
    python scripts/demo.py --quick    # skips the API/security section

Sections
  1. Event-driven multi-agent run over a 7-day synthetic scenario
  2. Alert produced with RAG citations and multi-channel delivery
  3. Failure recovery: SMS outage fail-over, tool crash -> DLQ -> replay, restart recovery
  4. Security: JWT + RBAC, HMAC-signed ingestion, replay rejection
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mine_agent.config import Settings  # noqa: E402
from mine_agent.events import Event  # noqa: E402
from mine_agent.models import RiskLevel  # noqa: E402
from mine_agent.orchestrator import MineSystem  # noqa: E402
from mine_agent.simulator import FAIL_D, generate_scenario  # noqa: E402

OUT = ROOT / "demo_output"
COLORS = {"GREEN": "#2e7d32", "YELLOW": "#f9a825", "ORANGE": "#ef6c00", "RED": "#c62828"}


def banner(title: str) -> None:
    print("\n" + "=" * 78 + f"\n {title}\n" + "=" * 78)


async def run_scenario(system: MineSystem, batches) -> list[dict]:
    await system.start()
    t_first = batches[0].readings[0].ts
    timeline, prev = [], {}
    for b in batches:
        ts = max(r.ts for r in b.readings)
        await system.ingest(b, "demo-gateway", now=ts + timedelta(minutes=1))
        await system.tick(ts)
        await system.bus.drain()
        hour = int((ts - t_first).total_seconds() // 3600)
        for zone, a in system.memory.latest_assessments().items():
            timeline.append({"hour": hour, "zone": zone, "score": a.score, "level": a.level.value})
            if prev.get(zone) != a.level:
                if zone in prev:
                    print(f"  t+{hour:3d} h  {zone:9s} {prev[zone].value:>6} -> {a.level.value:<6} "
                          f"score {a.score:5.1f}  conf {a.confidence:.2f}  | {'; '.join(a.reasons[:3])}")
                prev[zone] = a.level
    await system.stop()
    return timeline


def write_svg(timeline: list[dict], path: Path, fail_hour: float) -> None:
    w, h, pad = 900, 320, 50
    hours = int(max(max(t["hour"] for t in timeline), fail_hour)) or 1
    x = lambda hr: pad + (w - 2 * pad) * hr / hours  # noqa: E731
    y = lambda s: h - pad - (h - 2 * pad) * s / 100  # noqa: E731
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" font-family="sans-serif" font-size="12">',
             '<rect width="100%" height="100%" fill="#fff"/>']
    for lo, hi, lv in ((0, 25, "GREEN"), (25, 50, "YELLOW"), (50, 75, "ORANGE"), (75, 100, "RED")):
        parts.append(f'<rect x="{pad}" y="{y(hi)}" width="{w - 2 * pad}" height="{y(lo) - y(hi)}" '
                     f'fill="{COLORS[lv]}" opacity="0.08"/>')
        parts.append(f'<text x="{w - pad + 4}" y="{(y(lo) + y(hi)) / 2 + 4}" fill="{COLORS[lv]}">{lv}</text>')
    styles = {"PANEL-B": ("#c62828", 2.5), "PANEL-A": ("#1565c0", 1.5), "HAUL-ROAD": ("#6d4c41", 1.5)}
    for i, (zone, (col, sw)) in enumerate(styles.items()):
        pts = " ".join(f"{x(t['hour']):.1f},{y(t['score']):.1f}" for t in timeline if t["zone"] == zone)
        parts.append(f'<polyline fill="none" stroke="{col}" stroke-width="{sw}" points="{pts}"/>')
        parts.append(f'<text x="{pad + 10 + i * 110}" y="{pad - 18}" fill="{col}">&#9632; {zone}</text>')
    fx = x(fail_hour)
    parts.append(f'<line x1="{fx}" y1="{pad}" x2="{fx}" y2="{h - pad}" stroke="#000" stroke-dasharray="4 3"/>')
    parts.append(f'<text x="{fx - 4}" y="{pad + 12}" text-anchor="end">simulated failure t+{fail_hour:.0f} h &#8594;</text>')
    parts.append(f'<line x1="{pad}" y1="{h - pad}" x2="{w - pad}" y2="{h - pad}" stroke="#333"/>')
    parts.append(f'<line x1="{pad}" y1="{pad}" x2="{pad}" y2="{h - pad}" stroke="#333"/>')
    for hr in range(0, hours + 1, 24):
        parts.append(f'<text x="{x(hr)}" y="{h - pad + 16}" text-anchor="middle">{hr} h</text>')
    for s in (0, 25, 50, 75, 100):
        parts.append(f'<text x="{pad - 6}" y="{y(s) + 4}" text-anchor="end">{s}</text>')
    parts.append(f'<text x="{w / 2}" y="{h - 10}" text-anchor="middle">hours since start of record (zone risk score)</text>')
    parts.append("</svg>")
    path.write_text("\n".join(parts), encoding="utf-8")


async def failure_recovery_demo(tmpdir: Path) -> None:
    banner("3. FAILURE RECOVERY")
    settings = Settings.from_env(db_path=str(tmpdir / "recovery.db"), llm_enabled=False)
    system = MineSystem(settings)
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

    # (a) SMS gateway outage -> retries -> circuit breaker opens -> voice-call fallback
    system.dispatcher.channels["sms"].forced_down = True
    d = await system.dispatcher.deliver("sms", "mine_manager", "test RED alert")
    print(f"  (a) SMS down: delivered={d.ok} via={d.via} after {d.attempts} attempts; "
          f"sms breaker={system.dispatcher.breakers['sms'].state.value}")
    system.dispatcher.channels["sms"].forced_down = False

    # (b) a crashing agent handler -> bus retries -> dead-letter queue -> replay after fix
    original = system.risk_agent.on_analysis
    state = {"broken": True}

    async def flaky(event: Event):
        if state["broken"]:
            raise RuntimeError("risk model service unavailable")
        await original(event)

    system.bus._subs["analysis.completed"][0].handler = flaky
    await system.start()
    for b in generate_scenario(system.site, end, hours=12):
        await system.ingest(b, "demo", now=max(r.ts for r in b.readings) + timedelta(minutes=1))
    await system.bus.drain()
    print(f"  (b) handler crashed: {len(system.bus.dead_letters)} events parked in the DLQ, "
          f"retries={system.metrics.counter_total('handler_retries_total'):.0f}")
    state["broken"] = False
    res = await system.bus.replay_dead_letters()
    await system.bus.drain()
    print(f"      after fix, replay -> {res}; zones assessed: {sorted(system.memory.latest_assessments())}")
    await system.stop()

    # (c) restart: un-acknowledged alerts are reloaded from temporal memory and keep escalating
    from mine_agent.models import SensorAnalysis, SensorHealth, SensorType
    mk = lambda sid, typ, sev: SensorAnalysis(sensor_id=sid, type=typ, zone_id="PANEL-B", lat=23.745, lon=86.416,  # noqa: E731
                                              health=SensorHealth.OK, metric_value=5, acceleration=2, severity=sev)
    ra = await system.risk_agent.assess_zone("PANEL-B", [mk("SET-B1", SensorType.SETTLEMENT, 3),
                                                         mk("CRK-B1", SensorType.CRACK, 2)], [], end)
    alert = await system.alert_agent.compose_risk_alert(ra, "Panel B")
    system.memory.save_alert(alert)
    system.memory.close()
    restarted = MineSystem(settings)
    await restarted.start()
    esc = await restarted.alert_agent.check_escalations(end + timedelta(hours=1))
    await restarted.stop()
    print(f"  (c) process restarted: recovered {len(restarted.memory.open_alerts())} open alert(s); "
          f"escalated {esc} to tier {restarted.memory.get_alert(alert.alert_id).escalation_tier}")
    restarted.memory.close()


def security_demo(tmpdir: Path) -> None:
    banner("4. AUTHENTICATION & SECURE INGESTION")
    from fastapi.testclient import TestClient

    from mine_agent.api import create_app
    from mine_agent.security import sign_payload

    system = MineSystem(Settings.from_env(db_path=str(tmpdir / "api.db"), llm_enabled=False))
    with TestClient(create_app(system, ticker=False)) as c:
        print(f"  GET /zones without token            -> {c.get('/zones').status_code}")
        tok = c.post("/auth/token", json={"username": "viewer", "password": "viewer-demo-pass"}).json()["access_token"]
        hv = {"Authorization": f"Bearer {tok}"}
        print(f"  GET /zones as viewer                -> {c.get('/zones', headers=hv).status_code}")
        print(f"  GET /metrics as viewer (admin only) -> {c.get('/metrics', headers=hv).status_code}")
        batch = generate_scenario(system.site, datetime.now(timezone.utc), hours=1)[0]
        raw = batch.model_dump_json().encode()
        ts = str(int(time.time()))
        hdr = {"Content-Type": "application/json", "X-Gateway-Id": "GW-01", "X-Timestamp": ts,
               "X-Signature": sign_payload(system.settings.device_keys["GW-01"], ts, raw)}
        r = c.post("/ingest", content=raw, headers=hdr)
        print(f"  POST /ingest HMAC-signed            -> {r.status_code} accepted={r.json()['accepted']}")
        print(f"  POST /ingest same request replayed  -> {c.post('/ingest', content=raw, headers=hdr).status_code}")
        tampered = raw.replace(b'"GW-01"', b'"GW-02"')
        print(f"  POST /ingest tampered body          -> {c.post('/ingest', content=tampered, headers=hdr).status_code}")
    system.memory.close()


async def main(quick: bool) -> None:
    OUT.mkdir(exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="mine-demo-"))
    settings = Settings.from_env(db_path=str(tmpdir / "demo.db"))
    system = MineSystem(settings)
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    batches = generate_scenario(system.site, end)

    banner("1. EVENT-DRIVEN MULTI-AGENT RUN (7 days of hourly data, 12 instruments)")
    print("  Pipeline: gateway -> sensor.batch.ingested -> SensorAnalysisAgent -> analysis.completed ->")
    print("            RiskAssessmentAgent -> risk.assessed -> AlertCoordinatorAgent -> alert.dispatched")
    print(f"  LLM narration: {'Claude (' + settings.llm_model + ')' if system.narrator.enabled else 'disabled -> deterministic templates'}")
    t0 = time.perf_counter()
    timeline = await run_scenario(system, batches)
    print(f"  processed {len(batches)} batches in {time.perf_counter() - t0:.1f} s; "
          f"validated tool calls: {system.metrics.counter_total('tool_calls_total'):.0f}")

    red_hour = next((t["hour"] for t in timeline if t["zone"] == "PANEL-B" and t["level"] == "RED"), None)
    fail_hour = FAIL_D * 24
    if red_hour is not None:
        print(f"  >>> RED issued at t+{red_hour} h, {fail_hour - red_hour:.0f} h before the simulated collapse "
              f"(t+{fail_hour:.0f} h)")
    print(f"  PANEL-A (faulty SET-A1 spikes) max level: "
          f"{max((t['level'] for t in timeline if t['zone'] == 'PANEL-A'), key=lambda lv: RiskLevel(lv).rank)}")

    banner("2. ALERTS (RAG-grounded actions, multi-channel delivery, acknowledgement tracking)")
    alerts = list(reversed(system.memory.list_alerts(limit=500)))
    for a in alerts:
        print(f"  {a.created_at:%m-%d %H:%M} {a.kind:11s} {a.zone_id:9s} {a.level.value:6s} {a.status.value:11s} "
              f"{(a.sensor_id or ''):7s} deliveries={len(a.deliveries):2d} src={a.message_source}")
    red = next((a for a in alerts if a.kind == "RISK" and a.level is RiskLevel.RED), None)
    if red:
        print("\n  RED alert message:\n    " + red.message)
        print("  Citations: " + "; ".join(red.citations))
        print("  Channels used: " + ", ".join(sorted({d.via for d in red.deliveries})))

    (OUT / "timeline.json").write_text(json.dumps(timeline, indent=1))
    (OUT / "alerts.json").write_text(json.dumps([a.model_dump(mode="json") for a in alerts], indent=1))
    (OUT / "metrics.prom").write_text(system.metrics.render_prometheus())
    write_svg(timeline, OUT / "risk_timeline.svg", fail_hour)
    print(f"\n  wrote {OUT.relative_to(ROOT)}/timeline.json, alerts.json, metrics.prom, risk_timeline.svg")
    system.memory.close()

    await failure_recovery_demo(tmpdir)
    if not quick:
        security_demo(tmpdir)
    banner("DONE")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    asyncio.run(main(ap.parse_args().quick))
