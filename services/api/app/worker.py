"""One isolated local worker, bounded child per import; DB queue is durable."""

import argparse
import hashlib
import os
import re
import resource
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import httpx
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from .config import Settings
from .dicom_validation import CHUNK_SIZE, MIB, InvalidDicom, Validated, originals, read_upload, stream_digest
from .imaging_storage import checksum, job_path, write_private
from .models import AuditEvent, DicomImportJob, DicomInstance, Patient, Study
from .notifications import dispatch_one
from .runtime import local_settings

ARCHIVE_LIMIT = 16 * 1024 * MIB


def event(db: Session, job: DicomImportJob, action: str, result: str = "success"):
    db.add(
        AuditEvent(
            actor_id=job.created_by,
            study_id=job.study_id,
            action=action,
            result=result,
            request_id=str(uuid4()),
            created_at=datetime.now(UTC),
        )
    )


def retry_or_fail(db: Session, job: DicomImportJob, code: str):
    job.attempts += 1
    if job.attempts < 3:
        job.retry_at = datetime.now(UTC) + timedelta(seconds=5 * job.attempts)
        event(db, job, "import.retry", "deferred")
    else:
        job.state, job.error_code = "FAILED", code
        event(db, job, "import.failed", "failed")


def check_capacity(client: httpx.Client, items: list[Validated], job_id: UUID, directory: Path):
    total = sum(item.size for item in items)
    stats = client.get("/statistics")
    stats.raise_for_status()
    used = int(stats.json()["TotalDiskSize"])
    # The second pass may hold one uncompressed ZIP entry on disk.
    free = shutil.disk_usage(directory).free - max(item.size for item in items)
    # Normally a single aggregate check suffices. Near a limit, account for a
    # lost POST response and previous copies only after verifying their hashes.
    needed = total
    local = total
    if used + total > ARCHIVE_LIMIT or free < 3 * total + 513 * MIB:
        for item in items:
            path = directory / f"{uuid5(job_id, item.sop_uid)}.bin"
            if path.exists() and checksum(path) == item.sha256:
                local -= item.size
            found = client.post("/tools/lookup", content=item.sop_uid)
            found.raise_for_status()
            for match in found.json():
                if match["Type"] == "Instance":
                    verify_archived(client, str(match["ID"]), item)
                    needed -= item.size
                    break
    if used + needed > ARCHIVE_LIMIT:
        raise InvalidDicom("ARCHIVE_FULL")
    if free < local + needed + total + 513 * MIB:
        raise InvalidDicom("LOCAL_STORAGE_LIMIT")


def verify_archived(client: httpx.Client, oid: str, item: Validated):
    if not re.fullmatch(r"[0-9a-f-]{40,64}", oid):
        raise InvalidDicom("ARCHIVE_FAILED")
    digest = hashlib.sha256()
    with client.stream("GET", f"/instances/{oid}/file") as original:
        original.raise_for_status()
        for chunk in original.iter_bytes():
            digest.update(chunk)
    if digest.hexdigest() != item.sha256:
        raise InvalidDicom("ARCHIVE_CONFLICT")


def normalized_name(value: str) -> str:
    return " ".join(value.replace("^", " ").split()).casefold()


def check_patient(db: Session, patient: Patient, items: list[Validated]) -> list[str]:
    external = items[0].patient_id
    names = {normalized_name(item.patient_name) for item in items}
    births = {item.birth_date for item in items}
    # Consistency inside the archive is mandatory, including missing values.
    if len(names) != 1 or len(births) != 1:
        raise InvalidDicom("PATIENT_MISMATCH")
    if external:
        if db.scalar(
            select(Patient.id).where(Patient.id != patient.id, Patient.dicom_patient_id == external)
        ):
            raise InvalidDicom("PATIENT_MISMATCH")
        # A first review reserves its ID until staff decide. Missing IDs reserve nothing.
        if db.scalar(
            select(DicomImportJob.id)
            .join(Study)
            .where(
                DicomImportJob.state == "REVIEW",
                ((Study.patient_id == patient.id) & (DicomImportJob.dicom_patient_id != external))
                | ((Study.patient_id != patient.id) & (DicomImportJob.dicom_patient_id == external)),
            )
        ):
            raise InvalidDicom("PATIENT_MISMATCH")

    reasons = []
    if not external:
        reasons.append("ID_MISSING")
    if any(item.identity_removed for item in items):
        reasons.append("DEIDENTIFIED")
    # Legacy profiles without a birth date used an exact, pre-bound ID.
    if not patient.birth_date and external and external == patient.dicom_patient_id:
        return reasons
    name = names.pop()
    birth = births.pop()
    if not name:
        reasons.append("NAME_MISSING")
    elif name != normalized_name(patient.display_name):
        reasons.append("NAME_DIFFERENT")
    if not birth or not patient.birth_date:
        reasons.append("BIRTH_MISSING")
    elif birth != patient.birth_date.strftime("%Y%m%d"):
        reasons.append("BIRTH_DIFFERENT")
    return reasons


