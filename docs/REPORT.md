# Mine-Subsidence Risk and Early-Warning Agent: Project Report

**SIH 2026 · SIH26025 · Agentic AI class assignment, Group 16 (Q16)**
Vishwajeet (12319751, Roll 24) · Prem Kumar (12319951, Roll 52)

**Objective.** Build an intelligent monitoring assistant that detects subsidence-risk signals and coordinates the
early-warning workflow.

**Assignment checklist and where each item is implemented:**

| Requirement | Implementation | Verified by |
| :-- | :-- | :-- |
| Sensor Analysis agent | `mine_agent/agents/sensor_analysis.py` | `test_agents.py`, demo §1 |
| Risk Assessment agent | `mine_agent/agents/risk_assessment.py` | `test_agents.py` (risk rules, hysteresis) |
| Alert Coordinator agent | `mine_agent/agents/alert_coordinator.py` | `test_agents.py`, demo §2 |
| Time-series tools | `tools/timeseries.py` (Hampel, kinematics, inverse velocity, CUSUM) | `test_timeseries.py` |
| Geospatial tools | `tools/geospatial.py` (haversine, point-in-polygon, DBSCAN, IDW, exposure) | `test_geospatial.py` |
| Temporal memory | `memory.py` (SQLite: readings, assessments, alerts, audit) | crash-recovery, hysteresis tests |
| RAG for emergency procedures | `rag.py` + `knowledge/*.md` | `test_rag.py` |
| Event-driven execution | `events.py` pub/sub bus, `orchestrator.py` | correlation-id test, API async test |
| Tool calling | `tools/registry.py`; Claude tool loop in `assistant.py` | `test_tools_and_resilience.py`, `test_llm.py` |
| Validation | pydantic contracts, ingestion checks, data-quality, corroboration, LLM guardrail | several tests |
| Monitoring | `monitoring.py` (JSON logs, Prometheus `/metrics`), `/ready`, heartbeats, audit | `test_api.py` |
| Failure recovery | retry/back-off, circuit breakers, DLQ + replay, fail-over channels, restart recovery, graceful degradation, store-and-forward gateway | `test_tools_and_resilience.py`, `test_agents.py`, demo §3 |
| Authentication | PBKDF2 passwords + lockout, JWT + RBAC + revocation, HMAC-signed gateways + replay cache | `test_security.py`, `test_api.py`, demo §4 |
| Secure deployment | non-root, read-only Docker image, fail-closed production config, TLS proxy, security headers, rate limits | Docker run in §12 |

---

## 1. Problem analysis (L4)

Mining-induced subsidence (for example, collapse over old depillared workings) usually shows warning signs days
before failure. These signs include rising settlement velocity, crack opening, tilt, rising pore-water pressure and
more micro-seismic events. Several things make these signals hard to use:

* **Noise and instrument faults.** A single spike from a loose cable looks like ground movement. Evacuating on
  false alarms destroys trust in the warning system.
* **Signals are spread across instruments.** No single instrument is conclusive. Confidence comes from seeing
  several instruments of different types agree, close to each other in space.
* **Timing matters.** The decision depends on how the readings change over time (velocity, acceleration, a
  forecast of failure time), not on the latest value alone.
* **The response is procedural.** Who is told, which actions are taken and who must acknowledge are all fixed by
  the mine's Trigger Action Response Plan (TARP), and every action must be traceable to it.
* **Safety-critical operation.** The system must keep working when a component fails, and it must be secure
  against spoofed data and unauthorised use.

We therefore split the problem across three cooperating agents. Each agent has its own tools and memory access,
and they communicate only through events.

## 2. Architecture

```mermaid
flowchart LR
  GW[Field gateways<br/>HMAC-signed] -->|POST /ingest| API[FastAPI service<br/>auth, rate limit, validation]
  API -->|store| MEM[(Temporal memory<br/>SQLite)]
  API -->|sensor.batch.ingested| BUS{{Event bus<br/>retries, DLQ, correlation ids}}
  TICK[Watchdog ticker] -->|system.tick| BUS
  BUS --> SA[Sensor Analysis Agent]
  SA -->|tool calls| TR[Tool registry<br/>validated tools]
  SA -->|analysis.completed / sensor.fault| BUS
  BUS --> RA[Risk Assessment Agent]
  RA -->|risk.assessed| BUS
  BUS --> AC[Alert Coordinator Agent]
  AC -->|search| RAG[Procedure RAG<br/>knowledge/*.md]
  AC -->|narrate| LLM[Claude, optional<br/>validated + fallback]
  AC -->|deliver| NOTIF[Channels: SMS, e-mail, siren,<br/>radio, voice, webhook, dashboard]
  AC -->|alert.dispatched / alert.escalated| BUS
  SA & RA & AC <--> MEM
  OPS[Control-room operator] -->|JWT| API
  API --> AS[Operator assistant<br/>Claude tool loop / rules]
  AS --> TR
```

