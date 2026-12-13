import os

from alembic.config import Config
from sqlalchemy import text

from alembic import command


def test_migration_roundtrip_on_disposable_test_database(engines, env):
    url = os.environ["TEST_ADMIN_DATABASE_URL"]
    assert url.endswith("/familydent_test")
    cfg = Config("alembic.ini")
    cfg.attributes["database_url"] = url
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    command.check(cfg)
    with engines[1].connect() as connection:
        assert connection.scalar(text("SELECT has_table_privilege(current_user, 'audit_events', 'INSERT')"))
        assert not connection.scalar(
            text("SELECT has_table_privilege(current_user, 'audit_events', 'UPDATE')")
        )
        assert not connection.scalar(
            text("SELECT has_table_privilege(current_user, 'audit_events', 'DELETE')")
        )
        assert not connection.scalar(text("SELECT rolsuper FROM pg_roles WHERE rolname=current_user"))


def test_pending_recovery_blocks_downgrade_and_legacy_enrollment(engines, env):
    import pytest
    from sqlalchemy.exc import IntegrityError

    cfg = Config("alembic.ini")
    url = os.environ["TEST_ADMIN_DATABASE_URL"]
    assert url.endswith("/familydent_test")
    cfg.attributes["database_url"] = url
    with engines[1].begin() as conn:
        conn.execute(text("UPDATE users SET recovery_until=now() WHERE role='doctor'"))
    with pytest.raises(RuntimeError, match="Finish pending TOTP recovery"):
        command.downgrade(cfg, "0008")
    with pytest.raises(IntegrityError), engines[1].begin() as conn:
        conn.execute(text("UPDATE users SET totp_secret='synthetic' WHERE role='doctor'"))
