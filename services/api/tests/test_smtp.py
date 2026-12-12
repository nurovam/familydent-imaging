"""A disposable loopback SMTP server with a synthetic TLS certificate and account."""

import socket
import ssl
import threading
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from uuid import uuid4

import pytest

from app import mail


@contextmanager
def server(smtp_cert, mode="starttls", reject=False, on_auth=None, rcpt_error=False):
    tls, ca = smtp_cert
    received = []
    commands = []
    errors = []

    def serve():
        try:
            conn, _ = listener.accept()
            conn.settimeout(4)
            if mode == "tls":
                conn = tls.wrap_socket(conn, server_side=True)
            conn.sendall(b"220 localhost\r\n")
            stream = conn.makefile("rb")
            while line := stream.readline():
                verb = line.split()[0].decode().upper()
                commands.append(verb)
                if verb == "EHLO":
                    response = (
                        b"250-localhost\r\n250 AUTH PLAIN"
                        if isinstance(conn, ssl.SSLSocket) or mode == "plain"
                        else b"250-localhost\r\n250 STARTTLS"
                    )
                elif verb == "STARTTLS":
                    conn.sendall(b"220 ready\r\n")
                    stream.close()
                    conn = tls.wrap_socket(conn, server_side=True)
                    stream = conn.makefile("rb")
                    continue
                elif verb == "AUTH":
                    assert isinstance(conn, ssl.SSLSocket)
                    if on_auth:
                        on_auth()
                    response = b"535 sensitive SMTP response" if reject else b"235 ok"
                elif verb == "RCPT" and rcpt_error:
                    response = b"450 mailbox busy"
                elif verb == "DATA":
                    conn.sendall(b"354 go\r\n")
                    body = bytearray()
                    while (chunk := stream.readline()) != b".\r\n":
                        assert chunk
                        body.extend(chunk)
                    received.append(bytes(body))
                    response = b"250 accepted"
                elif verb == "QUIT":
                    conn.sendall(b"221 bye\r\n")
                    break
                else:
                    response = b"250 ok"
                conn.sendall(response + b"\r\n")
            stream.close()
            conn.close()
        except ssl.SSLError:
            pass
        except Exception as error:
            errors.append(type(error).__name__)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield (
                dict(
                    FD_SMTP_HOST="127.0.0.1",
                    FD_SMTP_PORT=str(listener.getsockname()[1]),
                    FD_SMTP_TLS="tls" if mode == "tls" else "starttls",
                    FD_SMTP_CA_FILE=ca,
                    FD_SMTP_USER="box@example.test",
                    FD_SMTP_PASSWORD="synthetic-only",
                    FD_SMTP_ENABLED="true",
                ),
                commands,
                received,
            )
        finally:
            thread.join(6)
    assert not errors and not thread.is_alive()


@pytest.mark.parametrize("mode", ["starttls", "tls"])
def test_smtp_neutral_message(smtp_cert, mode):
    with server(smtp_cert, mode) as (env, commands, received):
        config = mail.config(env)
        assert "synthetic-only" not in repr(config)
        mail.deliver(config, "doctor@example.test", uuid4())
    assert commands.count("AUTH") == 1 and len(received) == 1
    msg = BytesParser(policy=policy.default).parsebytes(received[0])
    assert str(msg["To"]) == "doctor@example.test" and str(msg["From"]) == "box@example.test"
    assert str(msg["Subject"]) == "Уведомление FamilyDent"
    assert (
        msg.get_content().strip()
        == "В вашем кабинете FamilyDent есть обновление. Войдите в портал, чтобы его посмотреть."
    )
    assert not msg.is_multipart() and set(msg.keys()) == {
        "To",
        "From",
        "Subject",
        "Date",
        "Message-ID",
        "Content-Type",
        "Content-Transfer-Encoding",
        "MIME-Version",
    }


def test_check_auth_only_and_redaction(smtp_cert, capsys):
    with server(smtp_cert) as (env, commands, received):
        assert mail.run(["check"], env) == 0
    assert "AUTH" in commands and "MAIL" not in commands and not received
    with server(smtp_cert, reject=True) as (env, commands, received):
        assert mail.run(["check"], env) == 1
    result = capsys.readouterr()
    assert "AUTH_FAILED" in result.err and "sensitive" not in result.err
    assert "example.test" not in result.err + result.out and "synthetic-only" not in result.err + result.out


def test_no_cleartext_or_untrusted_tls(smtp_cert):
    for mode in ("plain", "tls"):
        with server(smtp_cert, mode) as (env, commands, received):
            if mode == "tls":
                del env["FD_SMTP_CA_FILE"]
            assert mail.run(["check"], env) == 1
        assert "AUTH" not in commands and not received


def test_disabled_and_invalid_config_never_connect(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: pytest.fail("unexpected network"))
    assert mail.run(["check"], {}) == 1
    assert mail.run(["preview"], {}) == 0
    env = dict(
        FD_SMTP_HOST="localhost", FD_SMTP_TLS="tls", FD_SMTP_USER="box@example.test", FD_SMTP_PASSWORD="test"
    )
    assert mail.run(["check"], env) == 1
    for field, value in [
        ("FD_SMTP_TLS", "plain"),
        ("FD_SMTP_PORT", "0"),
        ("FD_SMTP_USER", "a@b.test\r\nBcc: bad@example.test"),
    ]:
        assert mail.run(["check"], {**env, "FD_SMTP_ENABLED": "true", field: value}) == 1
    for bad in ["a@b.test\nBcc: other@example.test", "a@b.test,c@d.test", "invalid", "Name <a@b.test>"]:
        with pytest.raises(mail.MailError):
            mail.deliver(mail.config({**env, "FD_SMTP_ENABLED": "true"}), bad, uuid4())


def test_explicit_self_test_only(smtp_cert):
    with server(smtp_cert) as (env, commands, received):
        assert mail.run(["send-test"], env) == 0
    assert len(received) == 1
    msg = BytesParser(policy=policy.default).parsebytes(received[0])
    assert str(msg["To"]) == str(msg["From"]) == "box@example.test"
