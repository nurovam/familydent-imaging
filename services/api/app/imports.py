"""Staff uploads remain private until a separate, explicit review."""

import asyncio
import hashlib
import os
import shutil
from contextlib import suppress
from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .common import Context, audit, authenticated, database, mutation, require_role, throttle
from .dicom_validation import CHUNK_SIZE, EXPANDED_LIMIT, INSTANCE_LIMIT, MIB, UPLOAD_LIMIT
from .imaging_storage import job_path, storage, write_private
from .models import DicomImportJob, DicomInstance, Patient, Study
from .notifications import enqueue

router = APIRouter(tags=["imaging imports"])


def job_summary(db: Session, job: DicomImportJob, actor: UUID):
    return {
        "id": str(job.id),
        "study_id": str(job.study_id),
        "state": job.state,
        "error_code": job.error_code,
        "study_uid": job.study_uid,
        "birth_date": db.scalar(select(Patient.birth_date).join(Study).where(Study.id == job.study_id))
        if job.state == "REVIEW"
        else None,
        "dicom_patient_id": job.dicom_patient_id if job.state == "REVIEW" else None,
        "patient_warnings": job.patient_warnings if job.state == "REVIEW" else [],
        "can_resume": job.state == "UPLOADING" and job.created_by == actor,
        "next_chunk": job.next_chunk,
        "frames": db.scalar(select(func.sum(DicomInstance.frames)).where(DicomInstance.job_id == job.id))
        or 0,
        "instances": db.scalar(
            select(func.count()).select_from(DicomInstance).where(DicomInstance.job_id == job.id)
        ),
        "created_at": job.created_at.isoformat(),
    }


QUEUE_LIMIT = 4
STORAGE_LIMIT = 16 * 1024 * MIB
RAW_LIMIT = 32 * MIB
IN_PROGRESS = ("UPLOADING", "QUEUED")


class UploadManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    size: int = Field(gt=0, le=UPLOAD_LIMIT, strict=True)
    kind: Literal["zip", "dicom"]
    hashes: list[Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]] = Field(
        min_length=1, max_length=UPLOAD_LIMIT // CHUNK_SIZE
    )


class UploadProgress(BaseModel):
    id: UUID
    next_chunk: int
    state: Literal["UPLOADING", "QUEUED"]


def progress(job: DicomImportJob):
    return {"id": job.id, "next_chunk": job.next_chunk, "state": job.state}


def expire_stale(db: Session, request: Request):
    for job in db.scalars(
        select(DicomImportJob)
        .where(
            DicomImportJob.state == "UPLOADING",
            DicomImportJob.last_chunk_at <= request.app.state.now() - timedelta(days=1),
        )
        .with_for_update(skip_locked=True)
    ):
        job.state, job.error_code = "FAILED", "UPLOAD_EXPIRED"
        audit(db, request, "import.expired", actor=job.created_by, study=job.study_id, result="failed")


def admission(
    db: Session,
    request: Request,
    ctx: Context,
    study_id: UUID,
    kind: str,
    size: int,
    hashes: str | None = None,
):
    root = storage(request.app.state.settings)
    throttle(db, request, "import", str(ctx.user.id), 20)
    # Do not let a long-running worker stall unrelated uploads or polling.
    study = db.get(Study, study_id, with_for_update={"skip_locked": True, "key_share": True})
    if not study or study.state != "REGISTERED":
        raise HTTPException(409, "STUDY_NOT_REGISTERED")
    db.execute(text("SELECT pg_advisory_xact_lock(736245911)"))
    expire_stale(db, request)
    existing = db.scalar(
        select(DicomImportJob).where(DicomImportJob.study_id == study_id, DicomImportJob.state != "FAILED")
    )
    if existing:
        if (
            existing.state == "UPLOADING"
            and hashes
            and existing.created_by == ctx.user.id
            and existing.kind == kind
            and existing.upload_size == size
            and existing.chunk_hashes == hashes
        ):
            return existing
        raise HTTPException(409, "IMPORT_EXISTS")
    pending = list(db.scalars(select(DicomImportJob).where(DicomImportJob.state.in_(IN_PROGRESS))))
    if len(pending) >= QUEUE_LIMIT:
        raise HTTPException(429, "QUEUE_FULL")
    # Account for inputs, both local copies and ZIP overhead even if all archives expand fully.
    # Counting partial files twice during processing is intentionally conservative.
    sizes = [(j.upload_size or RAW_LIMIT, j.kind) for j in pending] + [(size, kind)]
    expanded = sum(min(n * 100, EXPANDED_LIMIT) if k == "zip" else n for n, k in sizes)
    reserve = sum(n + MIB for n, k in sizes) + 2 * expanded
    used = 0
    for path in root.glob("*/*"):
        try:
            used += path.stat().st_size
        except FileNotFoundError:
            continue  # worker atomically renamed a reserved temporary file
    # The single worker may spool one large entry at a time in the job directory.
    scratch = max((min(n * 100, INSTANCE_LIMIT) for n, k in sizes if k == "zip"), default=0)
    if (
        used + reserve > STORAGE_LIMIT
        or shutil.disk_usage(root).free < reserve + expanded + scratch + 512 * MIB
    ):
        raise HTTPException(507, "LOCAL_STORAGE_LIMIT")
    now = request.app.state.now()
    job = DicomImportJob(
        id=uuid4(),
        study_id=study_id,
        created_by=ctx.user.id,
        created_at=now,
        kind=kind,
        upload_size=size,
        chunk_hashes=hashes,
        state="UPLOADING" if hashes else "QUEUED",
        last_chunk_at=now,
    )
    db.add(job)
    db.flush()
    return job


