from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID

import pyotp
import pytest
from conftest import login
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditEvent, AuthChallenge, User

CHANGE = "/api/auth/password/change"
NEW = "Synthetic-other-password-42!"


def start(env, client, password=None):
    return client.post(
        "/api/auth/password", json={"email": "doctor@example.test", "password": password or env["password"]}
    )


def issue(env, admin, secret, name="doctor", **extra):
    env["clock"][0] += timedelta(seconds=30)
    payload = {"identity_verified": True, "code": pyotp.TOTP(secret).at(env["clock"][0]), **extra}
    return admin.post(f"/api/admin/users/{env['ids'][name]}/reset-totp", json=payload)


def test_change_password_revokes_all_sessions_and_unfinished_logins(env):
    c = env["client"]
    secret = login(env)
    payload = {"current_password": env["password"], "new_password": NEW}
    with TestClient(env["app"], headers={"Origin": "http://testserver"}) as other:
        env["clock"][0] += timedelta(seconds=30)
        login({**env, "client": other})
        assert start(env, other).status_code == 200
        assert c.post(CHANGE, json=payload, headers={"X-CSRF-Token": "wrong"}).status_code == 403
        assert c.post(CHANGE, json={**payload, "current_password": "wrong"}).status_code == 403
        assert c.post(CHANGE, json={**payload, "new_password": "weak"}).status_code == 422
        assert c.post(CHANGE, json={**payload, "new_password": env["password"]}).status_code == 422
        assert c.post(CHANGE, json=payload).status_code == 204
        assert not c.cookies.get("fd_session")
        assert other.get("/api/auth/me").status_code == 401
        env["clock"][0] += timedelta(seconds=30)
        code = pyotp.TOTP(secret).at(env["clock"][0])
        assert other.post("/api/auth/totp", json={"code": code}).status_code == 401
    assert start(env, c).status_code == 401
    assert start(env, c, NEW).json()["next"] == "verify_totp"
    assert c.post("/api/auth/totp", json={"code": code}).status_code == 200
    with Session(env["engine"]) as db:
        event = db.scalar(select(AuditEvent).where(AuditEvent.action == "auth.password_changed"))
        assert str(event.actor_id) == env["ids"]["doctor"]
        assert NEW not in repr(event.__dict__)


def test_password_change_rate_limit(env):
    login(env, "staff")
    for status in [403] * 5 + [429]:
        assert (
            env["client"].post(CHANGE, json={"current_password": "wrong", "new_password": NEW}).status_code
            == status
        )


