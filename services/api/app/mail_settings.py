"""Strict deployment settings. API reads switches without opening the password file."""

import os
import re
import ssl
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class MailError(Exception):
    """Only predefined failure codes may cross the SMTP boundary."""


@dataclass(frozen=True)
class Mailbox:
    host: str
    port: int
    tls: str
    user: str = field(repr=False)
    password: str = field(repr=False)
    ca_file: str | None = None


def mailbox_address(value: str) -> str:
    local, _, domain = value.partition("@")
    if (
        len(value) > 254
        or not 1 <= len(local) <= 64
        or not re.fullmatch(r"[a-zA-Z0-9_+%-]+(?:\.[a-zA-Z0-9_+%-]+)*", local)
        or "." not in domain
        or not valid_host(domain)
    ):
        raise MailError("INVALID_ADDRESS")
    return value


def valid_host(host: str) -> bool:
    return len(host) <= 253 and all(
        re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label) for label in host.split(".")
    )


class StrictSettings(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


class SmtpSettings(StrictSettings):
    enabled: bool
    host: str
    user: str = Field(repr=False)
    tls: Literal["starttls", "tls"]
    port: int = Field(ge=1, le=65535)
    password_file: str
    ca_file: str = ""


class Notifications(StrictSettings):
    doctor_smtp: bool


class Deployment(StrictSettings):
    notifications: Notifications
    smtp: SmtpSettings


def read_config(env: Mapping[str, str]) -> Deployment:
    if any(key.startswith("FD_SMTP_") or key == "FD_DOCTOR_SMTP" for key in env):
        raise MailError("MIXED_MAIL_CONFIG")
    path = Path(env["FD_MAIL_CONFIG"])
    if not path.is_absolute():
        raise MailError("INVALID_CONFIG_PATH")
    try:
        with path.open("rb") as source:
            data = Deployment.model_validate(tomllib.load(source))
    except (OSError, ValueError, ValidationError):
        raise MailError("INVALID_CONFIG") from None
    smtp = data.smtp
    if data.notifications.doctor_smtp and not smtp.enabled:
        raise MailError("SMTP_DISABLED")
    if not valid_host(smtp.host):
        raise MailError("INVALID_HOST")
    mailbox_address(smtp.user)
    if not Path(smtp.password_file).is_absolute() or (smtp.ca_file and not Path(smtp.ca_file).is_absolute()):
        raise MailError("INVALID_CONFIG_PATH")
    return data


def automatic_enabled(env: Mapping[str, str]) -> bool:
    if "FD_MAIL_CONFIG" in env:
        return read_config(env).notifications.doctor_smtp
    return env.get("FD_DOCTOR_SMTP") == "true"


def read_secret(path: str) -> str:
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as src:
            info = os.fstat(src.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise MailError("UNSAFE_SECRET_FILE")
            raw = src.read(4097)
        if len(raw) > 4096:
            raise MailError("INVALID_SECRET")
        password = raw.decode("utf-8").removesuffix("\n").removesuffix("\r")
        if not password.strip() or any(ch in password for ch in "\r\n\0"):
            raise MailError("INVALID_SECRET")
        return password
    except (OSError, ValueError):
        raise MailError("INVALID_SECRET_FILE") from None


def config(env: Mapping[str, str], *, validate: bool = False, automatic: bool = False) -> Mailbox:
    if "FD_MAIL_CONFIG" in env:
        deployment = read_config(env)
        smtp = deployment.smtp
        if not validate and (not smtp.enabled or (automatic and not deployment.notifications.doctor_smtp)):
            raise MailError("SMTP_DISABLED")
        if smtp.ca_file:
            try:
                ssl.create_default_context(cafile=smtp.ca_file)
            except (OSError, ValueError):
                raise MailError("INVALID_CA_FILE") from None
        return Mailbox(
            smtp.host, smtp.port, smtp.tls, smtp.user, read_secret(smtp.password_file), smtp.ca_file or None
        )
    if validate:
        raise MailError("MAIL_CONFIG_REQUIRED")
    if env.get("FD_SMTP_ENABLED") != "true":
        raise MailError("SMTP_DISABLED")
    host = env.get("FD_SMTP_HOST", "")
    tls = env.get("FD_SMTP_TLS", "starttls")
    password = env.get("FD_SMTP_PASSWORD", "")
    port = env.get("FD_SMTP_PORT") or ("465" if tls == "tls" else "587")
    if (
        not valid_host(host)
        or tls not in {"tls", "starttls"}
        or not password
        or not re.fullmatch(r"[0-9]{1,5}", port)
        or not 1 <= int(port) <= 65535
    ):
        raise MailError("INVALID_CONFIG")
    return Mailbox(
        host,
        int(port),
        tls,
        mailbox_address(env.get("FD_SMTP_USER", "")),
        password,
        env.get("FD_SMTP_CA_FILE") or None,
    )