**Event topics**

| Topic | Producer | Consumer(s) |
| :-- | :-- | :-- |
| `sensor.batch.ingested` | API / orchestrator | Sensor Analysis |
| `system.tick` | watchdog ticker | Sensor Analysis (stale-sensor check), Alert Coordinator (escalation) |
| `analysis.completed` | Sensor Analysis | Risk Assessment |
| `sensor.fault` | Sensor Analysis | Alert Coordinator (maintenance tickets) |
| `risk.assessed` | Risk Assessment | Alert Coordinator |
| `alert.dispatched`, `alert.escalated` | Alert Coordinator | audit / external subscribers |

Every event is written to the audit log in temporal memory. Each event also carries the correlation id of the batch
that caused it, so one sensor batch can be traced through all three agents in the logs.

## 3. The agents

### 3.1 Sensor Analysis Agent
For each instrument, the agent loads a 72-hour sliding window from temporal memory and runs these tools:

| Step | Tool | Method |
| :-- | :-- | :-- |
| Clean | `ts_clean` | Sort and de-duplicate, then apply a **Hampel filter**: rolling median with a MAD scale, floored by the sensor's noise level. This removes isolated spikes but keeps real step changes. It also reports data gaps. |
| Kinematics | `ts_kinematics` | Velocity is the least-squares slope over the last 24 h. Acceleration is the change in slope compared with the previous 24 h. |
| Forecast | `ts_inverse_velocity` | **Fukuzono inverse-velocity method.** Plot 1/v against time and extrapolate to 1/v = 0 to estimate time-to-failure. The forecast is used only when the trend is accelerating and r² ≥ 0.6. |
| Regime change | `ts_cusum` | Two-sided CUSUM test on piezometer and micro-seismic series. |
| Spatial | `geo_cluster` | DBSCAN on great-circle distance (ε = 400 m) over the elevated instruments. |

**Instrument health:**
* `STALE`: no data for more than 3 h.
* `SUSPECT`: 2 or more spikes in the window, or any spike in the last 6 h.
* `INSUFFICIENT_DATA`: fewer than 8 points, or a tool failed.

The agent emits `sensor.fault` for stale and suspect instruments. Severity (0–3) is assigned against the
per-type thresholds in `site/site_config.json`.

### 3.2 Risk Assessment Agent
The agent combines the evidence for each zone into a score from 0 to 100:

| Evidence | Points |
| :-- | :-- |
| Highest severity among healthy instruments (1/2/3) | 20 / 40 / 60 |
| Corroboration: each extra elevated instrument | +5 (up to +15) |
| Multi-modal: 2 or more instrument *types* elevated | +10 |
| Accelerating displacement | +10 |
| Inverse-velocity forecast < 48 h / < 120 h | +20 / +10 |
| Spatial cluster of 3 or more instruments | +5 |
| Persistence: previous 3 assessments already elevated (from memory) | +5 |

The score maps to a level: GREEN < 25 ≤ YELLOW < 50 ≤ ORANGE < 75 ≤ RED.

**Validation rules:**
* **Corroboration gate.** If only one instrument is elevated, the zone is capped at YELLOW and flagged
  `UNCORROBORATED – field verification required`.
* **Suspect, stale and insufficient-data instruments are excluded** from the evidence.
* **Degraded coverage.** If fewer than 50 % of a zone's instruments are healthy, the zone is flagged and its level
  is never lowered.

**Temporal hysteresis.** Escalation takes effect immediately. De-escalation lowers the level by one step only after
3 consecutive lower assessments, which stops the level flapping and matches the TARP de-escalation rule.

**Exposure.** A hotspot is taken from the cluster centroid or the severity-weighted centroid. The tool
`geo_assets_within` then lists the surface assets (village, school, rail siding, roads) within
300 / 600 / 1000 m for YELLOW / ORANGE / RED.

