import time

import jwt
import pytest

from mine_agent.config import Settings
from mine_agent.security import (AuthError, DeviceVerifier, Principal, RateLimiter, TokenService, UserStore,
                                 hash_password, sign_payload, verify_password)


def test_password_hash_roundtrip_and_salt():
    h1, h2 = hash_password("s3cret", iterations=1000), hash_password("s3cret", iterations=1000)
    assert h1 != h2  # unique salt
    assert verify_password("s3cret", h1) and not verify_password("wrong", h1)
    assert not verify_password("s3cret", "garbage")


def test_login_lockout(settings):
    users = UserStore(settings)
    for _ in range(settings.max_login_failures):
        with pytest.raises(AuthError):
            users.authenticate("operator", "nope")
    with pytest.raises(AuthError) as exc:
        users.authenticate("operator", "operator-demo-pass")
    assert exc.value.status == 429


def test_jwt_issue_verify_and_rbac(settings):
    svc = TokenService(settings)
    tok = svc.issue(Principal("alice", "viewer", "jwt"))["access_token"]
    p = svc.verify(tok)
    assert p.subject == "alice" and p.role == "viewer"
    p.require("read")
    with pytest.raises(AuthError) as exc:
        p.require("ack")
    assert exc.value.status == 403


def test_jwt_rejects_tampering_expiry_alg_none_and_revocation(settings):
    svc = TokenService(settings)
    good = svc.issue(Principal("alice", "admin", "jwt"))["access_token"]
    forged = jwt.encode({"sub": "x", "role": "admin", "exp": time.time() + 60, "iat": time.time(), "jti": "1",
                         "iss": settings.jwt_issuer, "aud": settings.jwt_audience}, "wrong-key-" + "x" * 32,
                        algorithm="HS256")
    expired = jwt.encode({"sub": "x", "role": "admin", "exp": time.time() - 10, "iat": time.time() - 100,
                          "jti": "2", "iss": settings.jwt_issuer, "aud": settings.jwt_audience},
                         settings.jwt_secret, algorithm="HS256")
    unsigned = jwt.encode({"sub": "x", "role": "admin"}, None, algorithm="none")
    for bad in (forged, expired, unsigned, good[:-3] + "abc"):
        with pytest.raises(AuthError):
            svc.verify(bad)
    svc.revoke(good)
    with pytest.raises(AuthError, match="revoked"):
        svc.verify(good)


def test_hmac_device_signature_and_replay(settings):
    dv = DeviceVerifier(settings)
    key = settings.device_keys["GW-01"]
    body = b'{"gateway_id":"GW-01","readings":[]}'
    ts = str(int(time.time()))
    sig = sign_payload(key, ts, body)
    assert dv.verify("GW-01", ts, sig, body).role == "gateway"
    with pytest.raises(AuthError, match="replay"):
        dv.verify("GW-01", ts, sig, body)
    with pytest.raises(AuthError, match="bad signature"):
        dv.verify("GW-01", ts, sign_payload(key, ts, body + b" "), body)
    old = str(int(time.time()) - 3600)
    with pytest.raises(AuthError, match="stale"):
        dv.verify("GW-01", old, sign_payload(key, old, body), body)
    with pytest.raises(AuthError, match="unknown gateway"):
        dv.verify("GW-99", ts, sig, body)


def test_rate_limiter():
    rl = RateLimiter(per_minute=3)
    assert [rl.allow("ip") for _ in range(4)] == [True, True, True, False]
    assert rl.allow("other-ip")


def test_production_refuses_insecure_defaults(tmp_path):
    with pytest.raises(RuntimeError, match="Insecure production configuration"):
        Settings(env="production").validate_for_production()
    ok = Settings(env="production", jwt_secret="x" * 40, device_keys={"GW-01": "k" * 32},
                  users_json='{"admin": {"role": "admin", "password_hash": "pbkdf2_sha256$1$AA==$AA=="}}')
    ok.validate_for_production()


def test_production_disables_demo_users():
    s = Settings(env="production", jwt_secret="x" * 40, device_keys={"GW-01": "k" * 32})
    with pytest.raises(AuthError):
        UserStore(s).authenticate("admin", "admin-demo-pass")
