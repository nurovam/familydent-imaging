"""Generated data only. Integration uses the disposable DB and real local archive."""

import hashlib
from io import BytesIO
from uuid import UUID
from zipfile import ZipFile

import pytest
from conftest import login
from pydicom import dcmread
from pydicom.dataset import Dataset
from pydicom.uid import (
    ComputedRadiographyImageStorage,
    DigitalIntraOralXRayImageStorageForPresentation,
    DigitalXRayImageStorageForPresentation,
    EnhancedCTImageStorage,
    RLELossless,
)
from sqlalchemy.orm import Session
from test_imaging import publish, queue

from app.dicom_validation import InvalidDicom, read_upload, validate
from app.imaging_storage import job_path
from app.models import DicomImportJob
from app.synthetic_dicom import fixture
from app.worker import process_job


def encode(ds):
    output = BytesIO()
    ds.save_as(output, enforce_file_format=True)
    return output.getvalue()


@pytest.mark.parametrize(
    ("sop", "modality"),
    [
        (ComputedRadiographyImageStorage, "CR"),
        (DigitalIntraOralXRayImageStorageForPresentation, "IO"),
        (DigitalXRayImageStorageForPresentation, "DX"),
    ],
)
def test_projection_profiles(sop, modality):
    ds = dcmread(BytesIO(fixture()))
    ds.Modality = modality
    ds.SOPClassUID = ds.file_meta.MediaStorageSOPClassUID = sop
    assert validate(encode(ds), "SYN-DEMO-001").frames == 1
    ds.Modality = "CT"
    with pytest.raises(InvalidDicom):
        validate(encode(ds), "SYN-DEMO-001")


def enhanced(data):
    ds = dcmread(BytesIO(data))
    ds.SOPClassUID = ds.file_meta.MediaStorageSOPClassUID = EnhancedCTImageStorage
    ds.NumberOfFrames = 2
    ds.PixelData += ds.PixelData[::-1]
    ds.SharedFunctionalGroupsSequence = [Dataset()]
    groups = []
    for z in [0, 2]:
        group = Dataset()
        pos = Dataset()
        pos.ImagePositionPatient = [0, 0, z]
        group.PlanePositionSequence = [pos]
        groups.append(group)
    ds.PerFrameFunctionalGroupsSequence = groups
    return ds


def test_bad_frame_count_and_corrupt_rle():
    ds = enhanced(fixture())
    ds.NumberOfFrames = 1
    with pytest.raises(InvalidDicom):
        validate(encode(ds), "SYN-DEMO-001")
    ds = dcmread(BytesIO(fixture()))
    ds.compress(RLELossless, generate_instance_uid=False)
    assert validate(encode(ds), "SYN-DEMO-001").frames == 1
    ds.PixelData = ds.PixelData[:20] + bytes(len(ds.PixelData) - 20)
    with pytest.raises(InvalidDicom):
        validate(encode(ds), "SYN-DEMO-001")


@pytest.mark.parametrize("compressed", [True, False])
def test_enhanced_ct_frames_and_original(imaging, compressed):
    e = imaging
    ds = enhanced(e["data"][0])
    if compressed:
        ds.compress(RLELossless, generate_instance_uid=False)
    original = encode(ds)
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr("scan.dcm", original)
    e["archive"] = buf.getvalue()
    job = queue(e)
    publish(e, job)
    c = e["client"]
    login(e)
    url = f"/api/imaging/dicom-web/studies/{ds.StudyInstanceUID}/series/{ds.SeriesInstanceUID}/instances/{ds.SOPInstanceUID}/frames/"
    headers = {"Accept": 'multipart/related; type="application/octet-stream"; transfer-syntax=*'}
    first, second = [c.get(url + n, headers=headers) for n in ("1", "2")]
    assert first.status_code == second.status_code == 200
    assert first.content.split(b"\r\n\r\n")[1][:128] != second.content.split(b"\r\n\r\n")[1][:128]
    for n in ["0", "3", "02", "1,2", "-1", "1/2", "99999999"]:
        assert c.get(url + n).status_code == 404
    images = c.get(f"/api/doctor/studies/{e['sid']}/imaging").json()
    assert c.get(images["instances"][0]["url"]).content == original
    login(e, "other")
    assert c.get(url + "2").status_code == 404