def check_archive_identity(client: httpx.Client, item: Validated) -> None:
    # Rejection releases the local reservation, but Orthanc retains the originals.
    # A second PatientID under one Study UID makes WADO retrieval ambiguous.
    response = client.post(
        "/tools/find",
        json={"Level": "Study", "Query": {"StudyInstanceUID": item.study_uid}, "Expand": True, "Limit": 2},
    )
    response.raise_for_status()
    matches = response.json()
    if not isinstance(matches, list):
        raise InvalidDicom("ARCHIVE_FAILED")
    if len(matches) > 1:
        raise InvalidDicom("ARCHIVE_IDENTITY_CONFLICT")
    if matches:
        tags = matches[0]["PatientMainDicomTags"]
        if (tags.get("PatientID") or None) != item.patient_id:
            raise InvalidDicom("ARCHIVE_IDENTITY_CONFLICT")


def process_job(engine, settings: Settings, job_id: UUID):
    with Session(engine) as db, db.begin():
        # Rollback on a process crash leaves QUEUED, and no READY transition is possible.
        job = db.get(DicomImportJob, job_id, with_for_update=True)
        if not job or job.state != "QUEUED":
            return
        study = db.get(Study, job.study_id, with_for_update={"key_share": True})
        assert study is not None
        patient = db.get(Patient, study.patient_id)
        assert patient is not None
        directory = job_path(settings, job.id)
        created = []
        try:
            if study.state != "REGISTERED":
                raise InvalidDicom("STUDY_NOT_REGISTERED")
            source = directory / "upload.bin"
            if job.upload_size is not None and source.stat().st_size != job.upload_size:
                raise InvalidDicom("UPLOAD_CHANGED")
            if job.chunk_hashes:
                with source.open("rb") as upload_stream:
                    for digest in job.chunk_hashes.split(","):
                        if hashlib.sha256(upload_stream.read(CHUNK_SIZE)).hexdigest() != digest:
                            raise InvalidDicom("UPLOAD_CHANGED")
            items = read_upload(source, job.kind, patient.dicom_patient_id)
            warnings = check_patient(db, patient, items)
            modalities = {"CBCT": {"CT"}, "OPG": {"DX", "CR"}}.get(study.modality, {study.modality})
            if any(item.modality not in modalities for item in items):
                raise InvalidDicom("MODALITY_MISMATCH")
            uid = items[0].study_uid
            if study.dicom_uid and study.dicom_uid != uid:
                raise InvalidDicom("STUDY_UID_MISMATCH")
            if db.scalar(select(Study.id).where(Study.dicom_uid == uid, Study.id != study.id)):
                raise InvalidDicom("STUDY_UID_CONFLICT")
            if db.scalar(
                select(DicomInstance.id).where(DicomInstance.sop_uid.in_([i.sop_uid for i in items]))
            ):
                raise InvalidDicom("INSTANCE_UID_CONFLICT")
            # All files have passed validation before any archive call or instance insert.
            # Crash leftovers stay private; a retry may only reuse byte-identical instances.
            with httpx.Client(
                base_url=settings.orthanc_url,
                timeout=httpx.Timeout(60, connect=5),
                trust_env=False,
                follow_redirects=False,
            ) as client:
                zip_path = directory / "originals.bin"
                zip_path.unlink(missing_ok=True)  # Only uncommitted generated output of this queued job
                check_archive_identity(client, items[0])
                check_capacity(client, items, job.id, directory)
                for item, stream in zip(items, originals(source, job.kind), strict=True):
                    if stream_digest(stream) != item.sha256:
                        raise InvalidDicom("UPLOAD_CHANGED")
                    response = client.post(
                        "/instances",
                        content=iter(lambda: stream.read(MIB), b""),
                        headers={"Content-Type": "application/dicom", "Content-Length": str(item.size)},
                    )
                    response.raise_for_status()
                    result = response.json()
                    oid = str(result["ID"])

                    verify_archived(client, oid, item)
                    instance = DicomInstance(
                        id=uuid5(job.id, item.sop_uid),
                        job_id=job.id,
                        study_id=study.id,
                        series_uid=item.series_uid,
                        sop_uid=item.sop_uid,
                        orthanc_id=oid,
                        sha256=item.sha256,
                        size=item.size,
                        frames=item.frames,
                    )
                    created.append(instance)
                    target = directory / f"{instance.id}.bin"
                    if target.exists():
                        if checksum(target) != item.sha256:
                            raise InvalidDicom("ARCHIVE_CONFLICT")
                    else:
                        stream.seek(0)
                        write_private(target, stream)
            # Deterministic archive, originals unchanged; no licensed Viewer or extra files.
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as archive:
                for instance in created:
                    info = zipfile.ZipInfo(str(instance.id) + ".dcm", date_time=(1980, 1, 1, 0, 0, 0))
                    with (directory / f"{instance.id}.bin").open("rb") as src, archive.open(info, "w") as out:
                        shutil.copyfileobj(src, out, length=MIB)
            zip_path.chmod(0o600)
            archive_digest, archive_size = checksum(zip_path), zip_path.stat().st_size
            db.add_all(created)
            # Reserve this UID while awaiting explicit staff review; prevents cross-study races.
            job.patient_warnings = warnings
            job.dicom_patient_id = items[0].patient_id
            job.retry_at = None
            study.dicom_uid = uid
            job.study_uid, job.state = uid, "REVIEW"
            job.zip_sha256, job.zip_size = archive_digest, archive_size
            event(db, job, "import.validated")
        except httpx.HTTPError:
            retry_or_fail(db, job, "ARCHIVE_FAILED")
        except (InvalidDicom, OSError, ValueError, KeyError) as error:
            # No parser/HTTP response body, filenames, or PHI in errors/logs.
            job.state = "FAILED"
            job.error_code = str(error) if isinstance(error, InvalidDicom) else "ARCHIVE_FAILED"
            event(db, job, "import.failed", "failed")