async def bounded_body(request: Request, limit: int) -> bytes:
    data = bytearray()
    try:
        async with asyncio.timeout(45):
            async for chunk in request.stream():
                if len(data) + len(chunk) > limit:
                    raise HTTPException(413, "UPLOAD_LIMIT")
                data.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "UPLOAD_TIMEOUT") from None
    if not data:
        raise HTTPException(422, "EMPTY_UPLOAD")
    return bytes(data)


@router.post("/api/staff/studies/{study_id}/imports", status_code=202)
async def upload(
    study_id: UUID,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "imaging_staff")
    kind = {"application/dicom": "dicom", "application/zip": "zip"}.get(
        request.headers.get("content-type", "")
    )
    if not kind:
        raise HTTPException(415, "DICOM_OR_ZIP_REQUIRED")
    body = await bounded_body(request, RAW_LIMIT)
    return await run_in_threadpool(save_small, db, request, ctx, study_id, kind, body)


def save_small(db: Session, request: Request, ctx: Context, study_id: UUID, kind: str, body: bytes):
    job = admission(db, request, ctx, study_id, kind, len(body))
    directory = job_path(request.app.state.settings, job.id)
    try:
        directory.mkdir(mode=0o700)
        try:
            write_private(directory / "upload.bin", body)
        except OSError:
            with suppress(OSError):
                (directory / "upload.part").unlink(missing_ok=True)
                directory.rmdir()
            raise
    except OSError:
        raise HTTPException(507, "LOCAL_STORAGE_LIMIT") from None
    audit(db, request, "import.queued", actor=ctx.user.id, study=study_id)
    return job_summary(db, job, ctx.user.id)


@router.post("/api/staff/studies/{study_id}/uploads", status_code=201, response_model=UploadProgress)
def begin(
    study_id: UUID,
    data: UploadManifest,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "imaging_staff")
    if data.kind == "dicom" and data.size > INSTANCE_LIMIT:
        raise HTTPException(413, "INSTANCE_LIMIT")
    if len(data.hashes) != (data.size + CHUNK_SIZE - 1) // CHUNK_SIZE:
        raise HTTPException(422, "INVALID_MANIFEST")
    job = admission(db, request, ctx, study_id, data.kind, data.size, ",".join(data.hashes))
    audit(db, request, "import.upload", actor=ctx.user.id, study=study_id)
    return progress(job)


def owned_upload(db: Session, ctx: Context, study_id: UUID, job_id: UUID, request: Request):
    job = db.get(DicomImportJob, job_id, with_for_update=True)
    if not job or job.study_id != study_id or job.created_by != ctx.user.id:
        raise HTTPException(404, "IMPORT_UNAVAILABLE")
    if job.state != "UPLOADING":
        raise HTTPException(409, "UPLOAD_CLOSED")
    if not job.last_chunk_at or job.last_chunk_at <= request.app.state.now() - timedelta(days=1):
        raise HTTPException(409, "UPLOAD_EXPIRED")
    study = db.get(Study, study_id, with_for_update=True)
    if not study or study.state != "REGISTERED":
        raise HTTPException(409, "STUDY_NOT_REGISTERED")
    return job


@router.post("/api/staff/studies/{study_id}/uploads/{job_id}/cancel")
def cancel(
    study_id: UUID,
    job_id: UUID,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "imaging_staff")
    job = owned_upload(db, ctx, study_id, job_id, request)
    job.state, job.error_code = "FAILED", "UPLOAD_CANCELLED"
    audit(db, request, "import.cancelled", actor=ctx.user.id, study=study_id)
    return {"state": "FAILED"}


@router.put("/api/staff/studies/{study_id}/uploads/{job_id}/chunks/{index}", response_model=UploadProgress)
async def put_chunk(
    study_id: UUID,
    job_id: UUID,
    index: int,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "imaging_staff")
    data = await bounded_body(request, CHUNK_SIZE)
    return await run_in_threadpool(save_chunk, db, request, ctx, study_id, job_id, index, data)


