"""Deployment mail settings, using only private temporary files and loopback."""

import socket
from pathlib import Path

import pytest
from test_smtp import server

from app import mail
from app.config import Settings

EXAMPLE = Path(__file__).resolve().parents[3] / "infra/production/mail.example.toml"


def configure(tmp_path, *, smtp=None, automatic=False):
    secret = tmp_path / "smtp_password"
    secret.write_text("synthetic-only\n")
    secret.chmod(0o600)
    path = tmp_path / "mail.toml"
    content = (
        EXAMPLE.read_text()
        .replace('host = ""', 'host = "127.0.0.1"')
        .replace('user = ""', 'user = "box@example.test"')
    )
    content = content.replace("/run/secrets/familydent_smtp_password", str(secret))
    if automatic:
        content = content.replace("doctor_smtp = false", "doctor_smtp = true")
    if smtp:
        content = (
            content.replace("enabled = false", "enabled = true")
            .replace("port = 587", "port = " + smtp["FD_SMTP_PORT"])
            .replace('ca_file = ""', f'ca_file = "{smtp["FD_SMTP_CA_FILE"]}"')
        )
    path.write_text(content)
    return path, secret


def test_preflight_is_offline_and_reminds_before_release(tmp_path, monkeypatch, capsys):
    path, secret = configure(tmp_path)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: pytest.fail("unexpected network"))
    assert mail.run(["validate", "--config", str(path)], {}) == 0
    assert mail.run(["check"], {"FD_MAIL_CONFIG": str(path)}) == 1
    assert mail.run(["validate", "--config", str(EXAMPLE)], {}) == 1
    captured = capsys.readouterr()
    assert "перед релизом" in captured.out.lower() and "текст" in captured.out.lower()
    assert "SMTP_DISABLED" in captured.err
    assert (
        "synthetic-only" not in captured.out + captured.err
        and "example.test" not in captured.out + captured.err
    )


def test_config_shared_by_api_worker_and_cli_without_sharing_password(tmp_path, smtp_cert, monkeypatch, env):
    with server(smtp_cert) as (smtp, commands, received):
        path, secret = configure(tmp_path, smtp=smtp, automatic=True)
        config = {"FD_MAIL_CONFIG": str(path)}
        assert mail.run(["check"], config) == 0
        assert mail.config(config).password == "synthetic-only"
        assert mail.config(config).port == int(smtp["FD_SMTP_PORT"])
    assert "AUTH" in commands and not received
    secret.unlink()
    settings = env["app"].state.settings
    for name, val in dict(
        **config,
        DATABASE_URL=settings.database_url,
        TOTP_KEY=settings.totp_key,
        AUTH_KEY=settings.auth_key,
        PUBLIC_ORIGIN="http://testserver",
        DEVELOPMENT="true",
    ).items():
        monkeypatch.setenv(name, val)
    assert Settings.from_env().doctor_smtp
    assert mail.run(["validate"], config) == 1
    with pytest.raises(mail.MailError, match="SECRET"):
        mail.config(config)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ('host = ""', 'host = "smtp://broken"'),
        ('tls = "starttls"', 'tls = "none"'),
        ("port = 587", 'port = "587"'),
        ("port = 587", "port = 0"),
        ("enabled = false", 'enabled = "false"'),
        ("doctor_smtp = false", "doctor_smtp = true"),
        ('user = ""', 'user = "abc"'),
        ('ca_file = ""', 'ca_file = "relative.pem"'),
        ('ca_file = ""', 'password = "unprintable-test-value"'),
        ('ca_file = ""', "typo = true"),
        ('ca_file = ""', 'ca_file = "unterminated'),
        ('password_file = "/run/secrets/familydent_smtp_password"', 'password_file = ""'),
    ],
)
def test_bad_files_fail_closed(tmp_path, key, value, capsys):
    path, secret = configure(tmp_path)
    template = EXAMPLE.read_text()
    assert key in template
    bad = (
        template.replace(key, value)
        .replace('host = ""', 'host = "127.0.0.1"')
        .replace('user = ""', 'user = "box@example.test"')
    )
    path.write_text(bad.replace("/run/secrets/familydent_smtp_password", str(secret)))
    assert mail.run(["validate"], {"FD_MAIL_CONFIG": str(path)}) == 1
    captured = capsys.readouterr()
    assert "unprintable-test-value" not in captured.err and "box@" not in captured.err


def test_reject_unsafe_secret_or_mixed_sources(tmp_path):
    path, secret = configure(tmp_path)
    env = {"FD_MAIL_CONFIG": str(path)}
    assert mail.run(["validate"], {**env, "FD_SMTP_PASSWORD": "test"}) == 1
    secret.chmod(0o644)
    assert mail.run(["validate"], env) == 1
    secret.chmod(0o600)
    for content in [b"", b"\n", b"line\nsecond", b"\x00", b"\xff", b"x" * 5000]:
        secret.write_bytes(content)
        assert mail.run(["validate"], env) == 1


def test_automatic_delivery_from_toml_and_immediate_switch_off(imaging, tmp_path, smtp_cert):
    from dataclasses import replace

    from test_imaging import publish, queue

    from app.notifications import dispatch_one

    settings = replace(imaging["app"].state.settings, doctor_smtp=True)
    imaging["app"].state.settings = settings
    publish(imaging, queue(imaging))
    with server(smtp_cert) as (smtp, commands, received):
        path, _ = configure(tmp_path, smtp=smtp, automatic=True)
        env = {"FD_MAIL_CONFIG": str(path)}
        assert dispatch_one(imaging["engine"], settings, imaging["clock"][0], env)
    assert len(received) == 1 and "DATA" in commands
    path.write_text(path.read_text().replace("doctor_smtp = true", "doctor_smtp = false"))
    with pytest.raises(mail.MailError, match="SMTP_DISABLED"):
        mail.config(env, automatic=True)
    assert mail.config(env).host == "127.0.0.1"


def test_invalid_ca_and_missing_config_are_redacted(tmp_path, capsys):
    path, _ = configure(tmp_path)
    assert mail.run(["validate"], {"FD_MAIL_CONFIG": "relative.toml"}) == 1
    assert mail.run(["validate"], {"FD_MAIL_CONFIG": str(tmp_path / "private.toml")}) == 1
    path.write_text(path.read_text().replace('ca_file = ""', f'ca_file = "{tmp_path}/absent.pem"'))
    assert mail.run(["validate"], {"FD_MAIL_CONFIG": str(path)}) == 1
    output = capsys.readouterr()
    assert "INVALID_CA_FILE" in output.err and str(tmp_path) not in output.err