### 3.3 Alert Coordinator Agent
* **Decision logic:**
  * a new level raises an alert, and the alert it replaces becomes `SUPERSEDED`;
  * the same level is suppressed, so no alert storms;
  * a return to GREEN sends an all-clear to the original recipients;
  * instrument faults raise maintenance tickets, de-duplicated with a 24-hour reminder.
* **RAG.** The agent first queries the level-specific TARP section. For RED it then adds evacuation. When a village
  or school is exposed it adds community evacuation. Finally it adds context queries for the elevated instrument
  types (pore pressure, micro-seismic, cracks, tilt). Actions are taken only from the retrieved procedure bullets,
  and every alert carries its citations (for example `TARP_SUBSIDENCE §Level 3 Trigger - RED`).
* **Message.** Claude writes the message if it is enabled; otherwise a deterministic template is used (§7).
* **Delivery.** Recipients and channels depend on the level:
  * YELLOW: e-mail and dashboard;
  * ORANGE: adds SMS;
  * RED: adds siren and radio for the zone.
  Each delivery is retried, protected by a circuit breaker and failed over along SMS → voice → radio → dashboard.
* **Acknowledgement and escalation.** ORANGE and RED alerts must be acknowledged within 30 min. Otherwise the
  alert is escalated to tier 1 (mine manager) and then tier 2 (owner/agent and the regulator) by voice, SMS and
  e-mail. Acknowledgements are recorded in the audit log.

## 4. Tool calling
All capabilities are registered in a `ToolRegistry` (`tools/registry.py`). Each tool declares a pydantic input
schema. A call through the registry:

1. validates the arguments (unknown fields are rejected, and NaN/∞ values, oversized inputs and bad
   coordinates fail validation);
2. applies a timeout to async tools and retries transient errors;
3. records Prometheus metrics (`tool_calls_total{tool,outcome}`, `tool_seconds`);
4. writes an audit entry carrying the correlation id.

The same schemas are exported in Claude tool format (`anthropic_tools()`), so the deterministic agents and the LLM
assistant share one validated contract. The operator assistant (`assistant.py`) runs a manual Claude tool-use loop
with an **allow-list of read-only tools**: `zone_status`, `search_procedures`, `sensor_health` and `recent_alerts`.
Invalid or disallowed calls go back to the model as `is_error` results instead of crashing the loop.

## 5. Temporal memory
SQLite in WAL mode (`memory.py`) stores:
* **raw readings**, with an idempotent primary key `(sensor_id, ts)` so a re-sent batch counts as duplicates;
* **every assessment**;
* **every alert**, with its full delivery history;
* **an append-only audit log** of events, logins, acknowledgements and DLQ replays.

Memory serves these purposes: sliding analysis windows, persistence scoring, hysteresis, alert de-duplication,
zone history for the API, and crash recovery (open alerts are reloaded at start-up and keep escalating).

## 6. Retrieval-Augmented Generation
The knowledge base (`knowledge/*.md`) contains these procedures: TARP, evacuation, communication protocol,
instrument faults, ground-control inspection and post-event recovery. These are illustrative templates; a real mine
would load its approved SOPs.

* **Chunking.** Documents are split at `##` sections. An `Applies-to:` line in a section becomes level metadata.
* **Retriever.** TF-IDF with sub-linear term frequency, a light stemmer, a small domain synonym map
  (sensor→instrument, …) and cosine similarity. Results are filtered by level and boosted when the level matches.
  It runs offline in pure numpy, with no external service, which suits a mine control room.
* **Safe empty result.** If nothing scores above the threshold, the agent falls back to safe default actions and
  increments the `rag_empty_total` metric.

## 7. Validation and guardrails
| Layer | Check |
| :-- | :-- |
| HTTP | Body-size limit (413). Strict pydantic models with `extra="forbid"`. Timestamps must include a timezone. Batches hold at most 5000 readings. |
| Ingestion | Unknown sensor, value outside the physical range, timestamp more than 5 min in the future, or backfill older than 30 days: rejected per reading with a reason. Valid readings are still accepted. |
| Tools | Schema validation; equal-length, finite series; coordinate bounds. |
| Data quality | Hampel spike removal, gap detection, stale/suspect health, coverage. |
| Decision | Corroboration gate, multi-modal requirement, hysteresis, the level is never lowered while coverage is degraded. |
| LLM output | The message must contain the level and zone, be at most 1200 characters and **contain no numbers that are not in the facts**. Refusals and errors fall back to the template. The narrator never decides levels, actions or recipients. |

