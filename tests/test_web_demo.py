import pytest
from fastapi.testclient import TestClient

from mine_agent.api import create_app
from mine_agent.orchestrator import MineSystem

from .conftest import make_settings
from .test_api import client, login  # noqa: F401  (client: fixture reuse)


@pytest.fixture
def demo_client(tmp_path):
    system = MineSystem(make_settings(tmp_path, demo_enabled=True))
    with TestClient(create_app(system, ticker=False)) as c:
        c.system = system
        yield c
    system.memory.close()


def test_console_is_served_with_strict_csp(client):
    r = client.get("/")
    assert r.status_code == 200 and "Early-Warning Console" in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp
    assert client.get("/ui/app.js").headers["content-type"].startswith("text/javascript")
    assert client.get("/ui/app.css").status_code == 200
    assert client.get("/ui/secret.txt").status_code == 404
    assert client.get("/health").headers["content-security-policy"].startswith("default-src 'none'")


def test_public_config(client):
    cfg = client.get("/config").json()
    assert cfg["demo_enabled"] is False and "site" in cfg


def test_demo_disabled_by_default(client):
    assert client.post("/admin/demo/advance", headers=login(client, "admin"), json={"hours": 1}).status_code == 404


def test_demo_requires_admin(demo_client):
    assert demo_client.post("/admin/demo/advance", json={"hours": 1}).status_code == 401
    assert demo_client.post("/admin/demo/advance", headers=login(demo_client, "operator"), json={"hours": 1}).status_code == 403


def test_demo_walks_panel_b_to_red_and_resets(demo_client):
    admin = login(demo_client, "admin")
    r = demo_client.post("/admin/demo/advance", headers=admin, json={"hours": 72}).json()
    assert r["batches_sent"] == 72 and r["readings_accepted"] > 0
    zones = {z["zone_id"]: z["level"] for z in demo_client.get("/zones", headers=admin).json()["zones"]}
    assert zones["PANEL-B"] == "GREEN"
    demo_client.post("/admin/demo/advance", headers=admin, json={"hours": 96})
    zones = {z["zone_id"]: z["level"] for z in demo_client.get("/zones", headers=admin).json()["zones"]}
    assert zones["PANEL-B"] == "RED" and zones["PANEL-A"] == "GREEN"  # instrument faults must not evacuate
    alerts = demo_client.get("/alerts", headers=admin).json()
    assert any(a["kind"] == "RISK" and a["level"] == "RED" for a in alerts)
    assert demo_client.get("/admin/outbox", headers=admin).json()
    wiped = demo_client.post("/admin/demo/reset", headers=admin).json()["wiped"]
    assert wiped["readings"] > 0 and wiped["alerts"] > 0
    assert demo_client.get("/alerts", headers=admin).json() == []
    assert demo_client.get("/admin/demo/state", headers=admin).json()["batches_sent"] == 0


def test_sms_failover_toggle(demo_client):
    admin = login(demo_client, "admin")
    assert demo_client.post("/admin/channels/sms/down", headers=admin).json() == {"sms": "down"}
    demo_client.post("/admin/demo/advance", headers=admin, json={"hours": 168})
    vias = {d["via"] for a in demo_client.get("/alerts", headers=admin).json() for d in a["deliveries"] if d["channel"] == "sms"}
    assert vias and "sms" not in vias  # every SMS delivery failed over
    assert demo_client.post("/admin/channels/sms/sideways", headers=admin).status_code == 404


def test_replay_leaves_red_alert_pending_with_fresh_deadline(demo_client):
    admin = login(demo_client, "admin")
    demo_client.post("/admin/demo/advance", headers=admin, json={"hours": 168})
    red = next(a for a in demo_client.get("/alerts", headers=admin).json() if a["kind"] == "RISK" and a["level"] == "RED")
    assert red["status"] == "PENDING_ACK" and red["escalation_tier"] == 0
    from datetime import datetime, timezone
    assert datetime.fromisoformat(red["ack_deadline"]) > datetime.now(timezone.utc)
    ok = demo_client.post(f"/alerts/{red['alert_id']}/ack", headers=login(demo_client, "operator"), json={})
    assert ok.json()["status"] == "ACKNOWLEDGED"