def test_recovery_requires_admin_identity_fresh_factor_and_active_other_user(env):
    c = env["client"]
    staff = login(env, "staff")
    assert issue(env, c, staff).status_code == 403
    sec = login(env, "admin")
    assert issue(env, c, sec, identity_verified=False).status_code == 422
    assert issue(env, c, sec, name="admin").status_code == 409
    replay = pyotp.TOTP(sec).at(env["clock"][0])
    assert issue(env, c, sec).status_code == 409  # No enrolled factor yet
    with TestClient(env["app"], headers={"Origin": "http://testserver"}) as doctor:
        login({**env, "client": doctor})
    url = f"/api/admin/users/{env['ids']['doctor']}/reset-totp"
    body = {"identity_verified": True, "code": replay}
    assert c.post(url, json=body, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    env["clock"][0] += timedelta(minutes=1)
    assert c.post(url, json=body).status_code == 403
    assert issue(env, c, sec).status_code == 200
    used = pyotp.TOTP(sec).at(env["clock"][0])
    assert c.post(url, json={**body, "code": used}).status_code == 403
    assert c.post(url.replace("reset-totp", "disable")).status_code == 204
    assert issue(env, c, sec).status_code == 409


def test_lost_phone_one_use_recovery_and_fresh_enrollment(env):
    c = env["client"]
    old = login(env)
    start(env, c)
    with TestClient(env["app"], headers={"Origin": "http://testserver"}) as admin:
        sec = login({**env, "client": admin}, "admin")
        result = issue(env, admin, sec)
        assert result.status_code == 200
        assert result.headers["cache-control"] == "no-store"
        ticket = result.json()["recovery_code"]
        assert len(ticket) >= 16
        assert c.get("/api/auth/me").status_code == 401
        assert c.post("/api/auth/totp", json={"code": pyotp.TOTP(old).at(env["clock"][0])}).status_code == 401
        assert start(env, c).json()["next"] == "recovery"
        assert c.post("/api/auth/totp/enroll").status_code == 409
        assert c.post("/api/auth/totp", json={"code": pyotp.TOTP(old).at(env["clock"][0])}).status_code == 401
        url = "/api/auth/totp/recover"
        assert c.post(url, json={"recovery_code": "wrong"}).status_code == 401
        cookie = c.cookies.get("fd_challenge")

        def recover(_):
            with TestClient(env["app"], headers={"Origin": "http://testserver"}) as client:
                client.cookies.set("fd_challenge", cookie)
                return client.post(url, json={"recovery_code": ticket}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(recover, range(2))) == [204, 401]
        assert c.get("/api/auth/me").status_code == 401
        fresh = c.post("/api/auth/totp/enroll").json()["secret"]
        assert old != fresh
        with TestClient(env["app"], headers={"Origin": "http://testserver"}) as other:
            start(env, other)
            assert other.post(url, json={"recovery_code": ticket}).status_code == 401
            assert other.post("/api/auth/totp/enroll").status_code == 409
        assert (
            c.post("/api/auth/totp", json={"code": pyotp.TOTP(fresh).at(env["clock"][0])}).status_code == 200
        )
        assert c.get("/api/auth/me").status_code == 200
        assert start(env, c).json()["next"] == "verify_totp"
        assert c.post("/api/auth/totp/enroll").status_code == 409
        with Session(env["engine"]) as db:
            user = db.get(User, UUID(env["ids"]["doctor"]))
            assert ticket not in repr(user.__dict__)
            event = db.scalar(select(AuditEvent).where(AuditEvent.action == "account.totp_reset"))
            assert (
                str(event.actor_id) == env["ids"]["admin"]
                and str(event.target_user_id) == env["ids"]["doctor"]
            )
            assert db.scalar(select(AuditEvent).where(AuditEvent.action == "auth.totp_recovered"))
            for table in (AuditEvent, AuthChallenge):
                assert all(ticket not in repr(row.__dict__) for row in db.scalars(select(table)))


@pytest.mark.parametrize("expire", [True, False])
def test_expired_or_replaced_code_never_allows_enrollment(env, expire):
    c = env["client"]
    login(env)
    with TestClient(env["app"], headers={"Origin": "http://testserver"}) as admin:
        sec = login({**env, "client": admin}, "admin")
        ticket = issue(env, admin, sec).json()["recovery_code"]
        if expire:
            env["clock"][0] += timedelta(minutes=16)
        else:
            assert issue(env, admin, sec).status_code == 200
        assert start(env, c).json()["next"] == "recovery"
        assert c.post("/api/auth/totp/recover", json={"recovery_code": ticket}).status_code == 401
        assert c.post("/api/auth/totp/enroll").status_code == 409


def test_interrupted_enrollment_stays_locked_and_reissue_revokes_old_challenge(env):
    c = env["client"]
    login(env)
    with TestClient(env["app"], headers={"Origin": "http://testserver"}) as admin:
        sec = login({**env, "client": admin}, "admin")
        ticket = issue(env, admin, sec).json()["recovery_code"]
        start(env, c)
        url = "/api/auth/totp/recover"
        assert c.post(url, json={"recovery_code": ticket}).status_code == 204
        secret = c.post("/api/auth/totp/enroll").json()["secret"]
        replacement = issue(env, admin, sec).json()["recovery_code"]
        assert (
            c.post("/api/auth/totp", json={"code": pyotp.TOTP(secret).at(env["clock"][0])}).status_code == 401
        )
        assert start(env, c).json()["next"] == "recovery"
        assert c.post(url, json={"recovery_code": replacement}).status_code == 204
        env["clock"][0] += timedelta(minutes=5)
        assert c.post("/api/auth/totp/enroll").status_code == 401
        assert start(env, c).json()["next"] == "recovery"
        assert c.post(url, json={"recovery_code": replacement}).status_code == 401
        assert c.post("/api/auth/totp/enroll").status_code == 409
        assert admin.post(f"/api/admin/users/{env['ids']['doctor']}/disable").status_code == 204
        with Session(env["engine"]) as db:
            user = db.get(User, UUID(env["ids"]["doctor"]))
            assert not user.active and user.recovery_hash is None and user.recovery_until is None


def test_recovery_denials_are_audited_and_rate_limited(env):
    c = env["client"]
    login(env)
    assert issue(env, c, pyotp.random_base32()).status_code == 403
    with Session(env["engine"]) as db:
        event = db.scalar(select(AuditEvent).where(AuditEvent.action == "account.totp_reset"))
        assert event and event.result == "denied" and str(event.actor_id) == env["ids"]["doctor"]
    with TestClient(env["app"], headers={"Origin": "http://testserver"}) as admin:
        sec = login({**env, "client": admin}, "admin")
        ticket = issue(env, admin, sec).json()["recovery_code"]
        url = "/api/auth/totp/recover"
        start(env, c)
        for _ in range(5):
            assert c.post(url, json={"recovery_code": "wrong"}).status_code == 401
        start(env, c)
        assert c.post(url, json={"recovery_code": ticket}).status_code == 429
