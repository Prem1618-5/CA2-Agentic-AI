"""Authentication, authorisation and request-integrity controls.

* Users authenticate with username/password (PBKDF2-SHA256, 200k iterations,
  per-user salt, constant-time compare, lockout after repeated failures) and
  receive a short-lived HS256 JWT with issuer/audience/expiry/jti claims.
* Field gateways authenticate every ingestion request with an HMAC-SHA256
  signature over `timestamp.body`, with a freshness window and nonce cache to
  block replay attacks.
* Role-based access control maps roles to permissions.
* A token-bucket rate limiter protects the API from abuse.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import sys
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass

import jwt

from .config import Settings

ROLE_PERMISSIONS: dict[str, set[str]] = {
    "viewer": {"read"},
    "operator": {"read", "ack", "ask"},
    "admin": {"read", "ack", "ask", "admin", "ingest"},
    "gateway": {"ingest"},
}

PBKDF2_ITERATIONS = 200_000


class AuthError(Exception):
    def __init__(self, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- passwords
def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return "pbkdf2_sha256${}${}${}".format(
        iterations, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iters, salt_b64, hash_b64 = encoded.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt_b64), int(iters))
        return hmac.compare_digest(digest, base64.b64decode(hash_b64))
    except (ValueError, TypeError):
        return False


@dataclass
class Principal:
    subject: str
    role: str
    auth_method: str  # "jwt" | "hmac"

    @property
    def permissions(self) -> set[str]:
        return ROLE_PERMISSIONS.get(self.role, set())

    def require(self, permission: str) -> None:
        if permission not in self.permissions:
            raise AuthError(f"role '{self.role}' lacks permission '{permission}'", status=403)


class UserStore:
    """In-memory user directory loaded from configuration."""

    DEMO_USERS = {  # development only - disabled when MINE_ENV=production
        "admin": ("admin", "admin-demo-pass"),
        "operator": ("operator", "operator-demo-pass"),
        "viewer": ("viewer", "viewer-demo-pass"),
        "gateway": ("gateway", "gateway-demo-pass"),
    }

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._users: dict[str, dict] = {}
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        configured = settings.users()
        if configured:
            for name, spec in configured.items():
                if spec.get("role") not in ROLE_PERMISSIONS:
                    raise ValueError(f"user {name!r} has unknown role {spec.get('role')!r}")
                self._users[name] = {"role": spec["role"], "password_hash": spec["password_hash"]}
        elif not settings.is_production:
            for name, (role, pw) in self.DEMO_USERS.items():
                self._users[name] = {"role": role, "password_hash": hash_password(pw, iterations=20_000)}

    def authenticate(self, username: str, password: str) -> Principal:
        now = time.time()
        with self._lock:
            recent = [t for t in self._failures.get(username, []) if now - t < self.settings.lockout_s]
            self._failures[username] = recent
            if len(recent) >= self.settings.max_login_failures:
                raise AuthError("account temporarily locked after repeated failures", status=429)
        user = self._users.get(username)
        # Verify against a dummy hash when the user does not exist to keep timing uniform.
        ok = verify_password(password, user["password_hash"] if user else _DUMMY_HASH)
        if not (user and ok):
            with self._lock:
                self._failures.setdefault(username, []).append(now)
            raise AuthError("invalid username or password")
        with self._lock:
            self._failures.pop(username, None)
        return Principal(username, user["role"], "jwt")


_DUMMY_HASH = hash_password(secrets.token_hex(8), iterations=20_000)


# --------------------------------------------------------------------- JWT
class TokenService:
    ALGORITHM = "HS256"

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self._revoked: set[str] = set()

    def issue(self, principal: Principal) -> dict:
        now = int(time.time())
        exp = now + self.s.jwt_ttl_minutes * 60
        claims = {"sub": principal.subject, "role": principal.role, "iat": now, "nbf": now, "exp": exp,
                  "iss": self.s.jwt_issuer, "aud": self.s.jwt_audience, "jti": uuid.uuid4().hex}
        token = jwt.encode(claims, self.s.jwt_secret, algorithm=self.ALGORITHM)
        return {"access_token": token, "token_type": "bearer", "expires_in": exp - now, "role": principal.role}

    def verify(self, token: str) -> Principal:
        try:
            claims = jwt.decode(token, self.s.jwt_secret, algorithms=[self.ALGORITHM],  # pin alg
                                audience=self.s.jwt_audience, issuer=self.s.jwt_issuer,
                                options={"require": ["exp", "iat", "sub", "role", "jti"]})
        except jwt.ExpiredSignatureError:
            raise AuthError("token expired") from None
        except jwt.PyJWTError as exc:
            raise AuthError(f"invalid token: {exc}") from None
        if claims["jti"] in self._revoked:
            raise AuthError("token revoked")
        if claims["role"] not in ROLE_PERMISSIONS:
            raise AuthError("unknown role", status=403)
        return Principal(claims["sub"], claims["role"], "jwt")

    def revoke(self, token: str) -> None:
        claims = jwt.decode(token, self.s.jwt_secret, algorithms=[self.ALGORITHM],
                            audience=self.s.jwt_audience, issuer=self.s.jwt_issuer)
        self._revoked.add(claims["jti"])


# -------------------------------------------------------- device signatures
def sign_payload(key: str, timestamp: str, body: bytes) -> str:
    return hmac.new(key.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


class DeviceVerifier:
    """HMAC request signing for field gateways with replay protection."""

    def __init__(self, settings: Settings, cache_size: int = 10_000) -> None:
        self.s = settings
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._cache_size = cache_size
        self._lock = threading.Lock()

    def verify(self, gateway_id: str, timestamp: str, signature: str, body: bytes) -> Principal:
        key = self.s.device_keys.get(gateway_id)
        if key is None:
            raise AuthError("unknown gateway")
        try:
            ts = float(timestamp)
        except (TypeError, ValueError):
            raise AuthError("invalid X-Timestamp") from None
        now = time.time()
        if abs(now - ts) > self.s.hmac_tolerance_s:
            raise AuthError("stale or future-dated request (clock skew / replay)")
        expected = sign_payload(key, timestamp, body)
        if not hmac.compare_digest(expected, signature or ""):
            raise AuthError("bad signature")
        with self._lock:
            for k, t in list(self._seen.items()):  # evict expired nonces
                if now - t <= self.s.hmac_tolerance_s:
                    break
                self._seen.pop(k)
            if signature in self._seen:
                raise AuthError("replayed request")
            self._seen[signature] = now
            while len(self._seen) > self._cache_size:
                self._seen.popitem(last=False)
        return Principal(gateway_id, "gateway", "hmac")


# ------------------------------------------------------------ rate limiting
class RateLimiter:
    """Token bucket per client key."""

    def __init__(self, per_minute: int) -> None:
        self.rate = per_minute / 60.0
        self.capacity = float(per_minute)
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            if tokens < 1:
                self._buckets[key] = (tokens, now)
                return False
            self._buckets[key] = (tokens - 1, now)
            if len(self._buckets) > 50_000:  # bound memory
                self._buckets.clear()
            return True


if __name__ == "__main__":  # python -m mine_agent.security <password>
    if len(sys.argv) != 2:
        print("usage: python -m mine_agent.security <password>", file=sys.stderr)
        sys.exit(2)
    print(hash_password(sys.argv[1]))
