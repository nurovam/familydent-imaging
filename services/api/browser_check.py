"""Full real browser flow against disposable test DB; never touches dev accounts."""

import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pyotp
import uvicorn
import zxingcpp
from alembic.config import Config
from PIL import Image
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from alembic import command
from app.config import Settings
from app.main import create_app
from app.models import Base, Clinic, Membership, User
from app.runtime import load_local_env
from app.security import hash_password
from app.synthetic_dicom import fixture

ROOT = Path(__file__).resolve().parents[2]
load_local_env()
assert os.environ["TEST_ADMIN_DATABASE_URL"].endswith("/familydent_test")
cfg = Config("alembic.ini")
cfg.attributes["database_url"] = os.environ["TEST_ADMIN_DATABASE_URL"]
command.upgrade(cfg, "head")
admin_engine = create_engine(os.environ["TEST_ADMIN_DATABASE_URL"], hide_parameters=True)
with admin_engine.begin() as connection:
    connection.execute(
        text("TRUNCATE " + ",".join('"' + t.name + '"' for t in Base.metadata.sorted_tables) + " CASCADE")
    )
admin_engine.dispose()
password = secrets.token_urlsafe(24)
engine = create_engine(os.environ["TEST_DATABASE_URL"], hide_parameters=True)
with Session(engine) as db, db.begin():
    clinic = Clinic(name="SYNTHETIC BROWSER CLINIC")
    db.add(clinic)
    db.flush()
    for name, role in [
        ("staff", "imaging_staff"),
        ("doctor", "doctor"),
        ("other", "doctor"),
        ("admin", "platform_admin"),
    ]:
        user = User(
            email=name + "@example.test",
            display_name="SYNTHETIC " + name,
            role=role,
            password_hash=hash_password(password),
        )
        db.add(user)
        db.flush()
        if role == "doctor":
            db.add(Membership(user_id=user.id, clinic_id=clinic.id))
