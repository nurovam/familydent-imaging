from dataclasses import replace
from io import BytesIO
from uuid import UUID, uuid4
from zipfile import ZipFile

import pytest
from conftest import login
from pydicom import dcmread
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditEvent, Patient
from app.synthetic_dicom import fixture
from app.worker import process_job


def create(c):
    response = c.post("/api/staff/patients", json={"display_name": "Тест Анна", "birth_date": "1992-03-04"})
    assert response.status_code == 201
    return response.json()


def study(c, profile):
    return c.post(
        "/api/staff/studies", json={"patient_id": profile["id"], "modality": "CBCT", "title": "Synthetic CT"}
    ).json()["id"]


def test_new_patient_search_and_history(env):
    login(env, "staff")
    c = env["client"]
    first, second = create(c), create(c)
    assert first["local_identifier"] != second["local_identifier"]
    assert (
        c.post("/api/staff/patients", json={"display_name": "Тест", "birth_date": "2099-01-01"}).status_code
        == 422
    )
    assert c.post("/api/staff/patients", json={"display_name": "Тест"}).status_code == 422
    ids = {study(c, first), study(c, first)}
    study(c, second)
    result = c.post("/api/staff/patients/search?limit=1", json={"q": "анна"}).json()
    assert result["total"] == 2 and len(result["items"]) == 1
    assert c.post("/api/staff/patients/search", json={"q": "%"}).json()["total"] == 0
    history = "/api/staff/studies?patient_id=" + first["id"]
    assert {s["id"] for s in c.get(history).json()["items"]} == ids
    for role in ["doctor", "admin"]:
        login(env, role)
        assert c.post("/api/staff/patients/search", json={"q": ""}).status_code == 403
        assert c.get(history).status_code == 403


def send(env, p, ids, name="Тест^Анна", birth="19920304", uid=None, removed=False):
    c = env["client"]
    sid = study(c, p)
    uid = uid or "2.25." + str(uuid4().int)
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        for i, pid in enumerate(ids, 1):
            ds = dcmread(BytesIO(fixture(i, pid, uid)))
            ds.SpecificCharacterSet = "ISO_IR 192"
            ds.PatientName = name[i - 1] if isinstance(name, list) else name
            ds.PatientBirthDate = birth[i - 1] if isinstance(birth, list) else birth
            if pid is None:
                del ds.PatientID
                del ds.PatientName
                del ds.PatientBirthDate
            if removed:
                ds.PatientIdentityRemoved = "YES"
            out = BytesIO()
            ds.save_as(out, enforce_file_format=True)
            archive.writestr(f"{i}.dcm", out.getvalue())
    url = f"/api/staff/studies/{sid}/imports"
    job = c.post(url, content=data.getvalue(), headers={"Content-Type": "application/zip"}).json()["id"]
    process_job(env["engine"], env["app"].state.settings, UUID(job))
    return c.get(url).json()[0], url + f"/{job}/publish"


@pytest.fixture
def profiles(env, tmp_path):
    env["app"].state.settings = replace(env["app"].state.settings, imaging_root=str(tmp_path))
    login(env, "staff")
    return env


def test_bind_only_after_review_and_preserve_scope(profiles):
    e = profiles
    c = e["client"]
    p, other = create(c), create(c)
    job, url = send(e, p, ["SYN-EXTERNAL"] * 2)
    assert job["state"] == "REVIEW" and job["dicom_patient_id"] == "SYN-EXTERNAL"
    with Session(e["engine"]) as db:
        assert db.get(Patient, UUID(p["id"])).dicom_patient_id is None
    assert c.post(url, json={"confirmed": True}).status_code == 200
    with Session(e["engine"]) as db:
        assert db.get(Patient, UUID(p["id"])).dicom_patient_id == "SYN-EXTERNAL"
    assert send(e, p, ["SYN-EXTERNAL"])[0]["state"] == "REVIEW"
    for profile, pid in [(other, "SYN-EXTERNAL"), (p, "SYN-OTHER")]:
        result, link = send(e, profile, [pid])
        assert result["error_code"] == "PATIENT_MISMATCH"
        assert c.post(link, json={"confirmed": True}).status_code == 409


def test_refuse_mixed_identities_even_with_manual_confirmation(profiles):
    e = profiles
    p = create(e["client"])
    for args in [
        (["SYN-A", "SYN-B"],),
        (["", "SYN-B"],),
        (["", ""], ["Тест^Анна", "Тест^Борис"]),
        (["SYN-A"] * 2, "Тест^Анна", ["19920304", "19920305"]),
    ]:
        result, link = send(e, p, *args)
        assert result["state"] == "FAILED" and result["error_code"] == "PATIENT_MISMATCH"
        assert e["client"].post(link, json=MANUAL).status_code == 409