## 8. Monitoring
* **Structured JSON logs.** Every log line carries the correlation id.
* **Prometheus `/metrics`** (admin only). Examples: events published and handled, handler retries, dead letters,
  queue depth, tool calls and latency, readings ingested, rejected and duplicated, zone risk score and level,
  alerts dispatched, suppressed and escalated, notification fail-overs, LLM outcomes, HTTP requests and latency,
  auth failures, rate limiting.
* **Liveness and readiness.** `/health` is liveness. `/ready` checks the database, event bus and knowledge base.
  `/admin/status` adds agent heartbeats, circuit-breaker states, DLQ size and LLM status.
* **Tool-call audit and event audit** are exposed under `/admin/tool-calls` and `/admin/audit`.

## 9. Failure recovery
| Failure | Mechanism | Evidence |
| :-- | :-- | :-- |
| Agent handler crashes | The bus retries with jittered exponential back-off, then parks the event in the **dead-letter queue**. `/admin/dlq/replay` re-delivers it after the fix. | `test_event_bus_retries_then_dead_letters_and_replays`, demo §3b |
| Tool raises an error or times out | Registry timeout and retry. The agent degrades that instrument to `INSUFFICIENT_DATA` and the rest of the pipeline continues. | `test_tool_failure_degrades_gracefully` |
| SMS gateway down | Retries, then the circuit breaker opens (fail fast), then fail-over to voice, radio and dashboard. | `test_dispatcher_fails_over_when_sms_down`, demo §3a |
| LLM unavailable, refusing or hallucinating | Circuit breaker, then the template. Server-side model fallback (`fallbacks: "default"`). | `test_llm.py` |
| Process crash or restart | Durable SQLite. Open alerts are reloaded and escalation continues. | `test_crash_recovery_resumes_escalation`, demo §3c |
| Gateway or network outage | `gateway_client.py` buffers batches locally (store-and-forward) and retries 429/5xx with back-off. Ingestion is idempotent, so re-sending is safe. | live run (§12) |
| Instrument fault or silence | Spike filtering, `SUSPECT`/`STALE` health, a watchdog tick that works even when no data arrives, maintenance tickets. | e2e tests |

## 10. Authentication and security
| Threat | Control |
| :-- | :-- |
| Password guessing | PBKDF2-SHA256 (200k iterations, per-user salt), constant-time compare, lockout after 5 failures, dummy-hash timing equalisation |
| Token forgery or misuse | HS256 JWT with the algorithm **pinned**, `exp`/`iat`/`sub`/`jti` required, `iss`/`aud`/`nbf` verified, 30 min lifetime, revocation on logout. `alg=none` and tampered tokens are rejected. |
| Privilege escalation | RBAC: `viewer` (read), `operator` (read, ack, ask), `admin`, `gateway` (ingest only) |
| Spoofed or tampered sensor data | Per-gateway HMAC-SHA256 over `timestamp.body`, verified **before JSON parsing**. The gateway id in the body must match the signer. |
| Replay | 5-minute freshness window plus a cache of seen signatures |
| Abuse or DoS | Per-client token-bucket rate limit (429), body-size limit (413), bounded list sizes |
| Prompt injection against the assistant | Tool results are treated as data. The assistant has read-only, allow-listed tools and cannot change levels or send alerts. |
| Browser attacks | `nosniff`, `X-Frame-Options: DENY`, CSP `default-src 'none'`, `no-store`, HSTS in production, restrictive CORS |
| Secret leakage | All secrets come from the environment. `.env` is git-ignored. **Production refuses to start** with development secrets or demo users. |

## 11. Secure deployment
* **Image.** Multi-stage Docker image with pinned dependencies. It runs as the **non-root uid 10001** with no
  shell login, no bytecode writes, a `HEALTHCHECK` on `/ready` and no `Server` header.
* **Compose.** `docker-compose.yml` sets a **read-only root filesystem**, `tmpfs /tmp`, `cap_drop: ALL`,
  `no-new-privileges`, memory and PID limits, and a data volume. The agent is reachable only through the
  **Caddy reverse proxy**, which terminates TLS and adds HSTS. Production hides `/docs` and `/openapi.json`.
* **CI.** `.github/workflows/ci.yml` runs the tests and the demo on every push.

