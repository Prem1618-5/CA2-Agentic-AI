"""HTTP API (FastAPI) for gateways, control-room operators and administrators.

Run: uvicorn mine_agent.api:create_app --factory --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import Settings
from .demo import DemoController
from .models import AlertStatus, ReadingBatch
from .orchestrator import MineSystem
from .security import AuthError, DeviceVerifier, Principal, RateLimiter, TokenService, UserStore


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class AckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field("", max_length=500)


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=3, max_length=300)
    level: str | None = Field(None, pattern=r"^(GREEN|YELLOW|ORANGE|RED|MAINT)$")
    top_k: int = Field(3, ge=1, le=10)


class AdvanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hours: int = Field(24, ge=1, le=168)


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=3, max_length=1000)


WEB_DIR = Path(__file__).resolve().parent / "web"
WEB_FILES = {"app.js": "text/javascript", "app.css": "text/css"}
UI_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
          "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def create_app(system: MineSystem | None = None, settings: Settings | None = None, *, ticker: bool = True) -> FastAPI:
    settings = settings or (system.settings if system else Settings.from_env())
    system = system or MineSystem(settings)
    demo = DemoController(system)
    users = UserStore(settings)
    tokens = TokenService(settings)
    devices = DeviceVerifier(settings)
    limiter = RateLimiter(settings.rate_limit_per_minute)
    metrics = system.metrics

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await system.start(ticker=ticker)
        yield
        await system.stop()

    app = FastAPI(title="Mine-Subsidence Risk & Early-Warning Agent", version="1.0.0", lifespan=lifespan,
                  docs_url=None if settings.is_production else "/docs",
                  redoc_url=None, openapi_url=None if settings.is_production else "/openapi.json")
    app.state.system = system
    app.state.tokens = tokens

    if settings.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins),
                           allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"])

    @app.middleware("http")
    async def guard(request: Request, call_next):
        start = time.perf_counter()
        client = request.client.host if request.client else "unknown"
        if not limiter.allow(client):
            metrics.inc("http_rate_limited_total")
            return JSONResponse({"detail": "rate limit exceeded"}, status_code=429, headers={"Retry-After": "60"})
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > settings.max_body_bytes:
            return JSONResponse({"detail": "request body too large"}, status_code=413)
        response = await call_next(request)
        response.headers.update({
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
        })
        if request.url.path == "/" or request.url.path.startswith("/ui/"):
            response.headers["Content-Security-Policy"] = UI_CSP
        if settings.is_production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        metrics.inc("http_requests_total", path=path, method=request.method, status=response.status_code)
        metrics.observe("http_request_seconds", time.perf_counter() - start, path=path)
        return response

    @app.exception_handler(AuthError)
    async def auth_error(_request: Request, exc: AuthError):
        metrics.inc("auth_failures_total", status=exc.status)
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else {}
        return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers=headers)

    def principal(authorization: str = Header("")) -> Principal:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise AuthError("missing bearer token")
        return tokens.verify(token)

    def require(permission: str):
        def dep(p: Principal = Depends(principal)) -> Principal:
            p.require(permission)
            return p
        return dep

    # ------------------------------------------------------------- web console
    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def console():
        return FileResponse(WEB_DIR / "index.html", media_type="text/html")

    @app.get("/ui/{name}", include_in_schema=False)
    async def console_asset(name: str):
        if name not in WEB_FILES:
            raise HTTPException(404, "not found")
        return FileResponse(WEB_DIR / name, media_type=WEB_FILES[name])

    @app.get("/config", include_in_schema=False)
    async def public_config():
        return {"site": system.site.site_name, "demo_enabled": settings.demo_enabled,
                "llm_enabled": system.narrator.enabled, "environment": settings.env}

    # ------------------------------------------------------------- public
    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/ready")
    async def ready():
        r = system.readiness()
        return JSONResponse({"ready": r["ready"]}, status_code=200 if r["ready"] else 503)

    # --------------------------------------------------------------- auth
    @app.post("/auth/token")
    async def login(body: LoginRequest):
        p = users.authenticate(body.username, body.password)
        system.memory.audit("auth.login", p.subject, {"role": p.role})
        return tokens.issue(p)

    @app.post("/auth/logout")
    async def logout(authorization: str = Header(""), p: Principal = Depends(principal)):
        tokens.revoke(authorization.partition(" ")[2])
        return {"revoked": True, "subject": p.subject}

    # ----------------------------------------------------------- ingestion
    @app.post("/ingest", status_code=202)
    async def ingest(request: Request, authorization: str = Header(""),
                     x_gateway_id: str = Header(""), x_timestamp: str = Header(""), x_signature: str = Header("")):
        body = await request.body()
        if len(body) > settings.max_body_bytes:
            raise HTTPException(413, "request body too large")
        if x_signature:  # field gateway: HMAC verified *before* parsing untrusted JSON
            who = devices.verify(x_gateway_id, x_timestamp, x_signature, body)
        else:
            who = principal(authorization)
            who.require("ingest")
        try:
            batch = ReadingBatch.model_validate_json(body)
        except ValidationError as exc:
            raise HTTPException(422, exc.errors(include_url=False, include_input=False, include_context=False)) from None
        if who.auth_method == "hmac" and batch.gateway_id != who.subject:
            raise AuthError("gateway_id in body does not match the signing gateway", status=403)
        result = await system.ingest(batch, actor=f"{who.auth_method}:{who.subject}")
        return result.model_dump()

    # ------------------------------------------------------------- reading
    @app.get("/zones")
    async def zones(_: Principal = Depends(require("read"))):
        return await system.tools.call("zone_status", {}, caller="api")

    @app.get("/zones/{zone_id}/history")
    async def zone_history(zone_id: str, limit: int = Query(200, ge=1, le=2000),
                           _: Principal = Depends(require("read"))):
        if system.site.zone(zone_id) is None:
            raise HTTPException(404, "unknown zone")
        return {"zone_id": zone_id, "history": system.memory.assessment_history(zone_id, limit)}

    @app.get("/assessments/latest")
    async def latest(_: Principal = Depends(require("read"))):
        return {z: a.model_dump(mode="json") for z, a in system.memory.latest_assessments().items()}

    @app.get("/sensors/health")
    async def sensors(_: Principal = Depends(require("read"))):
        return await system.tools.call("sensor_health", {}, caller="api")

    @app.get("/alerts")
    async def alerts(status: AlertStatus | None = None, limit: int = Query(50, ge=1, le=500),
                     _: Principal = Depends(require("read"))):
        return [a.model_dump(mode="json") for a in system.memory.list_alerts(status, limit)]

    @app.get("/alerts/{alert_id}")
    async def alert(alert_id: str, _: Principal = Depends(require("read"))):
        a = system.memory.get_alert(alert_id)
        if a is None:
            raise HTTPException(404, "alert not found")
        return a.model_dump(mode="json")

    @app.post("/alerts/{alert_id}/ack")
    async def ack(alert_id: str, body: AckRequest, p: Principal = Depends(require("ack"))):
        try:
            a = system.alert_agent.acknowledge(alert_id, p.subject, body.note)
        except KeyError:
            raise HTTPException(404, "alert not found") from None
        return {"alert_id": a.alert_id, "status": a.status.value, "ack_by": a.ack_by}

    @app.post("/procedures/search")
    async def search(body: SearchRequest, _: Principal = Depends(require("read"))):
        return {"results": system.rag.search(body.query, level=body.level, top_k=body.top_k)}

    @app.post("/assistant/ask")
    async def ask(body: AskRequest, p: Principal = Depends(require("ask"))):
        system.memory.audit("assistant.ask", p.subject, {"question": body.question[:300]})
        return await system.assistant.ask(body.question)

    # --------------------------------------------------------------- admin
    @app.get("/metrics", response_class=PlainTextResponse)
    async def prometheus(_: Principal = Depends(require("admin"))):
        return system.metrics.render_prometheus()

    @app.get("/admin/status")
    async def status(_: Principal = Depends(require("admin"))):
        return {**system.readiness(), "subscriptions": system.bus.topics()}

    @app.get("/admin/dlq")
    async def dlq(_: Principal = Depends(require("admin"))):
        return [{"topic": d.event.topic, "handler": d.handler, "error": d.error.splitlines()[0],
                 "failed_at": d.failed_at.isoformat(), "correlation_id": d.event.correlation_id}
                for d in system.bus.dead_letters]

    @app.post("/admin/dlq/replay")
    async def replay(p: Principal = Depends(require("admin"))):
        res = await system.bus.replay_dead_letters()
        system.memory.audit("dlq.replay", p.subject, res)
        return res

    @app.get("/admin/audit")
    async def audit(limit: int = Query(100, ge=1, le=1000), kind: str | None = None,
                    _: Principal = Depends(require("admin"))):
        return system.memory.audit_log(limit, kind)

    @app.get("/admin/tool-calls")
    async def tool_calls(_: Principal = Depends(require("admin"))):
        return list(system.tools.audit)[-200:]

    # ------------------------------------------------------ demo controls (admin)
    def demo_guard() -> None:
        if not settings.demo_enabled:
            raise HTTPException(404, "demo controls are disabled (set MINE_DEMO_ENABLED=true)")

    @app.get("/admin/demo/state")
    async def demo_state(_: Principal = Depends(require("admin"))):
        demo_guard()
        return demo.state()

    @app.post("/admin/demo/advance")
    async def demo_advance(body: AdvanceRequest, p: Principal = Depends(require("admin"))):
        demo_guard()
        res = await demo.advance(body.hours)
        system.memory.audit("demo.advance", p.subject, {"hours": body.hours, "cursor": res["batches_sent"]})
        return res

    @app.post("/admin/demo/reset")
    async def demo_reset(p: Principal = Depends(require("admin"))):
        demo_guard()
        res = await demo.reset()
        system.memory.audit("demo.reset.request", p.subject, {})
        return res

    @app.get("/admin/outbox")
    async def outbox(limit: int = Query(100, ge=1, le=500), _: Principal = Depends(require("admin"))):
        return [{"ts": m.ts, "channel": m.channel, "recipient": m.recipient, "message": m.message}
                for m in system.dispatcher.outbox[-limit:]][::-1]

    @app.post("/admin/channels/sms/{state}")
    async def sms_toggle(state: str, p: Principal = Depends(require("admin"))):
        if state not in {"down", "up"}:
            raise HTTPException(404, "state must be 'down' or 'up'")
        system.dispatcher.channels["sms"].forced_down = state == "down"
        system.memory.audit("channel.sms", p.subject, {"state": state})
        return {"sms": state}

    return app
