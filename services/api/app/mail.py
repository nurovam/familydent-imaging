"""One neutral template. SMTP requires explicit configuration and verified TLS."""

import argparse
import os
import re
import smtplib
import ssl
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime
from uuid import UUID, uuid4

SUBJECT = "Уведомление FamilyDent"
BODY = "В вашем кабинете FamilyDent есть обновление. Войдите в портал, чтобы его посмотреть."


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


def config(env: Mapping[str, str]) -> Mailbox:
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


def message(box: Mailbox, recipient: str, delivery_id: UUID) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = mailbox_address(box.user)
    msg["To"] = mailbox_address(recipient)
    msg["Subject"] = SUBJECT
    msg["Date"] = format_datetime(datetime.now(UTC))
    msg["Message-ID"] = f"<{delivery_id.hex}@{box.user.split('@')[1]}>"
    msg.set_content(BODY, cte="quoted-printable")
    return msg


def deliver(
    box: Mailbox,
    recipient: str | None = None,
    delivery_id: UUID | None = None,
    *,
    before_send: Callable[[], bool] | None = None,
) -> None:
    """No recipient means connection/authentication check only. Never retry ambiguous DATA."""
    msg = message(box, recipient, delivery_id or uuid4()) if recipient is not None else None
    sending = False
    client: smtplib.SMTP | None = None
    try:
        context = ssl.create_default_context(cafile=box.ca_file)
        if box.tls == "tls":
            client = smtplib.SMTP_SSL(
                box.host, box.port, timeout=8, context=context, local_hostname="localhost"
            )
        elif box.tls == "starttls":
            client = smtplib.SMTP(box.host, box.port, timeout=8, local_hostname="localhost")
            client.starttls(context=context)
        else:
            raise MailError("INVALID_CONFIG")
        client.login(box.user, box.password)
        if msg is not None:
            if before_send is not None and not before_send():
                raise MailError("ACCESS_CHANGED")
            sending = True
            client.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise MailError("AUTH_FAILED") from None
    except (ssl.SSLError, smtplib.SMTPNotSupportedError):
        raise MailError("DELIVERY_UNKNOWN" if sending else "TLS_FAILED") from None
    except smtplib.SMTPRecipientsRefused as error:
        if any(400 <= code < 500 for code, _ in error.recipients.values()):
            raise MailError("TEMPORARY") from None
        raise MailError("RECIPIENT_REFUSED") from None
    except smtplib.SMTPResponseException as error:
        raise MailError("TEMPORARY" if 400 <= error.smtp_code < 500 else "SMTP_REFUSED") from None
    except (OSError, smtplib.SMTPException):
        raise MailError("DELIVERY_UNKNOWN" if sending else "TEMPORARY") from None
    except ValueError:
        raise MailError("INVALID_CONFIG") from None
    finally:
        if client is not None:
            client.close()


def run(argv: list[str], env: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(description="Проверка почтового ящика FamilyDent")
    parser.add_argument(
        "command",
        choices=["preview", "check", "send-test"],
        help="preview — показать шаблон, check — проверить TLS и вход, send-test — отправить письмо себе",
    )
    args = parser.parse_args(argv)
    if args.command == "preview":
        print(SUBJECT, BODY, sep="\n\n")
        return 0
    try:
        box = config(env)
        if args.command == "check":
            deliver(box)
            print("SMTP: TLS и вход проверены. Письмо не отправлялось.")
        else:
            deliver(box, box.user)
            print("SMTP принял тестовое письмо на адрес отправителя.")
    except MailError as error:
        print(f"SMTP: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:], os.environ))
