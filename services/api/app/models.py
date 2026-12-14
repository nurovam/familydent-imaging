from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Entity:
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)


class Clinic(Entity, Base):
    __tablename__ = "clinics"
    name: Mapped[str] = mapped_column(String(160))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class User(Entity, Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('doctor','imaging_staff','platform_admin')", name="user_role"),
        CheckConstraint(
            "(recovery_until IS NULL AND recovery_hash IS NULL) OR "
            "(recovery_until IS NOT NULL AND totp_secret IS NULL)",
            name="user_recovery_state",
        ),
    )
    email: Mapped[str] = mapped_column(String(254), unique=True)
    display_name: Mapped[str] = mapped_column(String(160))
    role: Mapped[str] = mapped_column(String(32))
    password_hash: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    totp_secret: Mapped[str | None] = mapped_column(Text)
    recovery_hash: Mapped[str | None] = mapped_column(String(64))
    recovery_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_totp_counter: Mapped[int] = mapped_column(default=-1)


class Membership(Base):
    __tablename__ = "memberships"
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    clinic_id: Mapped[UUID] = mapped_column(ForeignKey("clinics.id"), primary_key=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Patient(Entity, Base):
    __tablename__ = "patients"
    __table_args__ = (
        UniqueConstraint("dicom_patient_id", name="uq_patient_dicom_id"),
        ForeignKeyConstraint(
            ["referring_doctor_id", "referring_clinic_id"],
            ["memberships.user_id", "memberships.clinic_id"],
            match="FULL",
            name="fk_patient_referral",
        ),
    )
    phone: Mapped[str | None] = mapped_column(String(16))
    referring_doctor_id: Mapped[UUID | None]
    referring_clinic_id: Mapped[UUID | None]
    birth_date: Mapped[date | None] = mapped_column(Date)
    dicom_patient_id: Mapped[str | None] = mapped_column(String(80))
    local_identifier: Mapped[str] = mapped_column(String(80), unique=True)
    display_name: Mapped[str] = mapped_column(String(160))


class Study(Entity, Base):
    __tablename__ = "studies"
    __table_args__ = (CheckConstraint("state IN ('REGISTERED','READY','BLOCKED')", name="study_state"),)
    patient_id: Mapped[UUID] = mapped_column(ForeignKey("patients.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    modality: Mapped[str] = mapped_column(String(16))
    dicom_uid: Mapped[str | None] = mapped_column(String(64), unique=True)
    state: Mapped[str] = mapped_column(String(20), default="REGISTERED")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Assignment(Entity, Base):
    __tablename__ = "assignments"
    __table_args__ = (UniqueConstraint("study_id", "doctor_id", "clinic_id", name="assignment_scope"),)
    study_id: Mapped[UUID] = mapped_column(ForeignKey("studies.id"), index=True)
    doctor_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    clinic_id: Mapped[UUID] = mapped_column(ForeignKey("clinics.id"))
    created_by: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DicomImportJob(Entity, Base):
    __tablename__ = "dicom_import_jobs"
    __table_args__ = (
        CheckConstraint("state IN ('QUEUED','REVIEW','FAILED','PUBLISHED','UPLOADING')", name="import_state"),
        CheckConstraint("kind IN ('dicom','zip')", name="import_kind"),
    )
    study_id: Mapped[UUID] = mapped_column(ForeignKey("studies.id"), index=True)
    created_by: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16), default="QUEUED")
    kind: Mapped[str] = mapped_column(String(8))
    error_code: Mapped[str | None] = mapped_column(String(40))
    study_uid: Mapped[str | None] = mapped_column(String(64))
    dicom_patient_id: Mapped[str | None] = mapped_column(String(80))
    patient_warnings: Mapped[list[str]] = mapped_column(ARRAY(String(32)), server_default="{}")
    zip_sha256: Mapped[str | None] = mapped_column(String(64))
    upload_size: Mapped[int | None] = mapped_column(Integer)
    chunk_hashes: Mapped[str | None] = mapped_column(Text)
    next_chunk: Mapped[int] = mapped_column(Integer, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    last_chunk_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    zip_size: Mapped[int | None] = mapped_column(Integer)


class DicomInstance(Entity, Base):
    __tablename__ = "dicom_instances"
    __table_args__ = (
        CheckConstraint("size > 0", name="instance_size"),
        CheckConstraint("frames BETWEEN 1 AND 2048", name="instance_frames"),
    )
    frames: Mapped[int] = mapped_column(Integer, server_default="1")
    job_id: Mapped[UUID] = mapped_column(ForeignKey("dicom_import_jobs.id"), index=True)
    study_id: Mapped[UUID] = mapped_column(ForeignKey("studies.id"), index=True)
    series_uid: Mapped[str] = mapped_column(String(64), index=True)
    sop_uid: Mapped[str] = mapped_column(String(64), unique=True)
    orthanc_id: Mapped[str] = mapped_column(String(64))
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)


class AuthChallenge(Base):
    __tablename__ = "auth_challenges"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pending_secret: Mapped[str | None] = mapped_column(Text)


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthThrottle(Base):
    __tablename__ = "auth_throttles"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class AuditEvent(Entity, Base):
    __tablename__ = "audit_events"
    target_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    target_clinic_id: Mapped[UUID | None] = mapped_column(ForeignKey("clinics.id"))
    assignment_id: Mapped[UUID | None] = mapped_column(ForeignKey("assignments.id"))
    patient_id: Mapped[UUID | None] = mapped_column(ForeignKey("patients.id"))
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    study_id: Mapped[UUID | None] = mapped_column(ForeignKey("studies.id"))
    action: Mapped[str] = mapped_column(String(64))
    result: Mapped[str] = mapped_column(String(16))
    request_id: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class DoctorNotice(Base):
    __tablename__ = "doctor_notices"
    __table_args__ = (
        CheckConstraint(
            "state IN ('PENDING','SENDING','PREVIEW','SENT','FAILED','UNKNOWN','CANCELLED')",
            name="notice_state",
        ),
        CheckConstraint("attempts BETWEEN 0 AND 3", name="notice_attempts"),
        Index("ix_notice_due", "state", "due_at"),
    )
    assignment_id: Mapped[UUID] = mapped_column(ForeignKey("assignments.id"), primary_key=True)
    delivery_id: Mapped[UUID] = mapped_column(unique=True)
    recipient_digest: Mapped[str] = mapped_column(String(64))
    smtp: Mapped[bool]
    state: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int]
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(32))