def test_large_study_index_is_metadata_only(tmp_path):
    path = tmp_path / "upload.bin"
    ds = dcmread(BytesIO(fixture()))
    ds.Rows = ds.Columns = 512
    ds.PixelData *= 16
    with ZipFile(path, "w") as archive:
        for i in range(260):
            ds.SOPInstanceUID = ds.file_meta.MediaStorageSOPInstanceUID = f"2.25.{i + 1}"
            archive.writestr(f"{i}.dcm", encode(ds))
    assert path.stat().st_size > 130 * 1024**2
    items = read_upload(path, "zip", "SYN-DEMO-001")
    assert len(items) == 260 and all(not hasattr(item, "data") for item in items)


def manifest(data):
    return {
        "size": len(data),
        "kind": "zip",
        "hashes": [hashlib.sha256(data[i : i + 4194304]).hexdigest() for i in range(0, len(data), 4194304)],
    }


def test_chunk_resume_integrity_and_ownership(imaging):
    e = imaging
    c = e["client"]
    root = f"/api/staff/studies/{e['sid']}"
    url = root + "/uploads"
    buf = BytesIO()
    ds = dcmread(BytesIO(e["data"][0]))
    ds.Rows = ds.Columns = 1536
    ds.PixelData *= 144
    with ZipFile(buf, "w") as archive:
        archive.writestr("a.dcm", encode(ds))
    data = buf.getvalue()
    info = manifest(data)
    start = c.post(url, json=info)
    assert start.status_code == 201
    job = start.json()["id"]
    chunk = url + f"/{job}/chunks/"
    assert c.put(chunk + "1", content=data[4194304:]).status_code == 409
    assert c.put(chunk + "0", content=bytes(4194304)).status_code == 422
    assert c.put(chunk + "0", content=data[:4194304]).json()["next_chunk"] == 1
    assert c.post(url, json=manifest(data + b"x")).status_code == 409
    resume = c.post(url, json=info).json()
    assert resume["id"] == job and resume["next_chunk"] == 1
    assert c.put(chunk + "0", content=data[:4194304]).status_code == 409
    assert (
        c.post(root + "/imports", content=data, headers={"Content-Type": "application/zip"}).status_code
        == 409
    )
    login(e, "doctor")
    assert c.put(chunk + "1", content=data[4194304:]).status_code == 403
    from datetime import timedelta

    e["clock"][0] += timedelta(seconds=31)
    login(e, "staff")
    assert c.put(chunk + "1", content=data[4194304:]).json()["state"] == "QUEUED"
    assert c.put(chunk + "1", content=data[4194304:]).status_code == 409
    process_job(e["engine"], e["app"].state.settings, UUID(job))
    publish(e, job)


def test_capacity_refuses_without_staging(imaging, monkeypatch):
    from app import imports

    e = imaging
    c = e["client"]
    url = f"/api/staff/studies/{e['sid']}"
    monkeypatch.setattr(imports, "QUEUE_LIMIT", 0)
    assert c.post(url + "/uploads", json=manifest(e["archive"])).status_code == 429
    monkeypatch.setattr(imports, "QUEUE_LIMIT", 4)
    monkeypatch.setattr(imports, "STORAGE_LIMIT", 1)
    assert (
        c.post(
            url + "/imports", content=e["archive"], headers={"Content-Type": "application/zip"}
        ).status_code
        == 507
    )
    assert not list(job_path(e["app"].state.settings, UUID(e["sid"])).parent.iterdir())


