"""Gmail SMTP transport and credential resolution."""
from __future__ import annotations

import os
import smtplib
import ssl
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from tradeplans import conf, credentials

from .provider import EmailDeliveryError, Message, Provider


def _address(value: str) -> str:
    try:
        address = Address(addr_spec=value)
        if not address.username or not address.domain:
            raise ValueError
        return address.addr_spec
    except (ValueError, TypeError) as exc:
        raise EmailDeliveryError("Configure a valid sender and recipient email address") from exc


@dataclass(frozen=True)
class Gmail(Provider):
    """Gmail SMTP over verified TLS, authenticated by an app password."""

    sender: str
    recipient: str
    app_password: str = field(repr=False)
    timeout: float = conf.EMAIL_TIMEOUT_SECONDS

    def send(self, message: Message) -> None:
        sender = _address(self.sender)
        recipient = _address(self.recipient)
        if not self.app_password.strip():
            raise EmailDeliveryError("Missing Gmail app password")
        email = EmailMessage()
        email["From"] = sender
        email["To"] = recipient
        email["Subject"] = message.subject
        email["Date"] = formatdate(usegmt=True)
        email["Message-ID"] = make_msgid()
        email.set_content(message.body)
        try:
            with smtplib.SMTP_SSL(
                conf.GMAIL_SMTP_HOST, conf.GMAIL_SMTP_PORT,
                timeout=self.timeout, context=ssl.create_default_context(),
            ) as smtp:
                smtp.login(sender, self.app_password)
                refused = smtp.send_message(email)
                if refused:
                    raise EmailDeliveryError("Gmail refused the recipient")
        except (OSError, smtplib.SMTPException) as exc:
            # Never include SMTP responses, passwords or message content in errors.
            raise EmailDeliveryError(
                f"Gmail submission failed or outcome unknown ({type(exc).__name__})"
            ) from None


def gmail_provider() -> Gmail:
    """Prefer environment injection over the user credential store."""
    sender = _address(conf.GMAIL_SENDER)
    recipient = _address(conf.EMAIL_RECIPIENT or sender)
    password = os.environ.get(conf.GMAIL_PASSWORD_ENV)
    if not password:
        try:
            password = credentials.read(conf.KEYCHAIN_SERVICE_GMAIL_APP_PASSWORD)
        except credentials.CredentialError as exc:
            raise EmailDeliveryError(str(exc)) from exc
    if not password:
        raise EmailDeliveryError(
            f"Set {conf.GMAIL_PASSWORD_ENV} or run 'tradeplans auth set gmail_app_password'"
        )
    return Gmail(sender, recipient, password)