def save_chunk(
    db: Session, request: Request, ctx: Context, study_id: UUID, job_id: UUID, index: int, data: bytes
):
    job = owned_upload(db, ctx, study_id, job_id, request)
    assert job.chunk_hashes and job.upload_size
    if index != job.next_chunk:
        raise HTTPException(409, "CHUNK_ORDER")
    offset = index * CHUNK_SIZE
    if (
        len(data) != min(CHUNK_SIZE, job.upload_size - offset)
        or hashlib.sha256(data).hexdigest() != job.chunk_hashes.split(",")[index]
    ):
        raise HTTPException(422, "CHUNK_MISMATCH")
    directory = job_path(request.app.state.settings, job.id)
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        if shutil.disk_usage(directory).free < len(data) + 512 * MIB:
            raise HTTPException(507, "LOCAL_STORAGE_LIMIT")
        fd = os.open(directory / "upload.bin", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out:
            # Retry overwrites only the uncommitted tail after an interrupted request.
            if out.seek(0, os.SEEK_END) < offset:
                raise HTTPException(409, "UPLOAD_CHANGED")
            out.seek(offset)
            out.write(data)
            out.truncate()
            out.flush()
            os.fsync(out.fileno())
    except OSError:
        raise HTTPException(507, "LOCAL_STORAGE_LIMIT") from None
    job.next_chunk += 1
    job.last_chunk_at = request.app.state.now()
    if offset + len(data) == job.upload_size:
        job.state = "QUEUED"
        audit(db, request, "import.queued", actor=ctx.user.id, study=study_id)
    return progress(job)


@router.get("/api/staff/studies/{study_id}/imports")
def jobs(
    study_id: UUID,
    request: Request,
    ctx: Context = Depends(authenticated),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "imaging_staff")
    if not db.get(Study, study_id):
        raise HTTPException(404, "STUDY_UNAVAILABLE")
    audit(db, request, "import.list", actor=ctx.user.id, study=study_id)
    return [
        job_summary(db, job, ctx.user.id)
        for job in db.scalars(
            select(DicomImportJob)
            .where(DicomImportJob.study_id == study_id)
            .order_by(DicomImportJob.created_at.desc())
            .limit(20)
        )
    ]


@router.post("/api/staff/studies/{study_id}/imports/{job_id}/reject")
def reject_review(
    study_id: UUID,
    job_id: UUID,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "imaging_staff")
    job = db.get(DicomImportJob, job_id, with_for_update=True)
    if not job or job.study_id != study_id:
        raise HTTPException(404, "IMPORT_UNAVAILABLE")
    study = db.get(Study, study_id, with_for_update=True)
    if (
        job.state != "REVIEW"
        or not study
        or study.state != "REGISTERED"
        or not job.study_uid
        or study.dicom_uid != job.study_uid
    ):
        raise HTTPException(409, "IMPORT_NOT_REVIEWABLE")
    # Release unpublished UID reservations atomically. Private bytes retain
    # their existing retention policy and must pass checksum checks on reuse.
    db.execute(delete(DicomInstance).where(DicomInstance.job_id == job.id))
    study.dicom_uid = None
    job.study_uid = job.dicom_patient_id = None
    job.state, job.error_code = "FAILED", "REVIEW_REJECTED"
    audit(db, request, "import.rejected", actor=ctx.user.id, study=study_id)
    return {"state": job.state}


class ConfirmImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: bool = Field(strict=True)
    manual_patient_confirmed: bool = Field(default=False, strict=True)


@router.post("/api/staff/studies/{study_id}/imports/{job_id}/publish")
def publish(
    study_id: UUID,
    job_id: UUID,
    data: ConfirmImport,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "imaging_staff")
    job = db.get(DicomImportJob, job_id, with_for_update=True)
    if not job or job.study_id != study_id:
        raise HTTPException(404, "IMPORT_UNAVAILABLE")
    study = db.get(Study, study_id, with_for_update=True)
    if (
        not data.confirmed
        or job.state != "REVIEW"
        or not study
        or study.state != "REGISTERED"
        or not job.study_uid
        or study.dicom_uid != job.study_uid
        or not job.zip_sha256
    ):
        raise HTTPException(409, "IMPORT_NOT_REVIEWABLE")
    manual = bool(job.patient_warnings)
    if manual != data.manual_patient_confirmed:
        raise HTTPException(409, "PATIENT_REVIEW_REQUIRED")
    patient = db.get(Patient, study.patient_id, with_for_update={"key_share": True})
    if not patient or (not job.dicom_patient_id and "ID_MISSING" not in job.patient_warnings):
        raise HTTPException(409, "PATIENT_MISMATCH")
    if job.dicom_patient_id:
        if patient.dicom_patient_id not in {None, job.dicom_patient_id} or db.scalar(
            select(Patient.id).where(
                Patient.id != patient.id, Patient.dicom_patient_id == job.dicom_patient_id
            )
        ):
            raise HTTPException(409, "PATIENT_MISMATCH")
    if manual:
        # The attestation applies only to this study. Never bind a pseudonym.
        audit(
            db,
            request,
            "import.patient_confirmed_manually",
            actor=ctx.user.id,
            patient=patient.id,
            study=study.id,
        )
    elif patient.dicom_patient_id is None:
        patient.dicom_patient_id = job.dicom_patient_id
        audit(db, request, "patient.dicom_linked", actor=ctx.user.id, patient=patient.id, study=study.id)
    job.state, study.state = "PUBLISHED", "READY"
    enqueue(db, request.app.state.settings, study, request.app.state.now())
    audit(db, request, "import.published", actor=ctx.user.id, study=study.id)
    return {"state": study.state}
