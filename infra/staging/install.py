#!/usr/bin/env python3
"""Install or update the synthetic-only FamilyDent test VM from this checkout."""

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

HERE = Path(__file__).resolve().parent
PROJECT = "familydent-staging"
ENV = HERE / ".env"
COMPOSE = [
    "docker",
    "compose",
    "-p",
    PROJECT,
    "--env-file",
    str(ENV),
    "-f",
    str(HERE / "compose.yaml"),
]
KEYS = {"POSTGRES_PASSWORD", "APP_DB_PASSWORD", "TOTP_KEY", "AUTH_KEY"}


def run(*args, capture=False, **kwargs):
    proc = subprocess.run(
        args,
        cwd=HERE,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        **kwargs,
    )
    return proc.stdout.strip() if capture else None


def compose(*args, **kwargs):
    return run(*COMPOSE, *args, **kwargs)


def credentials(existing):
    if ENV.is_symlink():
        raise SystemExit("Отказ. .env не должен быть ссылкой.")
    if not ENV.exists():
        if existing:
            raise SystemExit(
                "Обнаружены тома стенда без .env. Восстановите исходный .env из закрытой копии."
            )
        values = {
            "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
            "APP_DB_PASSWORD": secrets.token_urlsafe(32),
            "TOTP_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
            "AUTH_KEY": secrets.token_urlsafe(48),
        }
        with ENV.open("x", encoding="ascii") as file:
            for name, value in values.items():
                file.write(f"{name}={value}\n")
        print("Созданы служебные ключи infra/staging/.env (0600).")
    info = ENV.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise SystemExit(
            "Проверьте владельца и права .env. Требуется закрытый файл с правами 0600."
        )
    contents = ENV.read_bytes()
    lines = contents.splitlines()
    if len(lines) != len(KEYS) or any(
        not re.fullmatch(rb"[A-Z_]+=[a-zA-Z0-9_-]{43,64}=?", s) for s in lines
    ):
        raise SystemExit("Некорректный .env. Восстановите исходный файл.")
    data = dict(line.decode("ascii").split("=", 1) for line in lines)
    if data.keys() != KEYS or not re.fullmatch(r"[a-zA-Z0-9_-]{43}=", data["TOTP_KEY"]):
        raise SystemExit("Проверьте комплект ключей в .env.")
    return hashlib.sha256(contents).hexdigest()


def preflight(action):
    if sys.platform != "linux" or not shutil.which("docker"):
        raise SystemExit(
            "Нужна отдельная Linux-VM с Docker Engine и Docker Compose v2."
        )
    if os.getenv("DOCKER_HOST") or os.getenv("DOCKER_CONTEXT") not in (None, "default"):
        raise SystemExit(
            "Уберите DOCKER_HOST/DOCKER_CONTEXT. Разрешён только локальный Docker."
        )
    for key in list(os.environ):
        if key in KEYS or key.startswith("COMPOSE_"):
            del os.environ[key]
    endpoint = run(
        "docker",
        "context",
        "inspect",
        "--format",
        "{{.Endpoints.docker.Host}}",
        capture=True,
    )
    if not endpoint.startswith("unix://"):
        raise SystemExit("Разрешён только локальный Docker через Unix socket.")
    engine = run("docker", "version", "--format", "{{.Server.Version}}", capture=True)
    if int(engine.split(".")[0]) < 28:
        raise SystemExit("Для этого стенда требуется Docker Engine 28 или новее.")
    run("docker", "compose", "version")
    volumes = run(
        "docker", "volume", "ls", "--format", "{{.Name}}", capture=True
    ).splitlines()
    expected = {PROJECT + "_" + suffix for suffix in ("postgres", "archive", "imports")}
    existing = expected.intersection(volumes)
    if existing and existing != expected:
        raise SystemExit(
            "Неполный комплект томов стенда. Сначала проверьте резервные копии."
        )
    if not existing:
        if action != "install":
            raise SystemExit("Не найдены тома установленного стенда.")
        if not sys.stdin.isatty():
            raise SystemExit("Откройте интерактивный терминал для первой установки.")
        for port in (18080, 18081):
            try:
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", port))
            except OSError:
                raise SystemExit(
                    f"Локальный порт {port} занят. Освободите его до установки."
                ) from None
    fingerprint = credentials(existing)
    for name in existing:
        labels = json.loads(
            run(
                "docker",
                "volume",
                "inspect",
                name,
                "--format",
                "{{json .Labels}}",
                capture=True,
            )
        )
        if (
            not labels
            or labels.get("com.docker.compose.project") != PROJECT
            or labels.get("fd.staging.keys") != fingerprint
        ):
            raise SystemExit(
                "Тома стенда и ключи .env не совпадают. Восстановите исходный комплект."
            )
    os.environ["FD_STAGING_KEYS"] = fingerprint
    compose("--profile", "setup", "config", "--quiet")


def check():
    opener = build_opener(ProxyHandler({}))
    for port, path, marker in [
        (18080, "/api/health", b'"ok"'),
        (18080, "/", b"<html"),
        (18081, "/app-config.js", b"/api/imaging/dicom-web"),
    ]:
        for _ in range(30):
            try:
                with opener.open(
                    f"http://127.0.0.1:{port}{path}", timeout=3
                ) as response:
                    if response.status == 200 and marker in response.read(65536):
                        break
            except (URLError, OSError):
                pass
            time.sleep(1)
        else:
            raise SystemExit(
                f"Стенд не прошёл проверку порта {port}. Проверьте состояние контейнеров."
            )
    services = set(
        compose("ps", "--services", "--status", "running", capture=True).splitlines()
    )
    if not {"db", "api", "worker", "orthanc", "ohif", "web"} <= services:
        raise SystemExit("Часть сервисов не запущена.")
    compose("ps")
    print(
        "Стенд доступен через SSH-туннель на http://127.0.0.1:18080. Только синтетические данные."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=("install", "status", "stop", "start"),
        nargs="?",
        default="install",
    )
    args = parser.parse_args()
    os.umask(0o077)
    with Path(__file__).open() as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Установщик уже запущен.") from None
        if args.action != "install" and not ENV.exists():
            raise SystemExit("Стенд не установлен или отсутствует .env.")
        preflight(args.action)
        if args.action == "stop":
            compose("stop")
            return
        if args.action == "status":
            compose("ps", "--all")
            return
        if args.action == "install":
            print("Сборка тестового стенда. SMTP выключен.", flush=True)
            compose("build", "api", "web")
            compose("pull", "--policy", "missing", "db", "orthanc", "ohif")
            # Create the complete set of persistent volumes before starting PostgreSQL.
            compose("create", "--no-recreate", "--no-build", "api", "worker", "web")
            compose("stop", "web", "worker", "api")
            compose(
                "up", "-d", "--wait", "--wait-timeout", "120", "db", "orthanc", "ohif"
            )
            compose("run", "--rm", "--no-deps", "-T", "migrate")
            compose("run", "--rm", "--no-deps", "bootstrap")
        if args.action == "start":
            compose(
                "up",
                "-d",
                "--no-recreate",
                "--no-build",
                "--wait",
                "--wait-timeout",
                "150",
            )
        else:
            compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "150")
        check()


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError:
        sys.exit(
            "Команда Docker завершилась ошибкой. Исправьте причину выше и повторите запуск."
        )
    except KeyboardInterrupt:
        sys.exit("Установка прервана. Ключи и тома сохранены.")