def expire_uploads(engine, now: datetime):
    # Release stalled reservations only. Retention of private bytes is a separate policy.
    with Session(engine) as db, db.begin():
        for job in db.scalars(
            select(DicomImportJob)
            .where(
                DicomImportJob.state == "UPLOADING", DicomImportJob.last_chunk_at <= now - timedelta(hours=24)
            )
            .with_for_update(skip_locked=True)
        ):
            job.state, job.error_code = "FAILED", "UPLOAD_EXPIRED"
            event(db, job, "import.expired", "failed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--job", type=UUID, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.getenv("FD_SYNTHETIC_STAGING") != "true":
        local_settings()
    settings = Settings.from_env()
    engine = create_engine(settings.database_url, hide_parameters=True)
    if args.job:
        # Resource containment supplements file/count/expansion limits, not a sandbox for clinical data.
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CPU, (240, 240))
        process_job(engine, settings, args.job)
        engine.dispose()
        return
    try:
        with engine.connect() as guard:
            if not guard.scalar(text("SELECT pg_try_advisory_lock(736245910)")):
                raise SystemExit("A local imaging worker is already running")
            while True:
                expire_uploads(engine, datetime.now(UTC))
                with Session(engine) as db:
                    job_id = db.scalar(
                        select(DicomImportJob.id)
                        .where(
                            DicomImportJob.state == "QUEUED",
                            DicomImportJob.retry_at.is_(None)
                            | (DicomImportJob.retry_at <= datetime.now(UTC)),
                        )
                        .order_by(DicomImportJob.created_at)
                        .limit(1)
                    )
                if job_id:
                    try:
                        result = subprocess.run(
                            [sys.executable, "-m", "app.worker", "--job", str(job_id)],
                            env={
                                key: value
                                for key, value in os.environ.items()
                                if not key.startswith("FD_SMTP_")
                            },
                            timeout=600,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=False,
                        )
                        failed = result.returncode != 0
                    except subprocess.TimeoutExpired:
                        failed = True
                    if failed:
                        with Session(engine) as db, db.begin():
                            job = db.get(DicomImportJob, job_id, with_for_update=True)
                            if job and job.state == "QUEUED":
                                retry_or_fail(db, job, "WORKER_LIMIT")
                dispatch_one(engine, settings, datetime.now(UTC), os.environ)
                if args.once:
                    break
                time.sleep(1)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
