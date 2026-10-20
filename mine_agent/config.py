"""Runtime configuration, loaded from environment variables.

Secrets (JWT secret, device HMAC keys, user password hashes, Anthropic key) are
never hard-coded for production: `Settings.validate_for_production()` refuses to
start when insecure development defaults are still in use.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEV_JWT_SECRET = "dev-insecure-jwt-secret-change-me-0123456789"
DEV_DEVICE_KEYS = {"GW-01": "dev-device-key-gw01-change-me"}


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _parse_device_keys(raw: str) -> dict[str, str]:
    """Parse "GW-01:key1,GW-02:key2" into a dict."""
    keys: dict[str, str] = {}
    for item in filter(None, (p.strip() for p in raw.split(","))):
        gw, sep, key = item.partition(":")
        if not sep or not gw or not key:
            raise ValueError(f"Malformed MINE_DEVICE_KEYS entry: {item!r}")
        keys[gw.strip()] = key.strip()
    return keys


@dataclass(frozen=True)
class Settings:
    env: str = "development"
    db_path: str = str(ROOT / "data" / "mine_agent.db")
    site_config_path: str = str(ROOT / "site" / "site_config.json")
    knowledge_dir: str = str(ROOT / "knowledge")

    # --- authentication -------------------------------------------------
    jwt_secret: str = DEV_JWT_SECRET
    jwt_issuer: str = "mine-subsidence-agent"
    jwt_audience: str = "mine-control-room"
    jwt_ttl_minutes: int = 30
    device_keys: dict[str, str] = field(default_factory=lambda: dict(DEV_DEVICE_KEYS))
    # JSON: {"username": {"role": "admin", "password_hash": "pbkdf2_sha256$..."}}
    users_json: str = ""
    hmac_tolerance_s: int = 300
    max_login_failures: int = 5
    lockout_s: int = 300

    # --- API hardening ----------------------------------------------------
    rate_limit_per_minute: int = 120
    max_body_bytes: int = 1_000_000
    cors_origins: tuple[str, ...] = ()

    # --- agent behaviour ---------------------------------------------------
    lookback_hours: float = 72.0
    stale_after_hours: float = 3.0
    maintenance_reminder_hours: float = 24.0
    ack_timeout_minutes: float = 30.0
    hysteresis_steps: int = 3
    tick_interval_s: float = 60.0

    # --- optional LLM (Claude) -------------------------------------------
    llm_enabled: bool = False
    llm_model: str = "claude-opus-5-5"
    llm_timeout_s: float = 30.0

    # --- notification channels ------------------------------------------
    webhook_url: str = ""
    webhook_secret: str = ""
    sms_failure_rate: float = 0.0  # simulation knob to demonstrate fail-over

    # --- demo / web console ------------------------------------------------
    demo_enabled: bool = False  # admin-only endpoints that replay the synthetic scenario

    @property
    def is_production(self) -> bool:
        return self.env.lower() in {"prod", "production"}

    @classmethod
    def from_env(cls, **overrides) -> "Settings":
        has_llm_creds = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
        llm_flag = _env("MINE_LLM_ENABLED", "auto").lower()
        llm_enabled = has_llm_creds if llm_flag == "auto" else llm_flag in {"1", "true", "yes"}
        values = dict(
            env=_env("MINE_ENV", "development"),
            db_path=_env("MINE_DB_PATH", cls.db_path),
            site_config_path=_env("MINE_SITE_CONFIG", cls.site_config_path),
            knowledge_dir=_env("MINE_KNOWLEDGE_DIR", cls.knowledge_dir),
            jwt_secret=_env("MINE_JWT_SECRET", DEV_JWT_SECRET),
            jwt_ttl_minutes=int(_env("MINE_JWT_TTL_MINUTES", "30")),
            device_keys=_parse_device_keys(_env("MINE_DEVICE_KEYS", "")) or dict(DEV_DEVICE_KEYS),
            users_json=_env("MINE_USERS_JSON", ""),
            rate_limit_per_minute=int(_env("MINE_RATE_LIMIT_PER_MINUTE", "120")),
            cors_origins=tuple(filter(None, _env("MINE_CORS_ORIGINS", "").split(","))),
            ack_timeout_minutes=float(_env("MINE_ACK_TIMEOUT_MINUTES", "30")),
            llm_enabled=llm_enabled,
            llm_model=_env("MINE_LLM_MODEL", "claude-opus-5-5"),
            webhook_url=_env("MINE_WEBHOOK_URL", ""),
            webhook_secret=_env("MINE_WEBHOOK_SECRET", ""),
            sms_failure_rate=float(_env("MINE_SMS_FAILURE_RATE", "0")),
            demo_enabled=_env("MINE_DEMO_ENABLED", "false").lower() in {"1", "true", "yes"},
        )
        values.update(overrides)
        return cls(**values)

    def users(self) -> dict[str, dict]:
        if not self.users_json:
            return {}
        data = json.loads(self.users_json)
        if not isinstance(data, dict):
            raise ValueError("MINE_USERS_JSON must be a JSON object")
        return data

    def validate_for_production(self) -> None:
        """Fail closed: refuse to run in production with development secrets."""
        if not self.is_production:
            return
        problems = []
        if self.jwt_secret == DEV_JWT_SECRET or len(self.jwt_secret) < 32:
            problems.append("MINE_JWT_SECRET must be set to a random value of >= 32 chars")
        if any(self.device_keys.get(k) == v for k, v in DEV_DEVICE_KEYS.items()):
            problems.append("MINE_DEVICE_KEYS still contains the development key")
        if any(len(v) < 24 for v in self.device_keys.values()):
            problems.append("every device key must be >= 24 chars")
        if not self.users():
            problems.append("MINE_USERS_JSON must define users (demo users are disabled in production)")
        if self.webhook_url and not self.webhook_url.startswith("https://"):
            problems.append("MINE_WEBHOOK_URL must use https in production")
        if problems:
            raise RuntimeError("Insecure production configuration: " + "; ".join(problems))