def test_retry_archive_outage(imaging, monkeypatch):
    import httpx

    e = imaging
    with monkeypatch.context() as patch:

        def offline(*args, **kwargs):
            raise httpx.ConnectError("unavailable")

        patch.setattr(httpx.HTTPTransport, "handle_request", offline)
        job = UUID(queue(e))
    with Session(e["engine"]) as db:
        assert db.get(DicomImportJob, job).state == "QUEUED"
    process_job(e["engine"], e["app"].state.settings, job)
    publish(e, str(job))


def test_cancel_expire_and_reject_corrupt_staging(imaging):
    from datetime import timedelta

    from app.worker import expire_uploads

    e = imaging
    c = e["client"]
    url = f"/api/staff/studies/{e['sid']}/uploads"
    data = e["archive"]
    info = manifest(data)
    assert c.post(url, json={**info, "hashes": []}).status_code == 422
    assert c.post(url, json={**info, "size": 1024**3 + 1}).status_code == 422
    job = c.post(url, json=info).json()["id"]
    assert c.post(url + f"/{job}/cancel").status_code == 200
    assert c.put(url + f"/{job}/chunks/0", content=data).status_code == 409
    job = c.post(url, json=info).json()["id"]
    expire_uploads(e["engine"], e["clock"][0] + timedelta(hours=25))
    assert c.put(url + f"/{job}/chunks/0", content=data).status_code == 409
    job = c.post(url, json=info).json()["id"]
    assert c.put(url + f"/{job}/chunks/0", content=data).json()["state"] == "QUEUED"
    path = job_path(e["app"].state.settings, UUID(job)) / "upload.bin"
    path.write_bytes(bytes(len(data)))
    process_job(e["engine"], e["app"].state.settings, UUID(job))
    with Session(e["engine"]) as db:
        assert db.get(DicomImportJob, UUID(job)).error_code == "UPLOAD_CHANGED"