MANUAL = {"confirmed": True, "manual_patient_confirmed": True}


@pytest.mark.parametrize(
    ("fields", "warnings"),
    [
        ({"ids": [None, None]}, ["ID_MISSING", "NAME_MISSING", "BIRTH_MISSING"]),
        ({"ids": [""]}, ["ID_MISSING"]),
        ({"name": ""}, ["NAME_MISSING"]),
        ({"name": "Тест^Борис"}, ["NAME_DIFFERENT"]),
        ({"birth": ""}, ["BIRTH_MISSING"]),
        ({"birth": "19920305"}, ["BIRTH_DIFFERENT"]),
        ({"removed": True}, ["DEIDENTIFIED"]),
    ],
)
def test_manual_review_is_explicit_audited_and_study_only(profiles, fields, warnings):
    e = profiles
    c = e["client"]
    p = create(c)
    job, url = send(e, p, **{"ids": ["SYN-UNVERIFIED"], **fields})
    assert job["state"] == "REVIEW" and job["patient_warnings"] == warnings
    assert "Борис" not in str(job) and "19920305" not in str(job)
    assert c.post(url, json={"confirmed": True}).status_code == 409
    assert c.post(url, json={**MANUAL, "confirmed": False}).status_code == 409
    assert c.post(url, json={**MANUAL, "manual_patient_confirmed": "true"}).status_code == 422
    login(e, "doctor")
    assert c.post(url, json=MANUAL).status_code == 403
    assert c.get(f"/api/doctor/studies/{job['study_id']}/imaging").status_code == 404
    e["clock"][0] = e["clock"][0].replace(second=30)
    login(e, "staff")
    assert c.post(url, json=MANUAL).status_code == 200
    assert c.post(url, json=MANUAL).status_code == 409
    with Session(e["engine"]) as db:
        assert db.get(Patient, UUID(p["id"])).dicom_patient_id is None
        event = db.scalars(
            select(AuditEvent).where(AuditEvent.action == "import.patient_confirmed_manually")
        ).one()
        assert str(event.actor_id) == e["ids"]["staff"]
        assert str(event.patient_id) == p["id"] and str(event.study_id) == job["study_id"]


def test_manual_review_conflict_rechecked_on_publish(profiles):
    e = profiles
    c = e["client"]
    p, other = create(c), create(c)
    job, url = send(e, p, ["SYN-RESERVED"], name="")
    assert job["state"] == "REVIEW"
    assert send(e, other, ["SYN-RESERVED"], birth="")[0]["state"] == "FAILED"
    with Session(e["engine"]) as db, db.begin():
        db.get(Patient, UUID(other["id"])).dicom_patient_id = "SYN-RESERVED"
    assert c.post(url, json=MANUAL).status_code == 409
    assert c.post(url.removesuffix("publish") + "reject").status_code == 200


def test_missing_id_preserves_existing_link_and_rejects_foreign_id(profiles):
    e = profiles
    c = e["client"]
    p = create(c)
    _, url = send(e, p, ["SYN-KNOWN"])
    assert c.post(url, json={"confirmed": True}).status_code == 200
    job, url = send(e, p, [None])
    assert job["state"] == "REVIEW" and not job["dicom_patient_id"]
    assert c.post(url, json=MANUAL).status_code == 200
    with Session(e["engine"]) as db:
        assert db.get(Patient, UUID(p["id"])).dicom_patient_id == "SYN-KNOWN"
    job, url = send(e, p, ["SYN-WRONG"], name="")
    assert job["state"] == "FAILED" and c.post(url, json=MANUAL).status_code == 409


def test_reject_review_releases_patient_study_and_instances(profiles):
    e = profiles
    c = e["client"]
    first, other = create(c), create(c)
    job, publish = send(e, first, ["SYN-REVIEW"])
    assert job["state"] == "REVIEW"
    reject = publish.removesuffix("publish") + "reject"
    assert send(e, other, ["SYN-REVIEW"])[0]["error_code"] == "PATIENT_MISMATCH"
    login(e, "doctor")
    assert c.post(reject).status_code == 403
    e["clock"][0] = e["clock"][0].replace(second=30)
    login(e, "staff")
    assert c.post(reject).status_code == 200
    with Session(e["engine"]) as db:
        event = db.scalar(select(AuditEvent).where(AuditEvent.action == "import.rejected"))
        assert str(event.actor_id) == e["ids"]["staff"]
        assert str(event.study_id) == job["study_id"]
    assert c.post(publish, json={"confirmed": True}).status_code == 409
    assert c.post(reject).status_code == 409
    assert job["birth_date"] == "1992-03-04"
    retry, link = send(e, other, ["SYN-REVIEW"], uid=job["study_uid"])
    assert retry["state"] == "REVIEW"
    assert c.post(link, json={"confirmed": True}).status_code == 200
    assert c.post(link.removesuffix("publish") + "reject").status_code == 409
    assert send(e, first, ["SYN-ANOTHER"])[0]["state"] == "REVIEW"