engine.dispose()
imaging_directory = tempfile.TemporaryDirectory(prefix="familydent-synthetic-browser-")
settings = Settings(
    database_url=os.environ["TEST_DATABASE_URL"],
    totp_key=os.environ["TOTP_KEY"],
    auth_key=os.environ["AUTH_KEY"],
    public_origin="http://127.0.0.1:5174",
    development=True,
    imaging_root=imaging_directory.name,
    orthanc_url=os.getenv("TEST_ORTHANC_URL", Settings.orthanc_url),
    viewer_origin=os.getenv("TEST_VIEWER_ORIGIN", Settings.viewer_origin),
)
app = create_app(settings)
server = uvicorn.Server(
    uvicorn.Config(app, host="127.0.0.1", port=8101, access_log=False, log_level="warning")
)
thread = threading.Thread(target=server.run, daemon=True)
thread.start()
log = open("/tmp/familydent-browser-vite.log", "w")
frontend = subprocess.Popen(
    ["npm", "run", "dev", "--", "--port", "5174", "--strictPort"],
    cwd=ROOT / "apps/web",
    env={**os.environ, "API_PROXY_TARGET": "http://127.0.0.1:8101"},
    start_new_session=True,
    stdout=log,
    stderr=log,
)
try:
    with httpx.Client(trust_env=False, timeout=2) as client:
        for _ in range(60):
            try:
                if client.get("http://127.0.0.1:5174/api/health").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("Test frontend/backend did not become ready")
    with sync_playwright() as p:
        options = {
            "args": [
                "--no-sandbox",
                "--no-proxy-server",
                "--use-gl=angle",
                "--use-angle=swiftshader",
                "--enable-unsafe-swiftshader",
            ]
        }
        if os.getenv("CHROMIUM_PATH"):
            options["executable_path"] = os.environ["CHROMIUM_PATH"]
        browser = p.chromium.launch(**options)
        errors, external = [], []

        totp_keys = {}

        def login(name):
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on(
                "request",
                lambda request: (
                    external.append(request.url)
                    if not request.url.startswith(
                        ("http://127.0.0.1:5174", settings.viewer_origin, "blob:", "data:")
                    )
                    else None
                ),
            )
            page.goto("http://127.0.0.1:5174")
            page.get_by_label("Электронная почта").fill(name + "@example.test")
            page.get_by_label("Пароль", exact=True).fill(password)
            page.get_by_role("button", name="Продолжить", exact=True).click()
            key = page.get_by_label("Ключ настройки TOTP")
            expect(key).to_be_visible()
            secret = key.input_value()
            totp_keys[name] = secret
            if name == "staff":
                page.set_viewport_size({"width": 390, "height": 844})
            qr = page.get_by_role("img", name="QR-код для настройки TOTP", exact=True)
            expect(qr).to_be_visible(timeout=3000)
            decoded = zxingcpp.read_barcodes(Image.open(BytesIO(qr.screenshot())))
            assert len(decoded) == 1, "Enrollment QR could not be decoded"
            uri = urlsplit(decoded[0].text)
            params = parse_qs(uri.query)
            assert uri.scheme == "otpauth" and uri.netloc == "totp", "Unexpected QR protocol"
            assert params.get("secret") == [secret], "QR does not match enrollment key"
            assert params.get("issuer") == ["FamilyDent Imaging"], "Unexpected issuer"
            qr_code = pyotp.parse_uri(decoded[0].text).at(datetime.now(UTC))
            page.get_by_label("Код аутентификатора", exact=True).fill(qr_code)
            page.get_by_role("button", name="Подтвердить вход", exact=True).click()
            expect(page.get_by_role("button", name="Выйти", exact=True, include_hidden=True)).to_be_attached()
            expect(qr).to_have_count(0)
            expect(key).to_have_count(0)
            page.set_viewport_size({"width": 1440, "height": 900})
            return page

        print("Browser checkpoint: MFA staff", flush=True)
        staff = login("staff")
        Path("test-results").mkdir(exist_ok=True)
        new_patient = staff.get_by_role("button", name="Новый пациент", exact=True)
        new_patient.click()
        patient_form = staff.get_by_role("dialog", name="Зарегистрировать пациента", exact=True)
        expect(patient_form.get_by_label("Внутренний ID пациента")).to_have_count(0)
        patient_form.get_by_label("ФИО пациента").fill("Тестовый Пациент")
        birth = patient_form.get_by_label("Дата рождения")
        birth.fill("29.02.2001")
        birth.press("Tab")
        assert not birth.evaluate("el => el.checkValidity()")
        birth.fill("29.02.2000")
        assert birth.evaluate("el => el.checkValidity()")
        birth.fill("")
        birth.press_sequentially("15032000")
        birth.press("Tab")
        assert birth.input_value() == "15.03.2000", "Day, month and year must accept continuous typing"
        phone = patient_form.get_by_label("Телефон")
        phone.fill("+992 (00) 000-00-00")
        doctor_option = "SYNTHETIC doctor · SYNTHETIC BROWSER CLINIC"
        patient_form.get_by_label("Направивший врач").select_option(label=doctor_option)
        for width in (320, 768, 1440):
            staff.set_viewport_size({"width": width, "height": 900})
            assert patient_form.evaluate("el => el.scrollWidth <= el.clientWidth")
            staff.screenshot(path=f"test-results/contacts-{width}.png")
        with staff.expect_response(
            lambda r: r.url.endswith("/staff/patients") and r.request.method == "POST"
        ) as saved:
            patient_form.get_by_role("button", name="Сохранить", exact=True).click()
        assert saved.value.json()["birth_date"] == "2000-03-15"
        code = saved.value.json()["local_identifier"]
        assert code.startswith("FD-")
        profile = staff.get_by_role("dialog", name="Анкета пациента", exact=True)
        expect(profile.get_by_text("Тестовый Пациент", exact=True)).to_be_visible()
        expect(profile.get_by_text("+992000000000", exact=True)).to_be_visible()
        expect(profile.get_by_text(doctor_option, exact=True)).to_be_visible()
        profile.get_by_role("button", name="Изменить контакты и врача").click()
        edit = staff.get_by_role("dialog", name="Контакты и врач")
        edit.get_by_label("Телефон").fill("000 00 00 01")
        edit.get_by_role("button", name="Сохранить", exact=True).click()
        expect(profile.get_by_text("000000001", exact=True)).to_be_visible()
        profile.get_by_role("button", name="Добавить исследование", exact=True).click()
        study_form = staff.get_by_role("dialog", name="Зарегистрировать исследование", exact=True)
        expect(study_form.get_by_text("Тестовый Пациент", exact=True)).to_be_visible()
        expect(study_form.get_by_label("Внутренний ID для выбора записи")).to_have_count(0)
        expect(study_form.get_by_role("checkbox", name="Назначить")).not_to_be_checked()
        study_form.get_by_label("Исследование", exact=True).fill("SYNTHETIC BROWSER STUDY")
        study_form.get_by_role("button", name="Сохранить", exact=True).click()
        expect(profile.get_by_text("SYNTHETIC BROWSER STUDY", exact=True)).to_be_visible()
        staff.keyboard.press("Escape")
        # A late response from a closed form cannot replace a different selected profile.
        pending = []
        staff.route("**/api/staff/patients", lambda route: pending.append(route), times=1)
        new_patient.click()
        patient_form.get_by_label("ФИО пациента").fill("SYNTHETIC DELAYED")
        patient_form.get_by_label("Дата рождения").fill("15.03.2000")
        with staff.expect_request("**/api/staff/patients"):
            patient_form.get_by_role("button", name="Сохранить", exact=True).click()
        staff.keyboard.press("Escape")
        staff.get_by_role("button", name="Пациенты", exact=True).click()
        staff.get_by_label("Поиск по ФИО или номеру анкеты").fill("Пациент")
        staff.get_by_role("button", name="Тестовый Пациент", exact=False).click()
        expect(profile.get_by_text("SYNTHETIC BROWSER STUDY", exact=True)).to_be_visible()
        expect(profile.get_by_text("000000001", exact=True)).to_be_visible()
        with staff.expect_response("**/api/staff/patients") as late:
            pending[0].continue_()
        late.value.finished()
        expect(profile.get_by_text("Тестовый Пациент", exact=True)).to_be_visible()
        for width in (320, 768, 1440):
            staff.set_viewport_size({"width": width, "height": 900})
            assert profile.evaluate("el => el.scrollWidth <= el.clientWidth")
            staff.screenshot(path=f"test-results/patient-{width}.png")
        profile.get_by_role("button", name="SYNTHETIC BROWSER STUDY", exact=False).click()
        assignment_form = staff.locator("section").filter(
            has=staff.get_by_role("heading", name="Назначить врачу", exact=True)
        )
        expect(staff.get_by_role("dialog", name="Назначить врачу", exact=True)).to_be_visible()
        Path("test-results").mkdir(exist_ok=True)
        staff.screenshot(
            path="test-results/staff-before-assignment.png", full_page=True, mask=[staff.locator("input")]
        )
        assignment_form.get_by_role("combobox").select_option(label=doctor_option)
        assignment_form.get_by_role("button", name="Сохранить", exact=True).click()
        expect(assignment_form.get_by_role("button", name="Отозвать", exact=True)).to_be_visible()
        staff.get_by_role("button", name="Закрыть форму", exact=True).click()
        staff.get_by_role("button", name=f"Открыть {code}", exact=True).click()
        staff.get_by_role("button", name="Импорт DICOM", exact=True).click()
        print("Browser checkpoint: upload dialog", flush=True)
        for width in (320, 375, 414, 768, 1440):
            staff.set_viewport_size({"width": width, "height": 900})
            dropzone = staff.locator(".dicom-dropzone")
            expect(dropzone).to_be_visible()
            staff.get_by_label("DICOM или ZIP", exact=True).focus()
            assert dropzone.evaluate("el => getComputedStyle(el).outlineStyle") != "none"
            assert staff.get_by_role("dialog").evaluate("el => el.scrollWidth <= el.clientWidth")
            staff.screenshot(path=f"test-results/upload-picker-{width}.png")
        staff.set_viewport_size({"width": 1440, "height": 900})
        payload = BytesIO()
        from uuid import uuid4

        study_uid = "2.25." + str(uuid4().int)
        # Exercise resume with a >4 MiB study. Only generated pixels are used.
        from pydicom import dcmread

        def process_upload():
            subprocess.run(
                [sys.executable, "-m", "app.worker", "--once"],
                env={
                    **os.environ,
                    "DATABASE_URL": os.environ["TEST_DATABASE_URL"],
                    "PUBLIC_ORIGIN": "http://127.0.0.1:5174",
                    "IMAGING_ROOT": imaging_directory.name,
                    "ORTHANC_URL": settings.orthanc_url,
                },
                check=True,
                timeout=75,
            )

        invalid = dcmread(BytesIO(fixture(1, "SYN-BROWSER-001", study_uid)))
        invalid.HighBit = 7
        output = BytesIO()
        invalid.save_as(output, enforce_file_format=True)
        staff.get_by_label("DICOM или ZIP", exact=True).set_input_files(
            {"name": "invalid.dcm", "mimeType": "application/dicom", "buffer": output.getvalue()}
        )
        staff.get_by_role("button", name="Загрузить на проверку", exact=True).click()
        expect(staff.get_by_text("В очереди на проверку", exact=True)).to_be_visible()
        process_upload()
        reason = staff.get_by_text("Некорректная разрядность пикселей.", exact=False)
        expect(reason).to_be_visible(timeout=10000)
        expect(staff.get_by_role("button", name="Подтвердить исследование")).to_have_count(0)

        # No identity tags: the usual confirmation cannot publish this study by itself.
        anonymous = dcmread(BytesIO(fixture(1, "SYN-BROWSER-001", "2.25." + str(uuid4().int))))
        del anonymous.PatientID
        del anonymous.PatientName
        del anonymous.PatientBirthDate
        output = BytesIO()
        anonymous.save_as(output, enforce_file_format=True)
        staff.get_by_label("DICOM или ZIP", exact=True).set_input_files(
            {"name": "anonymous.dcm", "mimeType": "application/dicom", "buffer": output.getvalue()}
        )
        staff.get_by_role("button", name="Загрузить на проверку", exact=True).click()
        expect(staff.get_by_text("В очереди на проверку", exact=True)).to_be_visible()
        process_upload()
        expect(staff.get_by_text("Нужна ручная сверка", exact=True)).to_be_visible(timeout=10000)
        expect(staff.get_by_text("В DICOM нет PatientID.", exact=False)).to_be_visible()
        publish = staff.get_by_role("button", name="Подтвердить исследование")
        staff.get_by_role("checkbox", name="Я сверил данные с направлением").check()
        expect(publish).to_be_disabled()
        staff.get_by_role("checkbox", name="Я сверил исследование в исходной системе").check()
        expect(publish).to_be_enabled()
        for width in (320, 768, 1440):
            staff.set_viewport_size({"width": width, "height": 900})
            assert staff.get_by_role("dialog").evaluate("el => el.scrollWidth <= el.clientWidth")
            staff.screenshot(path=f"test-results/manual-review-{width}.png")
        staff.once("dialog", lambda dialog: dialog.accept())
        staff.get_by_role("button", name="Отклонить импорт").click()
        expect(staff.get_by_text("Импорт отклонён.", exact=False)).to_be_visible()

        def large_slice(number):
            ds = dcmread(BytesIO(fixture(number, "SYN-BROWSER-001", study_uid)))
            ds.Rows = ds.Columns = 640
            ds.PixelData *= 25
            out = BytesIO()
            ds.save_as(out, enforce_file_format=True)
            return out.getvalue()

        with zipfile.ZipFile(payload, "w") as archive:
            for number in range(1, 9):
                archive.writestr(f"slice-{number}.dcm", large_slice(number))
        staff.get_by_label("DICOM или ZIP", exact=True).set_input_files(
            {"name": "synthetic.zip", "mimeType": "application/zip", "buffer": payload.getvalue()}
        )
        expect(staff.locator(".dicom-dropzone").get_by_text("synthetic.zip", exact=True)).to_be_visible()
        chunks = []
        staff.on("request", lambda r: chunks.append(r.url.rsplit("/", 1)[1]) if "/chunks/" in r.url else None)
        staff.route("**/chunks/1", lambda route: route.abort(), times=1)
        with staff.expect_response(
            lambda r: r.url.endswith("/uploads") and r.request.method == "POST", timeout=6000
        ) as started:
            staff.get_by_role("button", name="Загрузить на проверку", exact=True).click()
        study_id = started.value.url.split("/")[-2]
        expect(
            staff.get_by_text("Передача прервана. Выберите тот же файл и продолжите загрузку.", exact=True)
        ).to_be_visible()
        staff.get_by_role("button", name="Закрыть форму", exact=True).click()
        staff.get_by_role("button", name=f"Открыть {code}", exact=True).click()
        staff.get_by_role("button", name="Импорт DICOM", exact=True).click()
        expect(staff.get_by_text("Загрузка не завершена", exact=True)).to_be_visible()
        for width in (320, 768, 1440):
            staff.set_viewport_size({"width": width, "height": 900})
            assert staff.get_by_role("dialog").evaluate("el => el.scrollWidth <= el.clientWidth")
            staff.screenshot(path=f"test-results/resume-{width}.png")
        staff.get_by_label("DICOM или ZIP", exact=True).set_input_files(
            {"name": "synthetic.zip", "mimeType": "application/zip", "buffer": payload.getvalue()}
        )
        staff.get_by_role("button", name="Продолжить загрузку", exact=True).click()
        expect(staff.get_by_text("В очереди на проверку", exact=True)).to_be_visible()
        expect(reason).to_have_count(0)
        assert chunks == ["0", "1", "1"], "Resume must only transmit the missing part"
        print("Browser checkpoint: worker start", flush=True)
        process_upload()
        expect(staff.get_by_text("Ожидает подтверждения", exact=True)).to_be_visible(timeout=10000)
        print("Browser checkpoint: worker reviewed", flush=True)
        doctor = login("doctor")
        expect(doctor.get_by_role("button", name=f"Открыть {code}", exact=True)).to_be_visible()
        expect(doctor.get_by_role("article", name="Карточка исследования", exact=True)).to_be_visible()
        expect(doctor.get_by_role("region", name="Последние события", exact=True)).to_be_visible()
        doctor.get_by_role("article", name="Карточка исследования", exact=True).get_by_role(
            "button", name="Открыть исследование", exact=True
        ).click()
        expect(doctor.locator("#study-details")).to_be_visible()
        expect(doctor.get_by_text("Исследование открыто", exact=True)).to_be_visible()
        for width in (320, 375, 414, 768, 1440):
            doctor.set_viewport_size({"width": width, "height": 900})
            assert doctor.evaluate("document.documentElement.scrollWidth <= innerWidth")
            doctor.screenshot(path=f"test-results/context-rail-{width}.png", full_page=True)
        doctor.set_viewport_size({"width": 1440, "height": 900})
        doctor.get_by_role("button", name=f"Открыть {code}", exact=True).click()
        expect(doctor.get_by_text("Снимки ещё не подтверждены сотрудником.", exact=False)).to_be_visible()
        assert (
            doctor.context.request.get(f"http://127.0.0.1:5174/api/doctor/studies/{study_id}/imaging").status
            == 404
        )
        expect(staff.get_by_text("PatientID в DICOM: SYN-BROWSER-001", exact=True)).to_be_visible()
        expect(staff.get_by_text("Тестовый Пациент · 15.03.2000", exact=True)).to_be_visible()
        expect(staff.get_by_role("button", name="Отклонить импорт")).to_be_visible()
        expect(staff.get_by_role("checkbox")).not_to_be_checked()
        expect(staff.get_by_text("Нужна ручная сверка", exact=True)).to_have_count(0)
        staff.get_by_role("checkbox").check()
        staff.get_by_role("button", name="Подтвердить исследование", exact=True).click()
        expect(staff.get_by_text("Доступно врачу", exact=True)).to_be_visible()
        for width in (320, 375, 768, 1440):
            staff.set_viewport_size({"width": width, "height": 900})
            assert staff.get_by_role("dialog").evaluate("el => el.scrollWidth <= el.clientWidth")
            staff.screenshot(path=f"test-results/import-{width}.png")
        staff.set_viewport_size({"width": 1440, "height": 900})
        staff.get_by_role("button", name="Закрыть форму", exact=True).click()
        doctor.get_by_role("button", name="Обновить", exact=True).click()
        doctor.get_by_role("button", name=f"Открыть {code}", exact=True).click()
        expect(doctor.get_by_role("link", name="Открыть просмотр", exact=True)).to_be_visible()
        with doctor.expect_download() as received:
            doctor.get_by_role("link", name="Скачать DICOM", exact=True).click()
        import hashlib

        with zipfile.ZipFile(received.value.path()) as archive:
            assert sorted(hashlib.sha256(archive.read(n)).hexdigest() for n in archive.namelist()) == sorted(
                hashlib.sha256(large_slice(n)).hexdigest() for n in range(1, 9)
            )
        print("Browser checkpoint: download verified", flush=True)
        viewer = doctor.context.new_page()
        frames = []
        viewer.on("response", lambda r: frames.append((r.status, r.url)) if "/frames/1" in r.url else None)
        viewer.on("pageerror", lambda error: errors.append(str(error)))
        viewer.on(
            "request",
            lambda r: (
                external.append(r.url)
                if not r.url.startswith((settings.viewer_origin, "blob:", "data:"))
                else None
            ),
        )
        viewer.goto(
            doctor.get_by_role("link", name="Открыть просмотр", exact=True).get_attribute("href"),
            timeout=60000,
        )
        viewer.wait_for_function(
            "performance.getEntriesByType('resource').some(r => r.name.includes('/frames/1'))", timeout=60000
        )
        viewer.locator("canvas").first.wait_for(timeout=30000)
        for text in ("Skip all", "Confirm and hide"):
            button = viewer.get_by_text(text, exact=True)
            if button.count() and button.first.is_visible():
                button.first.click()
        assert any(status == 200 for status, _ in frames), "Protected viewer did not load frames"
        assert "Generated circles" in viewer.locator("body").inner_text()
        assert viewer.locator("canvas").first.evaluate("c => c.width > 0 && c.height > 0")
        viewer.screenshot(path="test-results/protected-viewer.png")
        frame_url = next(url for status, url in frames if status == 200)
        print("Browser checkpoint: viewer rendered", flush=True)
        repeat = browser.new_page()
        repeat.goto("http://127.0.0.1:5174")
        repeat.get_by_label("Электронная почта").fill("doctor@example.test")
        repeat.get_by_label("Пароль", exact=True).fill(password)
        repeat.get_by_role("button", name="Продолжить", exact=True).click()
        expect(repeat.get_by_role("heading", name="Подтвердите вход", exact=True)).to_be_visible()
        expect(repeat.get_by_role("img", name="QR-код для настройки TOTP", exact=True)).to_have_count(0)
        expect(repeat.get_by_label("Ключ настройки TOTP")).to_have_count(0)
        repeat.close()
        other = login("other")
        expect(other.get_by_text("Назначенные исследования не найдены", exact=True)).to_be_visible()
        # Neither another browser nor membership in the same clinic grants study access.
        staff.get_by_role("button", name=f"Открыть {code}", exact=True).click()
        assignment_form.get_by_role("button", name="Отозвать", exact=True).click()
        expect(assignment_form.get_by_text("SYNTHETIC doctor · Отозвано", exact=True)).to_be_visible()
        staff.get_by_role("button", name="Закрыть форму", exact=True).click()
        assert viewer.context.request.get(frame_url).status == 404
        assert (
            viewer.context.request.get(
                f"{settings.viewer_origin}/api/doctor/studies/{study_id}/originals",
                headers={"Range": "bytes=0-127"},
            ).status
            == 404
        )
        viewer.close()
        doctor.get_by_role("button", name="Обновить", exact=True).click()
        expect(doctor.get_by_text("Назначенные исследования не найдены", exact=True)).to_be_visible()
        expect(
            doctor.get_by_role("article", name="Карточка исследования", exact=True).get_by_role("button")
        ).to_have_count(0)
        print("Browser checkpoint: revoke verified", flush=True)
        # Regression: latest eligible study may sit beyond25 blocked rows in the staff register.
        from datetime import timedelta
        from uuid import UUID

        from sqlalchemy import delete

        from app.models import Study

        with Session(app.state.engine) as db, db.begin():
            original = db.get(Study, UUID(study_id))
            blocked = [
                Study(
                    patient_id=original.patient_id,
                    title=f"SYNTHETIC BLOCKED {n}",
                    modality="CBCT",
                    state="BLOCKED",
                    created_at=datetime.now(UTC) + timedelta(days=1),
                )
                for n in range(25)
            ]
            db.add_all(blocked)
            db.flush()
            blocked_ids = [row.id for row in blocked]
        staff.get_by_role("button", name="Обновить", exact=True).click()
        expect(staff.get_by_role("button", name=f"Открыть {code}", exact=True)).to_have_count(25)
        register = staff.locator(".study-register")
        register.get_by_role("button", name="Далее", exact=True).click()
        expect(register.locator("tbody tr")).to_have_count(1)
        register.get_by_role("button", name="Назад", exact=True).click()
        expect(register.locator("tbody tr")).to_have_count(25)
        register.get_by_role("button", name="Далее", exact=True).click()
        expect(register.locator("tbody tr")).to_have_count(1)
        search = staff.get_by_label("Поиск исследований")
        search.fill("SYNTHETIC BLOCKED")
        expect(register.locator("tbody tr")).to_have_count(25)
        expect(register.get_by_role("button", name="Назад", exact=True)).to_have_count(0)
        search.fill("SYNTHETIC BROWSER STUDY")
        expect(register.locator("tbody tr")).to_have_count(1)
        expect(register.locator("tbody")).to_contain_text("SYNTHETIC BROWSER STUDY")
        search.clear()
        expect(register.locator("tbody tr")).to_have_count(25)
        recent = staff.get_by_role("article", name="Карточка исследования", exact=True)
        expect(recent.get_by_role("heading", name="SYNTHETIC BROWSER STUDY", exact=True)).to_be_visible()
        recent.get_by_role("button", name="Открыть исследование", exact=True).click()
        expect(
            staff.get_by_role("dialog").get_by_text(f"SYNTHETIC BROWSER STUDY · {code}", exact=True)
        ).to_be_visible()
        staff.get_by_role("button", name="Импорт DICOM", exact=True).click()
        expect(staff.get_by_role("dialog", name="Импорт DICOM", exact=True)).to_be_visible()
        expect(staff.get_by_text("Доступно врачу", exact=True)).to_be_visible()
        staff.get_by_role("button", name="Закрыть форму", exact=True).click()
        with Session(app.state.engine) as db, db.begin():
            db.execute(delete(Study).where(Study.id.in_(blocked_ids)))
        staff.get_by_role("button", name="Обновить", exact=True).click()
        expect(staff.get_by_role("button", name=f"Открыть {code}", exact=True)).to_have_count(1)
        with Session(app.state.engine) as db, db.begin():
            for i in range(25):
                db.add(
                    User(
                        email=f"z{i:02}@example.test",
                        display_name=f"TEST {i}",
                        role="doctor",
                        password_hash="unused",
                        active=False,
                    )
                )
        admin = login("admin")
        admin.get_by_role("button", name="Далее", exact=True).click()
        expect(admin.get_by_text("z24@example.test", exact=True)).to_be_visible()
        admin.get_by_label("Поиск аккаунтов").fill("doctor@")
        expect(admin.locator("tbody tr")).to_have_count(1)
        expect(admin.get_by_role("heading", name="Команда и доступы", exact=True)).to_be_visible()
        assert admin.context.request.get("http://127.0.0.1:5174/api/doctor/studies").status == 403
        assert admin.get_by_role("dialog").count() == 0
        admin.get_by_role("button", name="Добавить аккаунт", exact=True).click()
        expect(admin.get_by_role("dialog", name="Создать проверенный аккаунт", exact=True)).to_be_visible()
        admin.keyboard.press("Escape")
        expect(admin.get_by_role("dialog")).to_have_count(0)
        expect(admin.get_by_role("button", name="Добавить аккаунт", exact=True)).to_be_focused()
        Path("test-results").mkdir(exist_ok=True)
        doctor.screenshot(path="test-results/doctor.png")
        staff.screenshot(path="test-results/staff.png", full_page=True)
        admin.screenshot(path="test-results/admin.png")
        admin.set_viewport_size({"width": 390, "height": 844})
        admin.screenshot(path="test-results/mobile.png", full_page=True)
        for role, page in (("staff", staff), ("doctor", doctor), ("admin", admin)):
            for width in (320, 360, 375, 390, 414, 430, 600, 768, 820, 1024, 1366, 1440, 1920):
                page.set_viewport_size({"width": width, "height": 900})
                page.evaluate("window.scrollTo(0, 0)")
                button = page.get_by_role("button", name="Выйти", exact=True)
                expect(button).to_be_visible()
                expect(button).to_be_enabled()
                box = button.bounding_box()
                assert box and box["y"] < 90 and box["height"] >= 44, (
                    "Logout must be visible and touch-friendly"
                )
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (
                    f"Overflow: {role}/{width}"
                )
                # Convert resolved OKLCH colors through canvas, then measure WCAG sRGB contrast.
                ratio = button.evaluate("""el => {
                    const style = getComputedStyle(el), c = document.createElement('canvas');
                    c.width = c.height = 1; const ctx = c.getContext('2d');
                    const lum = color => { ctx.fillStyle = color; ctx.fillRect(0,0,1,1);
                        const rgb = [...ctx.getImageData(0,0,1,1).data].slice(0,3).map(v => {
                            const n=v/255; return n<=.04045 ? n/12.92 : ((n+.055)/1.055)**2.4;
                        }); return .2126*rgb[0]+.7152*rgb[1]+.0722*rgb[2]; };
                    const a=lum(style.color), b=lum(style.backgroundColor);
                    return (Math.max(a,b)+.05)/(Math.min(a,b)+.05);
                }""")
                assert ratio >= 4.5, f"Logout contrast: {ratio}"
                page.screenshot(path=f"test-results/{role}-{width}.png", full_page=True)
                if role in ("staff", "admin"):
                    trigger = page.get_by_role(
                        "button", name="Новый пациент" if role == "staff" else "Добавить клинику", exact=True
                    )
                    trigger.click()
                    dialog = page.get_by_role("dialog")
                    expect(dialog).to_be_visible()
                    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth"), (
                        "Dialog horizontal overflow"
                    )
                    assert dialog.bounding_box()["width"] <= width, "Dialog wider than viewport"
                    page.screenshot(path=f"test-results/{role}-dialog-{width}.png")
                    page.keyboard.press("Escape")
                    expect(dialog).to_have_count(0)
                    expect(trigger).to_be_focused()
        print("Browser checkpoint: recovery and password change", flush=True)
        admin.set_viewport_size({"width": 360, "height": 800})
        admin.get_by_role("button", name="Сбросить TOTP").click()
        dialog = admin.get_by_role("dialog")
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        admin.screenshot(path="test-results/recovery-confirm.png")
        dialog.get_by_role("checkbox").check()
        dialog.get_by_label("Код администратора").fill(
            pyotp.TOTP(totp_keys["admin"]).at(datetime.now(UTC), 1)
        )
        dialog.get_by_role("button", name="Выдать код").click()
        recovery_code = dialog.get_by_label("Код восстановления").input_value(timeout=5000)
        dialog.get_by_role("button", name="Готово", exact=True).click()
        expect(dialog).to_have_count(0)
        doctor.set_viewport_size({"width": 360, "height": 800})
        doctor.reload()
        doctor.get_by_label("Электронная почта").fill("doctor@example.test")
        doctor.get_by_label("Пароль", exact=True).fill(password)
        doctor.get_by_role("button", name="Продолжить").click()
        doctor.get_by_label("Код восстановления").fill(recovery_code)
        doctor.get_by_role("button", name="Продолжить").click()
        fresh = doctor.get_by_label("Ключ настройки TOTP").input_value()
        assert fresh != totp_keys["doctor"]
        doctor.get_by_label("Код аутентификатора", exact=True).fill(pyotp.TOTP(fresh).now())
        doctor.get_by_role("button", name="Подтвердить вход").click()
        doctor.get_by_role("button", name="Сменить пароль").click()
        form = doctor.get_by_role("dialog")
        assert form.evaluate("el => el.scrollWidth <= el.clientWidth")
        doctor.screenshot(path="test-results/password-change.png")
        new_password = secrets.token_urlsafe(24)
        form.get_by_label("Текущий пароль").fill(password)
        form.get_by_label("Новый пароль", exact=True).fill(new_password)
        form.get_by_label("Повторите пароль").fill(password)
        form.get_by_role("button", name="Сохранить пароль").click()
        expect(form.get_by_role("alert")).to_have_text("Пароли не совпадают.")
        form.get_by_label("Повторите пароль").fill(new_password)
        form.get_by_role("button", name="Сохранить пароль").click()
        expect(doctor.get_by_role("heading", name="Вход в портал")).to_be_visible()
        expect(doctor.get_by_role("status")).to_have_text("Пароль изменён. Войдите с новым паролем.")
        assert doctor.context.request.get("http://127.0.0.1:5174/api/auth/me").status == 401
        doctor.get_by_label("Электронная почта").fill("doctor@example.test")
        doctor.get_by_label("Пароль", exact=True).fill(new_password)
        doctor.get_by_role("button", name="Продолжить").click()
        doctor.get_by_label("Код аутентификатора", exact=True).fill(
            pyotp.TOTP(fresh).at(datetime.now(UTC), 1)
        )
        doctor.get_by_role("button", name="Подтвердить вход").click()
        expect(doctor.get_by_role("heading", name="Мои исследования")).to_be_visible()
        # A failed logout keeps the button usable; successful keyboard activation revokes the session.
        other.set_viewport_size({"width": 375, "height": 844})
        other.route(
            "**/api/auth/logout", lambda route: route.fulfill(status=503, json={"code": "UNAVAILABLE"})
        )
        exit_button = other.get_by_role("button", name="Выйти", exact=True)
        exit_button.click()
        expect(other.get_by_role("alert")).to_be_visible()
        expect(exit_button).to_be_enabled()
        other.unroute("**/api/auth/logout")
        exit_button.focus()
        exit_button.press("Tab")
        other.keyboard.press("Shift+Tab")
        expect(exit_button).to_be_focused()
        assert exit_button.evaluate("el => getComputedStyle(el).outlineStyle") != "none"
        exit_button.press("Enter")
        expect(other.get_by_role("heading", name="Вход в портал", exact=True)).to_be_visible()
        assert other.context.request.get("http://127.0.0.1:5174/api/auth/me").status == 401
        assert not errors, errors
        assert not external, external
        browser.close()
        print(
            "PASS browser: password/TOTP, upload/worker/review, protected OHIF frames, byte-exact ZIP, doctor isolation, frame/Range revoke, admin denied; external requests 0"
        )
except Exception as error:
    # Playwright assertion snapshots can include enrollment keys; never log those.
    lines = [
        frame.lineno for frame in traceback.extract_tb(error.__traceback__) if frame.filename == __file__
    ]
    raise RuntimeError(
        f"Synthetic browser check failed ({type(error).__name__}) at lines {lines}. Page snapshot withheld."
    ) from None
finally:
    os.killpg(frontend.pid, signal.SIGTERM)
    try:
        frontend.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(frontend.pid, signal.SIGKILL)
    log.close()
    server.should_exit = True
    thread.join(timeout=10)
    app.state.engine.dispose()
    imaging_directory.cleanup()