def test_large_study_worker_and_export(imaging, tmp_path):
    import os
    import subprocess
    import sys
    from time import monotonic

    from app.dicom_validation import CHUNK_SIZE

    e = imaging
    c = e["client"]
    path = tmp_path / "generated.zip"
    ds = dcmread(BytesIO(e["data"][0]))
    near_limit = os.getenv("FD_TEST_GIB") == "1"
    count, edge = (510, 1024) if near_limit else (260, 512)
    ds.Rows = ds.Columns = edge
    ds.PixelData *= (edge // 128) ** 2
    expected = set()
    with ZipFile(path, "w") as archive:
        for i in range(1, count + 1):
            ds.SOPInstanceUID = ds.file_meta.MediaStorageSOPInstanceUID = f"{ds.SeriesInstanceUID}.{i}"
            ds.InstanceNumber = i
            ds.ImagePositionPatient = [0, 0, i * 2]
            data = encode(ds)
            expected.add(hashlib.sha256(data).hexdigest())
            archive.writestr(f"{i}.dcm", data)
    size = path.stat().st_size
    url = f"/api/staff/studies/{e['sid']}/uploads"
    started = monotonic()
    with path.open("rb") as stream:
        hashes = [hashlib.sha256(chunk).hexdigest() for chunk in iter(lambda: stream.read(CHUNK_SIZE), b"")]
        job = c.post(url, json={"kind": "zip", "size": size, "hashes": hashes}).json()["id"]
        stream.seek(0)
        for i in range(len(hashes)):
            result = c.put(f"{url}/{job}/chunks/{i}", content=stream.read(CHUNK_SIZE))
            assert result.status_code == 200
        assert result.json()["state"] == "QUEUED"
    uploaded = monotonic()
    subprocess.run(
        [sys.executable, "-m", "app.worker", "--once"],
        check=True,
        timeout=180,
        env={**os.environ, "DATABASE_URL": os.environ["TEST_DATABASE_URL"], "IMAGING_ROOT": str(tmp_path)},
    )
    processed = monotonic()
    publish(e, job)
    login(e)
    images = c.get(f"/api/doctor/studies/{e['sid']}/imaging").json()
    assert len(images["instances"]) == count
    assert c.get(f"/api/imaging/dicom-web/studies/{e['uid']}/metadata").status_code == 200
    if near_limit:
        # Keep test client memory bounded. Verify a Range response and the whole ZIP on disk.
        output = c.get(images["zip_url"], headers={"Range": "bytes=-128"})
        assert output.status_code == 206
        path = tmp_path / job / "originals.bin"
        assert output.headers["content-range"].endswith("/" + str(path.stat().st_size))
        with path.open("rb") as stream:
            stream.seek(-128, 2)
            assert stream.read() == output.content
        source = path
    else:
        output = c.get(images["zip_url"])
        assert output.status_code == 200
        source = BytesIO(output.content)
    with ZipFile(source) as archive:
        assert len(archive.namelist()) == count
        assert {hashlib.sha256(archive.read(n)).hexdigest() for n in archive.namelist()} == expected
    print(
        f"Synthetic bytes={size}, chunks={len(hashes)}, upload={uploaded - started:.2f}s, processing={processed - uploaded:.2f}s, total={monotonic() - started:.2f}s"
    )


def test_foreign_staff_cannot_resume_or_cancel(imaging):
    from app.models import User
    from app.security import hash_password

    e = imaging
    c = e["client"]
    url = f"/api/staff/studies/{e['sid']}/uploads"
    info = manifest(e["archive"])
    job = c.post(url, json=info).json()["id"]
    with Session(e["engine"]) as db, db.begin():
        db.add(
            User(
                role="imaging_staff",
                email="second@example.test",
                display_name="SYNTHETIC SECOND",
                password_hash=hash_password(e["password"]),
            )
        )
    login(e, "second")
    assert c.post(url, json=info).status_code == 409
    assert c.post(url + f"/{job}/cancel").status_code == 404
    assert c.put(url + f"/{job}/chunks/0", content=e["archive"]).status_code == 404
    result = c.get(f"/api/staff/studies/{e['sid']}/imports")
    assert not result.json()[0]["can_resume"]
    assert info["hashes"][0] not in result.text


def test_wrong_modality_and_bounded_retries(imaging, monkeypatch):
    import httpx

    from app.models import Study

    e = imaging
    with Session(e["engine"]) as db, db.begin():
        db.get(Study, UUID(e["sid"])).modality = "OPG"
    bad = UUID(queue(e))
    with Session(e["engine"]) as db, db.begin():
        assert db.get(DicomImportJob, bad).error_code == "MODALITY_MISMATCH"
        db.get(Study, UUID(e["sid"])).modality = "CBCT"

    def offline(*args, **kwargs):
        raise httpx.ConnectError("unavailable")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", offline)
    job = UUID(queue(e))
    for _ in range(2):
        process_job(e["engine"], e["app"].state.settings, job)
    with Session(e["engine"]) as db:
        failed = db.get(DicomImportJob, job)
        assert failed.state == "FAILED" and failed.attempts == 3
        assert db.get(Study, UUID(e["sid"])).state == "REGISTERED"


def test_frame_freshness_uses_existing_connection(imaging):
    from sqlalchemy import event

    e = imaging
    job = queue(e)
    publish(e, job)
    login(e)
    engine = e["app"].state.engine
    peak = []

    @event.listens_for(engine, "checkout")
    def count(*args):
        peak.append(engine.pool.checkedout())

    uid = e["uid"]
    frame = f"/api/imaging/dicom-web/studies/{uid}/series/{uid}.1/instances/{uid}.1.1/frames/1"
    assert (
        e["client"]
        .get(
            frame, headers={"Accept": 'multipart/related; type="application/octet-stream"; transfer-syntax=*'}
        )
        .status_code
        == 200
    )
    assert max(peak) == 1


def test_checksum_failure_has_no_index(imaging, monkeypatch):
    from sqlalchemy import select

    from app import worker
    from app.models import DicomInstance, Study

    e = imaging

    def unreadable(path):
        raise OSError()

    with monkeypatch.context() as patch:
        patch.setattr(worker, "checksum", unreadable)
        job = UUID(queue(e))
    with Session(e["engine"]) as db:
        assert db.get(DicomImportJob, job).state == "FAILED"
        assert not db.get(Study, UUID(e["sid"])).dicom_uid
        assert not db.scalar(select(DicomInstance.id))
    publish(e, queue(e))


def test_unpublished_instances_stay_private(imaging):
    from sqlalchemy import select

    from app.models import DicomInstance

    e = imaging
    job = queue(e)
    publish(e, job)
    with Session(e["engine"]) as db, db.begin():
        failed = DicomImportJob(
            study_id=UUID(e["sid"]),
            created_by=UUID(e["ids"]["staff"]),
            created_at=e["clock"][0],
            kind="zip",
            state="FAILED",
        )
        db.add(failed)
        db.flush()
        item = db.scalar(select(DicomInstance).where(DicomInstance.sop_uid == e["uid"] + ".1.1"))
        item.job_id = failed.id
        iid = item.id
    login(e)
    c = e["client"]
    url = f"/api/doctor/studies/{e['sid']}"
    assert len(c.get(url + "/imaging").json()["instances"]) == 7
    assert c.get(url + f"/instances/{iid}/original").status_code == 404
    uid = e["uid"]
    root = f"/api/imaging/dicom-web/studies/{uid}"
    assert len(c.get(root + "/metadata").json()) == 7
    assert c.get(root + f"/series/{uid}.1/instances/{uid}.1.1/frames/1").status_code == 404


def test_expiry_without_running_worker(imaging):
    from datetime import timedelta

    e = imaging
    c = e["client"]
    url = f"/api/staff/studies/{e['sid']}/uploads"
    info = manifest(e["archive"])
    job = c.post(url, json=info).json()["id"]
    with Session(e["engine"]) as db, db.begin():
        db.get(DicomImportJob, UUID(job)).last_chunk_at -= timedelta(days=1)
    assert c.put(url + f"/{job}/chunks/0", content=e["archive"]).status_code == 409
    assert c.post(url, json=info).json()["id"] != job


def test_legacy_write_failure_leaves_no_partial(imaging, tmp_path, monkeypatch):
    from app import imports

    def fail(path, data):
        path.with_suffix(".part").write_bytes(data[:1])
        raise OSError()

    monkeypatch.setattr(imports, "write_private", fail)
    e = imaging
    assert (
        e["client"]
        .post(
            f"/api/staff/studies/{e['sid']}/imports",
            content=e["archive"],
            headers={"Content-Type": "application/zip"},
        )
        .status_code
        == 507
    )
    assert not list(tmp_path.iterdir())


def test_retry_partially_stored_study_at_quota(imaging, monkeypatch):
    import httpx

    from app import worker

    e = imaging
    real = httpx.HTTPTransport.handle_request

    def lost(self, request):
        response = real(self, request)
        if request.url.path == "/instances":
            response.close()
            raise httpx.ReadError("synthetic response lost")
        return response

    with monkeypatch.context() as patch:
        patch.setattr(httpx.HTTPTransport, "handle_request", lost)
        job = UUID(queue(e))
    used = int(
        httpx.get(e["app"].state.settings.orthanc_url + "/statistics", trust_env=False).json()[
            "TotalDiskSize"
        ]
    )
    monkeypatch.setattr(worker, "ARCHIVE_LIMIT", used + sum(map(len, e["data"][1:])))
    process_job(e["engine"], e["app"].state.settings, job)
    publish(e, str(job))


def test_worker_lock_allows_poll_and_rejects_duplicate_without_wait(imaging, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app import worker

    e = imaging
    c = e["client"]
    url = f"/api/staff/studies/{e['sid']}"
    job = c.post(url + "/imports", content=e["archive"], headers={"Content-Type": "application/zip"}).json()[
        "id"
    ]
    entered, release = Event(), Event()
    original = worker.read_upload

    def pause(*args):
        entered.set()
        assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(worker, "read_upload", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(process_job, e["engine"], e["app"].state.settings, UUID(job))
        try:
            assert entered.wait(5)
            assert pool.submit(c.get, url + "/imports").result(timeout=3).status_code == 200
            assert (
                pool.submit(c.post, url + "/uploads", json=manifest(e["archive"]))
                .result(timeout=3)
                .status_code
                == 409
            )
        finally:
            release.set()
        running.result(timeout=10)
    publish(e, job)


def test_unpublished_metadata_cannot_bypass_json_filter(imaging, monkeypatch):
    import httpx

    e = imaging
    publish(e, queue(e))
    login(e)

    def upstream(self, *args, **kwargs):
        return httpx.Response(
            200, headers={"content-type": "application/dicom+xml"}, content=b"<unexpected/>"
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", upstream)
    url = f"/api/imaging/dicom-web/studies/{e['uid']}/metadata"
    assert e["client"].get(url, headers={"Accept": "application/dicom+xml"}).status_code == 502


def test_single_file_manifest_limit(imaging):
    c = imaging["client"]
    url = f"/api/staff/studies/{imaging['sid']}/uploads"
    data = {"size": 512 * 1024**2, "kind": "dicom", "hashes": ["0" * 64] * 128}
    assert (
        c.post(
            url, json={**data, "size": data["size"] + 1, "hashes": data["hashes"] + ["0" * 64]}
        ).status_code
        == 413
    )
    assert c.post(url, json=data).status_code == 201


def test_single_large_enhanced_ct(imaging, tmp_path):
    """Exercise one >260 MiB instance in the limited child, not a series of small slices."""
    import os
    import subprocess
    import sys
    from zipfile import ZIP_DEFLATED

    from app.dicom_validation import CHUNK_SIZE

    e = imaging
    c = e["client"]
    ds = enhanced(e["data"][0])
    ds.Rows = ds.Columns = 1024
    ds.NumberOfFrames = 131
    groups = []
    for z in range(131):
        group = Dataset()
        pos = Dataset()
        pos.ImagePositionPatient = [0, 0, z * 2]
        group.PlanePositionSequence = [pos]
        groups.append(group)
    ds.PerFrameFunctionalGroupsSequence = groups
    # Append native pixels a frame at a time to keep the test process small.
    del ds.PixelData
    size = 131 * 2 * 1024**2
    prefix = encode(ds) + b"\xe0\x7f\x10\x00OW\x00\x00" + size.to_bytes(4, "little")
    path = tmp_path / "generated.zip"
    digest = hashlib.sha256(prefix)
    from random import Random

    rng = Random(42)
    with (
        ZipFile(path, "w", compression=ZIP_DEFLATED, compresslevel=1) as archive,
        archive.open("volume.dcm", "w") as out,
    ):
        out.write(prefix)
        for _ in range(131):
            frame = rng.randbytes(1024**2) * 2
            digest.update(frame)
            out.write(frame)
    root = f"/api/staff/studies/{e['sid']}"
    with path.open("rb") as stream:
        hashes = [hashlib.sha256(chunk).hexdigest() for chunk in iter(lambda: stream.read(CHUNK_SIZE), b"")]
        start = c.post(root + "/uploads", json={"kind": "zip", "size": path.stat().st_size, "hashes": hashes})
        assert start.status_code == 201, start.text
        job = start.json()["id"]
        stream.seek(0)
        for i in range(len(hashes)):
            assert (
                c.put(f"{root}/uploads/{job}/chunks/{i}", content=stream.read(CHUNK_SIZE)).status_code == 200
            )
    subprocess.run(
        [sys.executable, "-m", "app.worker", "--once"],
        check=True,
        timeout=180,
        env={**os.environ, "DATABASE_URL": os.environ["TEST_DATABASE_URL"], "IMAGING_ROOT": str(tmp_path)},
    )
    status = c.get(root + "/imports").json()[0]
    assert status["state"] == "REVIEW", (status["error_code"], status["state"])
    assert status["frames"] == 131 and status["instances"] == 1
    publish(e, job)
    login(e)
    url = f"/api/imaging/dicom-web/studies/{ds.StudyInstanceUID}/series/{ds.SeriesInstanceUID}/instances/{ds.SOPInstanceUID}/frames/131"
    response = c.get(
        url, headers={"Accept": 'multipart/related; type="application/octet-stream"; transfer-syntax=*'}
    )
    assert response.status_code == 200 and frame in response.content
    images = c.get(f"/api/doctor/studies/{e['sid']}/imaging").json()
    tail = c.get(images["instances"][0]["url"], headers={"Range": "bytes=-256"})
    assert tail.status_code == 206 and tail.content == frame[-256:]
    with ZipFile(tmp_path / job / "originals.bin") as archive:
        with archive.open(archive.namelist()[0]) as src:
            assert hashlib.file_digest(src, "sha256").digest() == digest.digest()


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"Modality": "MR"}, "DICOM_MODALITY_CONFLICT"),
        ({"SOPClassUID": "1.2.840.10008.5.1.4.1.1.4"}, "UNSUPPORTED_SOP_CLASS"),
        ({"NumberOfFrames": 2049}, "FRAME_LIMIT"),
        ({"PhotometricInterpretation": "RGB", "SamplesPerPixel": 3}, "UNSUPPORTED_COLOR"),
        ({"HighBit": 8}, "INVALID_BIT_DEPTH"),
    ],
)
def test_staff_gets_specific_format_reason_without_tag_values(changes, reason):
    ds = dcmread(BytesIO(fixture()))
    for key, value in changes.items():
        setattr(ds, key, value)
    with pytest.raises(InvalidDicom) as error:
        validate(encode(ds), "SYN-DEMO-001")
    assert str(error.value) == reason


