import json
import time

import pytest
from fastapi.testclient import TestClient

from mine_agent.api import create_app
from mine_agent.orchestrator import MineSystem
from mine_agent.security import sign_payload
from mine_agent.simulator import generate_scenario

from .conftest import make_settings, scenario_end


@pytest.fixture
def client(tmp_path):
    system = MineSystem(make_settings(tmp_path))
    with TestClient(create_app(system, ticker=False)) as c:
        c.system = system
        yield c
    system.memory.close()


def login(c, user):
    r = c.post("/auth/token", json={"username": user, "password": f"{user}-demo-pass"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def signed(c, body: dict, gateway="GW-01", key=None, ts=None):
    raw = json.dumps(body).encode()
    ts = ts or str(int(time.time()))
    key = key or c.system.settings.device_keys[gateway]
    return c.post("/ingest", content=raw, headers={"Content-Type": "application/json", "X-Gateway-Id": gateway,
                                                   "X-Timestamp": ts, "X-Signature": sign_payload(key, ts, raw)})


def batch_json(n_hours=30):
    batches = generate_scenario(_site(), scenario_end(), hours=n_hours)
    return [json.loads(b.model_dump_json()) for b in batches]


def _site():
    from mine_agent.config import Settings
    from mine_agent.orchestrator import load_site
    return load_site(Settings().site_config_path)


def test_health_ready_and_security_headers(client):
    r = client.get("/health")
    assert r.json() == {"status": "ok"}
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["X-Frame-Options"] == "DENY"
    assert client.get("/ready").json()["ready"] is True


def test_auth_required_and_rbac(client):
    assert client.get("/zones").status_code == 401
    assert client.get("/zones", headers={"Authorization": "Bearer junk"}).status_code == 401
    viewer = login(client, "viewer")
    assert client.get("/zones", headers=viewer).status_code == 200
    assert client.get("/metrics", headers=viewer).status_code == 403
    assert client.post("/alerts/x/ack", json={}, headers=viewer).status_code == 403
    assert client.post("/auth/token", json={"username": "admin", "password": "bad"}).status_code == 401


def test_logout_revokes_token(client):
    h = login(client, "operator")
    assert client.post("/auth/logout", headers=h).status_code == 200
    assert client.get("/zones", headers=h).status_code == 401


def test_signed_ingest_event_driven_pipeline_and_ack(client):
    payloads = batch_json(36)
    for p in payloads:
        r = signed(client, p)
        assert r.status_code == 202, r.text
    client.portal.call(client.system.bus.drain)  # wait for the async agents
    viewer = login(client, "viewer")
    zones = client.get("/zones", headers=viewer).json()["zones"]
    assert {z["zone_id"] for z in zones} == {"PANEL-A", "PANEL-B", "HAUL-ROAD"}
    assert all(z["level"] != "UNKNOWN" for z in zones)
    hist = client.get("/zones/PANEL-B/history", headers=viewer).json()["history"]
    assert len(hist) == len(payloads)
    alerts = client.get("/alerts", headers=viewer).json()
    assert alerts, "the faulty SET-A1 spike should at least open a maintenance ticket"
    op = login(client, "operator")
    r = client.post(f"/alerts/{alerts[0]['alert_id']}/ack", json={"note": "checked"}, headers=op)
    assert r.status_code == 200 and r.json()["status"] == "ACKNOWLEDGED"


def test_ingest_rejects_bad_signature_replay_and_spoofed_gateway(client):
    p = batch_json(1)[0]
    raw = json.dumps(p).encode()
    ts = str(int(time.time()))
    hdr = {"Content-Type": "application/json", "X-Gateway-Id": "GW-01", "X-Timestamp": ts,
           "X-Signature": sign_payload("wrong-key", ts, raw)}
    assert client.post("/ingest", content=raw, headers=hdr).status_code == 401
    hdr["X-Signature"] = sign_payload(client.system.settings.device_keys["GW-01"], ts, raw)
    assert client.post("/ingest", content=raw, headers=hdr).status_code == 202
    assert client.post("/ingest", content=raw, headers=hdr).status_code == 401  # replay
    spoof = dict(p, gateway_id="GW-02")
    assert signed(client, spoof).status_code == 403
    assert client.post("/ingest", json=p).status_code == 401  # unsigned, no token


def test_ingest_schema_validation(client):
    r = signed(client, {"gateway_id": "GW-01", "readings": [{"sensor_id": "SET-B1", "ts": "2026-01-01T00:00:00",
                                                             "value": 1}]})
    assert r.status_code == 422  # naive timestamp
    r = signed(client, {"gateway_id": "GW-01", "readings": [], "extra": 1})
    assert r.status_code == 422


def test_admin_endpoints(client):
    admin = login(client, "admin")
    m = client.get("/metrics", headers=admin)
    assert m.status_code == 200 and "mine_http_requests_total" in m.text
    st = client.get("/admin/status", headers=admin).json()
    assert st["checks"]["database"] and "sensor.batch.ingested" in st["subscriptions"]
    assert client.post("/admin/dlq/replay", headers=admin).json()["remaining"] == 0
    assert client.get("/admin/audit?kind=auth.login", headers=admin).json()


def test_procedure_search_and_assistant(client):
    viewer = login(client, "viewer")
    r = client.post("/procedures/search", json={"query": "evacuation sirens muster", "level": "RED"}, headers=viewer)
    assert r.json()["results"][0]["citation"].startswith("EVACUATION_PROCEDURE")
    op = login(client, "operator")
    r = client.post("/assistant/ask", json={"question": "What should we do in a RED evacuation?"}, headers=op)
    body = r.json()
    assert body["mode"] == "rules" and "§" in body["answer"]
    assert client.post("/assistant/ask", json={"question": "hi"}, headers=viewer).status_code == 403


def test_rate_limit_and_body_limit(tmp_path):
    system = MineSystem(make_settings(tmp_path, rate_limit_per_minute=5, max_body_bytes=1000))
    with TestClient(create_app(system, ticker=False)) as c:
        big = c.post("/ingest", content=b"x" * 2000, headers={"Content-Type": "application/json"})
        assert big.status_code == 413
        codes = [c.get("/health").status_code for _ in range(6)]
        assert codes[-1] == 429
    system.memory.close()
