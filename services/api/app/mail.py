"""One neutral template. SMTP requires explicit configuration and verified TLS."""

import argparse
import os
import smtplib
import ssl
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from uuid import UUID, uuid4

from .mail_settings import Mailbox, MailError, config, mailbox_address

SUBJECT = "Уведомление FamilyDent"
BODY = "В вашем кабинете FamilyDent есть обновление. Войдите в портал, чтобы его посмотреть."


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
        choices=["preview", "validate", "check", "send-test"],
        help="preview — показать шаблон, validate — проверить файл без сети, check — проверить TLS и вход, send-test — отправить письмо себе",
    )
    parser.add_argument("--config", type=Path, help="Путь к mail.toml вместо FD_MAIL_CONFIG")
    args = parser.parse_args(argv)
    if args.config:
        env = {**env, "FD_MAIL_CONFIG": str(args.config.absolute())}
    if args.command == "validate":
        print(
            "Перед релизом замените и согласуйте тему и текст уведомления врачу. Проверьте их командой preview."
        )
    if args.command == "preview":
        print(SUBJECT, BODY, sep="\n\n")
        return 0
    try:
        if args.command == "validate":
            config(env, validate=True)
            print("Конфигурация почты и файл пароля проверены без подключения к SMTP.")
            return 0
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