def test_transfer_syntax_diagnostic():
    from pydicom.uid import ExplicitVRBigEndian

    ds = dcmread(BytesIO(fixture()))
    ds.file_meta.TransferSyntaxUID = ExplicitVRBigEndian
    output = BytesIO()
    from pydicom import dcmwrite

    dcmwrite(output, ds, enforce_file_format=True)
    with pytest.raises(InvalidDicom, match="^UNSUPPORTED_TRANSFER_SYNTAX$"):
        validate(output.getvalue(), "SYN-DEMO-001")


def test_conflicting_storage_classes():
    from pydicom.uid import CTImageStorage

    body = fixture()
    uid = str(CTImageStorage).encode()
    assert body.count(uid) >= 2
    with pytest.raises(InvalidDicom, match="^DICOM_CLASS_CONFLICT$"):
        validate(body.replace(uid, uid[:-1] + b"4", 1), "SYN-DEMO-001")


def test_failed_format_stays_private_and_identifies_cause(imaging):
    e = imaging
    ds = dcmread(BytesIO(e["data"][0]))
    ds.HighBit = 7
    payload = BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr("not-for-logs.dcm", encode(ds))
    e["archive"] = payload.getvalue()
    job = queue(e)
    root = f"/api/staff/studies/{e['sid']}/imports"
    response = e["client"].get(root)
    status = response.json()[0]
    assert status["state"] == "FAILED" and status["error_code"] == "INVALID_BIT_DEPTH"
    assert status["instances"] == 0 and status["dicom_patient_id"] is None
    assert "not-for-logs" not in response.text and ds.PatientID not in response.text
    assert e["client"].post(root + f"/{job}/publish", json={"confirmed": True}).status_code == 409


