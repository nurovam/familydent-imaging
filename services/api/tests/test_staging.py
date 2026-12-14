from dataclasses import replace

import pytest
from cryptography.fernet import Fernet

from app.config import Settings


def test_staging_is_an_explicit_synthetic_compose_profile(monkeypatch):
    values = {
        "DATABASE_URL": "postgresql+psycopg://familydent_app@db:5432/familydent_staging",
        "PUBLIC_ORIGIN": "http://127.0.0.1:18080",
        "VIEWER_ORIGIN": "http://127.0.0.1:18081",
        "ORTHANC_URL": "http://orthanc:8042",
        "IMAGING_ROOT": "/srv/imaging",
        "AUTH_KEY": "synthetic-only" * 4,
        "TOTP_KEY": Fernet.generate_key().decode(),
        "DEVELOPMENT": "true",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("FD_SYNTHETIC_STAGING", raising=False)
    with pytest.raises(ValueError):
        Settings.from_env()
    monkeypatch.setenv("FD_SYNTHETIC_STAGING", "true")
    settings = Settings.from_env()
    assert settings.synthetic_staging
    for changes in [
        {"development": False},
        {"doctor_smtp": True},
        {"database_url": settings.database_url.replace("@db:", "@external.invalid:")},
        {"database_url": settings.database_url + "?host=external.invalid"},
        {"database_url": settings.database_url.replace("familydent_staging", "familydent_dev")},
        {"orthanc_url": "http://external.invalid:8042"},
        {"viewer_origin": "http://external.invalid:18081"},
        {"public_origin": "http://0.0.0.0:18080"},
        {"imaging_root": "/mnt/nas"},
    ]:
        with pytest.raises(ValueError):
            replace(settings, **changes)
