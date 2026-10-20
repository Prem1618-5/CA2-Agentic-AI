# Mine-Subsidence Risk and Early-Warning Agent

**SIH 2026 · Problem SIH26025 · Agentic AI class assignment, Group 16 (Q16)**

| Registration No. | Roll No. | Name |
| :-- | :-- | :-- |
| 12319751 | 24 | Vishwajeet |
| 12319951 | 52 | Prem Kumar |

This is an event-driven multi-agent system that watches geotechnical instruments in a mine
(extensometers, crack meters, tiltmeters, piezometers and micro-seismic sensors). It detects
signs of ground subsidence, scores the risk for each mine zone and runs the early-warning
workflow: alerts with cited procedures, multi-channel delivery, acknowledgement, escalation and an all-clear.

```
 gateway ──HMAC──► /ingest ─► sensor.batch.ingested ─► SensorAnalysisAgent ─► analysis.completed
                                                       (time-series + geo tools)        │
 watchdog ─► system.tick ─────────────────────────────────────┐                       ▼
                                                               │              RiskAssessmentAgent
                                                               │              (fusion, memory, hysteresis)
                                                               ▼                       │ risk.assessed
                                                    AlertCoordinatorAgent ◄────────────┘
                                                    (RAG procedures, Claude/template message,
                                                     SMS/e-mail/siren/radio + fail-over,
                                                     ack tracking, escalation) ─► alert.dispatched / alert.escalated
```

For the full design, the mapping to every requirement and course outcome, and the verification evidence, see **[docs/REPORT.md](docs/REPORT.md)**.

## Quick start

```bash
pip install -r requirements-dev.txt
python -m pytest                 # 72 tests
python scripts/demo.py           # end-to-end demo (writes demo_output/)
```

To run it as a service (development mode creates demo users, see below):

```bash
uvicorn mine_agent.api:create_app --factory --port 8000
# in another terminal: stream 7 days of signed sensor data into it
python scripts/gateway_client.py --url http://127.0.0.1:8000 --key dev-device-key-gw01-change-me
```

The development demo users are `admin`, `operator`, `viewer` and `gateway`. Each one's password is `<name>-demo-pass`.
When `MINE_ENV=production` is set, these users are disabled and the service refuses to start with any development secret.

### Web console and demo controls

`GET /` serves a browser console (login, zone risk dashboard and timeline, alerts with acknowledge, procedure search,
operator assistant, admin panel). Set `MINE_DEMO_ENABLED=true` to expose the admin-only demo endpoints
(`/admin/demo/advance`, `/admin/demo/reset`, `/admin/channels/sms/{up|down}`) that replay the synthetic 7-day scenario
through the real pipeline so every feature can be exercised without hardware. Demo users and passwords are listed above.

### Docker (production)

```bash
cp .env.example .env    # fill in real secrets (see comments in the file)
docker compose up -d --build      # Caddy terminates TLS in front of the agent
```

## API summary

| Method & path | Role | Purpose |
| :-- | :-- | :-- |
| `POST /auth/token`, `POST /auth/logout` | – / any | JWT login and token revocation |
| `POST /ingest` | gateway (HMAC) or `ingest` | Signed sensor batch, returns 202 and is processed asynchronously |
| `GET /zones`, `/zones/{id}/history`, `/assessments/latest` | read | Current and historical risk |
| `GET /alerts`, `/alerts/{id}`; `POST /alerts/{id}/ack` | read / ack | Alert log and acknowledgement |
| `GET /sensors/health` | read | Instruments that have stopped reporting |
| `POST /procedures/search` | read | Search over the emergency procedures (RAG) |
| `POST /assistant/ask` | ask | Operator Q&A that calls tools (Claude or a rule-based fallback) |
| `GET /metrics`, `/admin/status`, `/admin/dlq`, `POST /admin/dlq/replay`, `/admin/audit`, `/admin/tool-calls` | admin | Monitoring and recovery |
| `GET /health`, `/ready` | public | Liveness and readiness probes |

## Optional Claude integration

Claude features turn on automatically when `ANTHROPIC_API_KEY` is set (model `claude-opus-5-5`, override with `MINE_LLM_MODEL`).
Claude only writes the wording of alert messages and answers operator questions through read-only tools.
Risk levels, actions and recipients are always decided by deterministic code.
LLM output is validated and falls back to a template if the check fails or Claude is unavailable.

## Repository layout

```
mine_agent/
  agents/            sensor_analysis.py, risk_assessment.py, alert_coordinator.py
  tools/             registry.py (validated tool calling), timeseries.py, geospatial.py
  events.py          async event bus, retries, dead-letter queue, replay
  memory.py          SQLite temporal memory (readings, assessments, alerts, audit)
  rag.py             TF-IDF retriever over knowledge/*.md with citations
  llm.py, assistant.py   Claude narration + tool-calling assistant with fallbacks
  notify.py          channels, circuit breakers, fail-over
  security.py        PBKDF2, JWT, RBAC, HMAC signing, replay cache, rate limiting
  monitoring.py      JSON logs, correlation ids, Prometheus metrics
  orchestrator.py    composition root, ingestion validation, readiness
  api.py             FastAPI service
knowledge/           emergency procedures (TARP, evacuation, communication, faults…)
site/site_config.json  zones, instruments, surface assets, thresholds
scripts/             demo.py, gateway_client.py
tests/               unit, integration, API, LLM (mocked) tests
```