@pytest.fixture
def sv1_frame(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    from pydicom.encaps import generate_frames
    from pydicom.uid import JPEGLosslessSV1

    ds = dcmread(BytesIO(fixture()))
    ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 12, 11, 0
    ds.PixelData = bytes([17, 0]) * (ds.Rows * ds.Columns)
    source, target = tmp_path / "input.dcm", tmp_path / "output.dcm"
    source.write_bytes(encode(ds))
    subprocess.run(
        [Path(sys.executable).with_name("gdcmconv"), "-J", source, target],
        check=True,
        timeout=15,
        capture_output=True,
    )
    compressed = dcmread(target)
    assert compressed.file_meta.TransferSyntaxUID == JPEGLosslessSV1
    return next(generate_frames(compressed.PixelData))


def jpeg_volume(data, frames):
    from pydicom.encaps import encapsulate
    from pydicom.uid import JPEGLosslessSV1

    ds = enhanced(data)
    ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 12, 11, 0
    ds.file_meta.TransferSyntaxUID = JPEGLosslessSV1
    ds.PixelData = encapsulate(frames)
    ds["PixelData"].is_undefined_length = True
    return ds


def test_sv1_zip_and_sidecar(imaging, sv1_frame):
    e = imaging
    ds = jpeg_volume(e["data"][0], [sv1_frame] * 2)
    original = encode(ds)
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr("note.TXT", b"unpublished")
        archive.writestr("scan.dcm", original)
    e["archive"] = buf.getvalue()
    job = queue(e)
    publish(e, job)
    login(e)
    c = e["client"]
    url = f"/api/imaging/dicom-web/studies/{ds.StudyInstanceUID}/series/{ds.SeriesInstanceUID}/instances/{ds.SOPInstanceUID}/frames/2"
    assert (
        c.get(
            url, headers={"Accept": 'multipart/related; type="application/octet-stream"; transfer-syntax=*'}
        ).status_code
        == 200
    )
    images = c.get(f"/api/doctor/studies/{e['sid']}/imaging").json()
    assert len(images["instances"]) == 1
    assert c.get(images["instances"][0]["url"]).content == original
    with ZipFile(job_path(e["app"].state.settings, UUID(job)) / "originals.bin") as archive:
        assert len(archive.namelist()) == 1
        assert archive.read(archive.namelist()[0]) == original


def test_sv1_frame_checks_and_budget(sv1_frame):
    from app.dicom_validation import validate_stream

    for invalid in (
        sv1_frame[:-6],
        sv1_frame.replace(b"\xff\xc3", b"\xff\xc0", 1),
        sv1_frame.replace(b"\x00\x80\x00\x80", b"\x00\x80\x00\x81", 1),
        sv1_frame.replace(b"\xff\xda\x00\x08\x01\x01\x00\x01", b"\xff\xda\x00\x08\x01\x01\x00\x02", 1),
    ):
        assert invalid != sv1_frame
        with pytest.raises(InvalidDicom, match="^INVALID_PIXELS$"):
            validate(encode(jpeg_volume(fixture(), [sv1_frame, invalid])), None)
    with pytest.raises(InvalidDicom, match="^INVALID_FRAMES$"):
        validate(encode(jpeg_volume(fixture(), [sv1_frame])), None)
    volume = encode(jpeg_volume(fixture(), [sv1_frame] * 2))
    with pytest.raises(InvalidDicom, match="^PIXEL_LIMIT$"):
        validate_stream(BytesIO(volume), None, remaining=65535)
    with pytest.raises(InvalidDicom, match="^PATIENT_MISMATCH$"):
        validate(volume, "SYN-OTHER")


@pytest.mark.parametrize(
    ("notes", "reason"),
    [
        ({"note.txt": b"x"}, "INVALID_DICOM"),
        ({"../note.txt": b"x"}, "UNSAFE_ARCHIVE"),
        ({"one.TXT": b"x", "two.txt": b"x"}, "SIDECAR_LIMIT"),
        ({"large.txt": bytes(65537)}, "SIDECAR_LIMIT"),
    ],
)
def test_sidecar_is_optional_and_bounded(tmp_path, notes, reason):
    path = tmp_path / "generated.zip"
    with ZipFile(path, "w") as archive:
        for name, body in notes.items():
            archive.writestr(name, body)
    with pytest.raises(InvalidDicom, match=f"^{reason}$"):
        read_upload(path, "zip", None)
