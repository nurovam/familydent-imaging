"""Transactional doctor outbox. No address, clinical fields or message body at rest."""

from collections.abc import Mapping
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from . import mail
from .config import Settings
from .models import Assignment, AuditEvent, Clinic, DicomImportJob, DoctorNotice, Membership, Study, User
from .security import digest


def enqueue(
    db: Session, settings: Settings, study: Study, now: datetime, assignment: Assignment | None = None
) -> None:
    # Both callers serialize on the study. Only a new assignment or first publication can enqueue.
    if study.state != "READY" or not study.dicom_uid:
        return
    query = (
        select(Assignment, User.email)
        .join(User, User.id == Assignment.doctor_id)
        .where(Assignment.study_id == study.id, Assignment.revoked_at.is_(None))
    )
    if assignment is not None:
        query = query.where(Assignment.id == assignment.id)
    for grant, email in db.execute(query):
        notice = db.get(DoctorNotice, grant.id, with_for_update=True)
        if notice is None:
            notice = DoctorNotice(assignment_id=grant.id)
            db.add(notice)
        notice.delivery_id = uuid4()
        notice.recipient_digest = digest(email, settings, "doctor-notice")
        notice.state = "PENDING"
        notice.smtp = settings.doctor_smtp
        notice.due_at = now
        notice.attempts = 0
        notice.error_code = None


def recipient(db: Session, notice: DoctorNotice, settings: Settings) -> str | None:
    email = db.scalar(
        select(User.email)
        .select_from(Assignment)
        .join(User, User.id == Assignment.doctor_id)
        .join(Study, Study.id == Assignment.study_id)
        .join(Clinic, Clinic.id == Assignment.clinic_id)
        .join(Membership, (Membership.user_id == User.id) & (Membership.clinic_id == Clinic.id))
        .join(DicomImportJob, DicomImportJob.study_id == Study.id)
        .where(
            Assignment.id == notice.assignment_id,
            Assignment.revoked_at.is_(None),
            User.active.is_(True),
            User.role == "doctor",
            Clinic.active.is_(True),
            Membership.active.is_(True),
            Study.state == "READY",
            DicomImportJob.state == "PUBLISHED",
            DicomImportJob.study_uid == Study.dicom_uid,
        )
    )
    if not email or digest(email, settings, "doctor-notice") != notice.recipient_digest:
        return None
    return email


def record(db: Session, notice: DoctorNotice, now: datetime, state: str, code: str | None = None) -> None:
    notice.state = state
    notice.error_code = code
    grant = db.get(Assignment, notice.assignment_id)
    assert grant is not None
    db.add(
        AuditEvent(
            action="notice." + state.lower(),
            result="failed" if code else "success",
            request_id=str(notice.delivery_id),
            created_at=now,
            assignment_id=grant.id,
            target_user_id=grant.doctor_id,
            study_id=grant.study_id,
        )
    )


def dispatch_one(engine: Engine, settings: Settings, now: datetime, env: Mapping[str, str]) -> bool:
    with Session(engine) as db, db.begin():
        notice = db.scalar(
            select(DoctorNotice)
            .where(DoctorNotice.state.in_(("PENDING", "SENDING")), DoctorNotice.due_at <= now)
            .order_by(DoctorNotice.due_at, DoctorNotice.assignment_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not notice:
            return False
        if notice.state == "SENDING":
            # A crash may have happened after acceptance. Never replay it automatically.
            record(db, notice, now, "UNKNOWN", "DELIVERY_UNKNOWN")
            return True
        email = recipient(db, notice, settings)
        if not email:
            record(db, notice, now, "CANCELLED")
            return True
        if not notice.smtp:
            record(db, notice, now, "PREVIEW")
            return True
        if not settings.doctor_smtp:
            record(db, notice, now, "CANCELLED", "SMTP_DISABLED")
            return True
        notice.attempts += 1
        notice.due_at = now + timedelta(minutes=5)
        record(db, notice, now, "SENDING")
        delivery_id = notice.delivery_id

    # No database lock during DNS, authentication or delivery.
    def still_allowed() -> bool:
        with Session(engine) as check:
            current = claimed(check, delivery_id)
            return current is not None and recipient(check, current, settings) == email

    code = None
    try:
        mail.deliver(mail.config(env, automatic=True), email, delivery_id, before_send=still_allowed)
    except mail.MailError as error:
        code = str(error)

    with Session(engine) as db, db.begin():
        current = claimed(db, delivery_id)
        if current is None:
            return True
        if code == "TEMPORARY" and current.attempts < 3:
            current.due_at = now + timedelta(seconds=60 if current.attempts == 1 else 300)
            record(db, current, now, "PENDING", code)
        elif code == "ACCESS_CHANGED":
            record(db, current, now, "CANCELLED")
        elif code:
            record(db, current, now, "UNKNOWN" if code == "DELIVERY_UNKNOWN" else "FAILED", code)
        else:
            record(db, current, now, "SENT")
    return True


def claimed(db: Session, delivery_id: UUID) -> DoctorNotice | None:
    return db.scalar(
        select(DoctorNotice)
        .where(DoctorNotice.delivery_id == delivery_id, DoctorNotice.state == "SENDING")
        .with_for_update()
    )
