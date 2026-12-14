"""Fresh disposable runner only. Never log the interactive PTY transcript."""

import os
import pty
import secrets
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import install
import pyotp


def interactive_install(password, mismatch):
    pid, fd = pty.fork()
    if pid == 0:
        os.execv(sys.executable, [sys.executable, str(Path(install.__file__))])
    captured = bytearray()
    inputs = [
        ("Email первого администратора: ", "admin@example.test"),
        ("Пароль администратора (12–128 символов): ", password),
        ("Повторите пароль: ", secrets.token_urlsafe(27) if mismatch else password),
    ]
    deadline = time.monotonic() + 480
    try:
        while select.select([fd], [], [], max(1, deadline - time.monotonic()))[0]:
            try:
                part = os.read(fd, 65536)
            except OSError:
                break
            if not part:
                break
            captured.extend(part)
            if inputs and inputs[0][0].encode() in captured:
                _, value = inputs.pop(0)
                os.write(fd, (value + "\n").encode())
        else:
            os.kill(pid, signal.SIGTERM)
            raise RuntimeError("Installer timed out")
    finally:
        os.close(fd)
        _, result = os.waitpid(pid, 0)
    assert password.encode() not in captured, "Password echoed"
    assert not inputs, "Installer failed before all administrator prompts"
    if mismatch:
        assert result and "Пароли не совпадают".encode() in captured
    else:
        assert result == 0, "Installation failed after administrator bootstrap"


def main():
    if (
        install.ENV.exists()
        or install.ENV.is_symlink()
        or install.PROJECT
        in install.run("docker", "volume", "ls", "--format", "{{.Name}}", capture=True)
    ):
        sys.exit("Disposable runner required. Existing installation left untouched.")
    password = secrets.token_urlsafe(27)
    print("Testing password confirmation and retry", flush=True)
    interactive_install(password, True)
    interactive_install(password, False)
    assert install.ENV.stat().st_mode & 0o777 == 0o600
    original = install.ENV.read_bytes()
    assert password.encode() not in original
    install.preflight("status")
    for service in ("db", "api", "worker", "orthanc", "ohif", "web"):
        container = install.compose("ps", "-q", service, capture=True)
        ports = install.run("docker", "port", container, capture=True)
        if service == "web":
            assert {line.split()[-1] for line in ports.splitlines()} == {
                "127.0.0.1:18080",
                "127.0.0.1:18081",
            }
        else:
            assert not ports
    origin = "http://127.0.0.1:18080"
    auth = {"email": "admin@example.test", "password": password}
    with httpx.Client(
        base_url=origin, headers={"Origin": origin}, trust_env=False
    ) as client:
        assert client.get("/api/openapi.json").status_code == 404
        assert (
            client.post("/api/auth/password", json=auth).json()["next"] == "enroll_totp"
        )
        secret = client.post("/api/auth/totp/enroll").json()["secret"]
        assert (
            client.post(
                "/api/auth/totp", json={"code": pyotp.TOTP(secret).now()}
            ).status_code
            == 200
        )
        assert client.get("/api/auth/me").json()["role"] == "platform_admin"
        assert client.get("/api/doctor/studies").status_code == 403
        assert client.get("http://127.0.0.1:18081/api/auth/me").status_code == 404
        print("Testing update without password reset", flush=True)
        subprocess.run(
            [sys.executable, install.__file__], check=True, stdin=subprocess.DEVNULL
        )
        assert original == install.ENV.read_bytes()
        assert (
            client.post("/api/auth/password", json=auth).json()["next"] == "verify_totp"
        )
        assert client.get("/api/auth/me").json()["role"] == "platform_admin"
    print("PASS staging install, isolated ports, TOTP and repeat install")


if __name__ == "__main__":
    main()