## 12. Verification and results
**Scenario** (`mine_agent/simulator.py`): 7 days of hourly data from 12 instruments in 3 zones, with 2 % of readings
missing at random.
* PANEL-B follows the hyperbolic creep law from day 4, so collapse is simulated at **t+180 h**.
* SET-A1 in PANEL-A has electrical spikes.
* SET-H1 on the haul road stops reporting at t+130 h.

| Event | Time | Lead time before collapse |
| :-- | :-- | :-- |
| PANEL-B → YELLOW (single instrument, uncorroborated) | t+111 h | 69 h |
| PANEL-B → ORANGE (settlement ×2 + micro-seismic, cluster, acceleration) | t+127 h | 53 h |
| PANEL-B → **RED** (4 instrument types corroborate) | **t+142 h** | **38 h** |
| PANEL-A with the faulty SET-A1 | stays GREEN; SET-A1 marked SUSPECT; maintenance ticket raised | no false evacuation |
| HAUL-ROAD SET-H1 silent | STALE; maintenance ticket raised | – |

The RED alert:
* cites `TARP_SUBSIDENCE §Level 3`, `EVACUATION_PROCEDURE §Evacuation Execution`, `§Community Evacuation`,
  `GROUND_CONTROL_INSPECTION §Micro-seismic` and `§Pore Pressure`;
* lists the rail siding (409 m), the village (743 m) and the school (773 m) as exposed;
* was delivered over SMS, e-mail, dashboard, siren and radio;
* was escalated to tier 2 because nobody acknowledged it.

Exactly one alert is raised per level, so there is no alert storm. The chart is in
`demo_output/risk_timeline.svg`.

**Automated tests:** 72 passing (`python -m pytest`). They cover time-series accuracy (the inverse-velocity
forecast lands within ±6 h of the true failure time), geospatial functions, validation, RAG retrieval, event bus
retry/DLQ/correlation, circuit breakers, fail-over, risk rules and hysteresis, crash recovery,
acknowledgement/escalation, the full scenario, API auth/RBAC/HMAC/replay/rate limit, and the LLM narrator and
tool loop with a fake client.

**Checked by hand during development:**
* the live `uvicorn` server ingested 168 signed batches from `gateway_client.py`, including automatic back-off on
  429 responses;
* the operator assistant answered zone status and procedure questions;
* a restart recovered the open RED alert;
* the request shape for the real Anthropic SDK (beta header, `fallbacks`, effort, thinking blocks passed back
  unchanged in the tool loop) was checked against a mock HTTP transport;
* the Docker image was built and run with production settings:
  * it refuses to start with development secrets;
  * it runs as `uid=10001` on a read-only filesystem with all capabilities dropped;
  * demo logins are rejected and `/docs` returns 404;
  * HSTS is present and the healthcheck reports `healthy`.

## 13. Course-outcome mapping
This mapping is our own. Please align it with the official CO statements if they are worded differently.

| CO | Demonstrated by | Level |
| :-- | :-- | :-- |
| CO1: agent concepts and architectures | Three role-specific agents with their own tools, memory access and events; perceive → reason → act loop | L4 analyse |
| CO2: tools and tool calling | Validated tool registry, time-series and geospatial toolkits, Claude tool-use loop with an allow-list | L5 evaluate / L6 create |
| CO3: memory and knowledge (RAG) | Temporal SQLite memory (windows, persistence, hysteresis, recovery); procedure RAG with citations | L6 create |
| CO4: multi-agent orchestration, event-driven design | Pub/sub bus, correlation ids, watchdog ticks, escalation workflow | L6 create |
| CO5: evaluation, validation, monitoring, reliability | Guardrails, corroboration gate, 72 tests, metrics, DLQ, breakers, fail-over, lead-time evaluation | L5 evaluate |
| CO6: security and deployment | JWT/RBAC, HMAC and replay protection, rate limits, hardened container, TLS proxy, fail-closed config | L6 create |

## 14. Limitations and future work
* Thresholds and the knowledge base are illustrative. A real deployment must calibrate them per site with
  geotechnical engineers and load the mine's approved TARP.
* Possible extensions:
  * add InSAR and GNSS displacement rasters, with PostGIS for large sites;
  * add a dashboard UI;
  * replace the in-memory rate limiter and token revocation list with Redis when running more than one replica;
  * integrate a real SMS gateway and the mine's PA/siren controllers.
* A per-site, learned anomaly model could complement the physics-based rules. The deterministic rules should stay
  as the safety baseline.
