from conftest import login
from sqlalchemy.orm import Session

from app.models import Patient, Study, User


def test_staff_search_all_pages_and_literal_query(env):
    c = env["client"]
    login(env, "staff")
    with Session(env["engine"]) as db, db.begin():
        patient = Patient(display_name="Тестовая Фамилия", local_identifier="SYN-900")
        db.add(patient)
        db.flush()
        for i in range(52):
            db.add(
                Study(
                    patient_id=patient.id, title=f"Челюсть {i}", modality="CBCT", created_at=env["clock"][0]
                )
            )
    url = "/api/staff/studies/search"
    for q in ["тестовая", "syn-900", "Челюсть", "cbct"]:
        page = c.post(url, json={"q": q})
        assert page.status_code == 200
        assert page.json()["total"] == 52
    tail = c.post(url + "?offset=50", json={"q": ""}).json()
    assert len(tail["items"]) == 2 and tail["offset"] == 50
    for q in ["%", "_", "unknown"]:
        assert c.post(url, json={"q": q}).json()["total"] == 0
    assert c.post(url, json={"q": "x"}, headers={"X-CSRF-Token": "no"}).status_code == 403
    login(env)
    assert c.post(url, json={"q": ""}).status_code == 403


def test_admin_account_pages(env):
    c = env["client"]
    login(env, "admin")
    with Session(env["engine"]) as db, db.begin():
        for i in range(30):
            db.add(
                User(
                    display_name=f"Test {i}",
                    email=f"x{i:02}@example.test",
                    role="doctor",
                    password_hash="unused",
                )
            )
    url = "/api/admin/users/search"
    page = c.post(url + "?offset=25", json={"q": ""})
    assert page.status_code == 200
    assert page.json()["total"] == 34 and len(page.json()["items"]) == 9
    assert "password_hash" not in page.text and "totp_secret" not in page.text
    assert c.post(url, json={"q": "X29@"}).json()["total"] == 1
    assert c.post(url, json={"q": "%"}).json()["total"] == 0
    login(env, "staff")
    assert c.post(url, json={"q": ""}).status_code == 403
