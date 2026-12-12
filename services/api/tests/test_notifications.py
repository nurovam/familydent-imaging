"""Automatic notifications, with a disposable DB, archive and local-only SMTP."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_imaging import publish, queue
from test_smtp import server

from app import mail, notifications
from app.models import AuditEvent, Clinic, DoctorNotice, Membership, Study, User


def notices(e):
    with Session(e["engine"]) as db:
        return list(db.scalars(select(DoctorNotice)))


def dispatch(e, seconds=0, env=None):
    return notifications.dispatch_one(
        e["engine"], e["app"].state.settings, e["clock"][0] + timedelta(seconds=seconds), env or {}
    )


def assign(e, doctor="doctor"):
    return e["client"].post(
        f"/api/staff/studies/{e['sid']}/assignments",
        json={"doctor_id": e["ids"][doctor], "clinic_id": e["ids"]["clinic"]},
    )


def revoke(e):
    assert e["client"].post(f"/api/staff/assignments/{e['aid']}/revoke").status_code == 204


def enable(e):
    e["app"].state.settings = replace(e["app"].state.settings, doctor_smtp=True)


def test_preview_only_after_ready_and_assignment(imaging, monkeypatch):
    e = imaging
    monkeypatch.setattr(mail, "deliver", lambda *a, **kw: pytest.fail("unexpected SMTP"))
    job = queue(e)
    assert not notices(e)
    publish(e, job)
    assert assign(e).status_code == 409
    assert len(notices(e)) == 1
    enable(e)  # Existing previews must never be sent by enabling SMTP later.
    assert dispatch(e)
    assert not dispatch(e)
    assert notices(e)[0].state == "PREVIEW"
    assert assign(e, "other").status_code == 201
    assert len(notices(e)) == 2
    assert dispatch(e)
    assert {n.state for n in notices(e)} == {"PREVIEW", "FAILED"}


def test_publish_before_assignment_and_regrant(imaging):
    e = imaging
    revoke(e)
    publish(e, queue(e))
    assert not notices(e)
    assert assign(e).status_code == 201
    first = notices(e)[0].delivery_id
    revoke(e)
    assert assign(e).status_code == 201
    assert len(notices(e)) == 1 and notices(e)[0].delivery_id != first
    assert dispatch(e)
    assert not dispatch(e)


@pytest.mark.parametrize("reason", ["email", "account", "membership", "clinic", "blocked", "revoke"])
def test_cancel_before_delivery(imaging, reason, monkeypatch):
    e = imaging
    enable(e)
    publish(e, queue(e))
    doctor, clinic = UUID(e["ids"]["doctor"]), UUID(e["ids"]["clinic"])
    if reason == "revoke":
        revoke(e)
    else:
        with Session(e["engine"]) as db, db.begin():
            if reason == "email":
                db.get(User, doctor).email = "replacement@example.test"
            elif reason == "account":
                db.get(User, doctor).active = False
            elif reason == "membership":
                db.get(Membership, (doctor, clinic)).active = False
            elif reason == "clinic":
                db.get(Clinic, clinic).active = False
            else:
                db.get(Study, UUID(e["sid"])).state = "BLOCKED"
    monkeypatch.setattr(mail, "deliver", lambda *a, **kw: pytest.fail("unexpected SMTP"))
    dispatch(e)
    assert notices(e)[0].state == "CANCELLED"


def test_real_smtp_once_and_safe_audit(imaging, smtp_cert):
    e = imaging
    enable(e)
    publish(e, queue(e))
    with server(smtp_cert) as (env, commands, received), ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: dispatch(e, env=env), range(2))) == [False, True]
    assert len(received) == 1
    msg = BytesParser(policy=policy.default).parsebytes(received[0])
    assert msg["To"] == "doctor@example.test"
    assert msg.get_content().strip() == mail.BODY
    assert all(
        value.encode() not in received[0]
        for value in (e["uid"], e["sid"], e["aid"], "SYN-IMPORT-001", "synthetic-only")
    )
    notice = notices(e)[0]
    assert notice.state == "SENT" and notice.attempts == 1 and "example.test" not in repr(vars(notice))
    with Session(e["engine"]) as db:
        event = db.scalars(select(AuditEvent).where(AuditEvent.action == "notice.sent")).one()
        assert str(event.assignment_id) == e["aid"] and str(event.target_user_id) == e["ids"]["doctor"]


def test_retry_limit_and_uncertain_delivery(imaging, monkeypatch):
    e = imaging
    enable(e)
    publish(e, queue(e))
    ids = []

    def failure(box, recipient, delivery_id, *, before_send):
        assert before_send()
        ids.append(delivery_id)
        raise mail.MailError("TEMPORARY" if len(ids) <= 3 else "DELIVERY_UNKNOWN")

    monkeypatch.setattr(mail, "deliver", failure)
    env = {
        "FD_SMTP_ENABLED": "true",
        "FD_SMTP_HOST": "localhost",
        "FD_SMTP_USER": "box@example.test",
        "FD_SMTP_PASSWORD": "test",
    }
    assert dispatch(e, 0, env)
    assert not dispatch(e, 1, env)
    assert dispatch(e, 60, env) and dispatch(e, 360, env)
    assert not dispatch(e, 900, env)
    assert len(set(ids)) == 1 and notices(e)[0].state == "FAILED"
    revoke(e)
    assert assign(e).status_code == 201
    assert dispatch(e, 0, env) and not dispatch(e, 900, env)
    assert notices(e)[0].state == "UNKNOWN" and len(ids) == 4


def test_access_revoked_during_smtp_login(imaging, smtp_cert):
    e = imaging
    enable(e)
    publish(e, queue(e))
    with server(smtp_cert, on_auth=lambda: revoke(e)) as (env, commands, received):
        assert dispatch(e, env=env)
    assert "AUTH" in commands and "MAIL" not in commands and not received
    assert notices(e)[0].state == "CANCELLED"


def test_worker_once_receives_transient_refusal(imaging, smtp_cert):
    import os
    import subprocess
    import sys

    e = imaging
    enable(e)
    publish(e, queue(e))
    with Session(e["engine"]) as db, db.begin():
        db.get(DoctorNotice, UUID(e["aid"])).due_at = datetime.now(UTC) - timedelta(seconds=1)
    with server(smtp_cert, rcpt_error=True) as (env, commands, received):
        subprocess.run(
            [sys.executable, "-m", "app.worker", "--once"],
            check=True,
            timeout=25,
            env={
                **os.environ,
                **env,
                "FD_DOCTOR_SMTP": "true",
                "DATABASE_URL": os.environ["TEST_DATABASE_URL"],
                "IMAGING_ROOT": e["app"].state.settings.imaging_root,
            },
        )
    assert "RCPT" in commands and not received
    assert notices(e)[0].state == "PENDING" and notices(e)[0].attempts == 1


def test_stale_delivery_is_not_replayed(imaging):
    e = imaging
    enable(e)
    publish(e, queue(e))
    with Session(e["engine"]) as db, db.begin():
        db.get(DoctorNotice, UUID(e["aid"])).state = "SENDING"
    assert dispatch(e)
    assert notices(e)[0].state == "UNKNOWN" and not dispatch(e)