def test_profile_contacts_are_private_and_not_a_grant(env):
    c = env["client"]
    login(env, "staff")
    url = "/api/staff/patients"
    referral = {"doctor_id": env["ids"]["doctor"], "clinic_id": env["ids"]["clinic"]}
    info = {
        "phone": "+992 (00) 000-00-00",
        "referring_doctor_id": referral["doctor_id"],
        "referring_clinic_id": referral["clinic_id"],
    }
    saved = c.post(url, json={**info, "display_name": "SYNTHETIC TEST", "birth_date": "2000-02-29"})
    assert saved.status_code == 201
    profile = saved.json()
    path = f"{url}/{profile['id']}"
    assert profile["phone"] == "+992000000000"
    assert c.get(path).json() == profile
    assert "phone" not in c.post(url + "/search", json={"q": "test"}).json()["items"][0]
    sid = study(c, profile)
    assert c.get(f"/api/staff/studies/{sid}/assignments").json() == []
    assigned = c.post(
        "/api/staff/studies",
        json={
            "patient_id": profile["id"],
            "modality": "CBCT",
            "title": "Referral",
            "assign_referral": referral,
        },
    )
    assert assigned.status_code == 201
    assert (
        c.put(
            path + "/contacts", json={"phone": None, "referring_doctor_id": None, "referring_clinic_id": None}
        ).status_code
        == 200
    )
    assert c.get(path).json()["phone"] is None
    assert (
        c.post(
            "/api/staff/studies",
            json={
                "patient_id": profile["id"],
                "modality": "CBCT",
                "title": "Stale",
                "assign_referral": referral,
            },
        ).status_code
        == 409
    )
    assert c.get("/api/staff/studies").json()["total"] == 2
    login(env, "doctor")
    studies = c.get("/api/doctor/studies").json()
    assert studies["total"] == 1 and studies["items"][0]["id"] == assigned.json()["id"]
    assert "phone" not in studies["items"][0] and "referring_doctor_id" not in studies["items"][0]
    for role in ["doctor", "admin"]:
        if role == "admin":
            login(env, role)
        assert c.get(path).status_code == 403
        assert c.put(path + "/contacts", json=info).status_code == 403
    with Session(env["engine"]) as db:
        event = db.scalar(select(AuditEvent).where(AuditEvent.action == "patient.contacts_updated"))
        assert str(event.patient_id) == profile["id"] and str(event.actor_id) == env["ids"]["staff"]


def test_validate_profile_phone_and_membership(env):
    login(env, "staff")
    c = env["client"]
    profile = create(c)
    path = f"/api/staff/patients/{profile['id']}/contacts"
    info = {
        "phone": "000 00 00 00",
        "referring_doctor_id": env["ids"]["doctor"],
        "referring_clinic_id": env["ids"]["clinic"],
    }
    assert c.put(path, json=info).status_code == 200
    for changes in [
        {"phone": "123"},
        {"phone": "1234567890123456"},
        {"phone": "phone123456789"},
        {"referring_doctor_id": None},
        {"referring_clinic_id": None},
        {"referring_doctor_id": env["ids"]["staff"]},
        {"referring_clinic_id": str(uuid4())},
    ]:
        assert c.put(path, json={**info, **changes}).status_code == 422
    from app.models import Membership

    with Session(env["engine"]) as db, db.begin():
        db.get(Membership, (UUID(env["ids"]["doctor"]), UUID(env["ids"]["clinic"]))).active = False
    assert c.put(path, json=info).status_code == 422
    assert (
        c.post(
            "/api/staff/studies",
            json={
                "patient_id": profile["id"],
                "modality": "CBCT",
                "title": "Inactive",
                "assign_referral": {"doctor_id": env["ids"]["doctor"], "clinic_id": env["ids"]["clinic"]},
            },
        ).status_code
        == 404
    )
    assert c.get("/api/staff/studies").json()["total"] == 0


def test_rejected_anonymous_uid_cannot_change_archive_identity(profiles):
    e = profiles
    c = e["client"]
    p = create(c)
    job, url = send(e, p, [None])
    assert job["state"] == "REVIEW"
    assert c.post(url.removesuffix("publish") + "reject").status_code == 200
    conflict, publish = send(e, p, ["SYN-CHANGED"], uid=job["study_uid"])
    assert conflict["error_code"] == "ARCHIVE_IDENTITY_CONFLICT"
    assert c.post(publish, json=MANUAL).status_code == 409
    retry, publish = send(e, p, [None], uid=job["study_uid"])
    assert retry["state"] == "REVIEW"
    assert c.post(publish, json=MANUAL).status_code == 200
