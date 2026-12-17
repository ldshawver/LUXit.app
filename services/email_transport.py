"""Outbound transport for marketing (campaign) email.

Deliberately separate from ``email_service.EmailService``, which sends
transactional mail through the platform Microsoft 365 mailbox. Bulk marketing
must not go through that mailbox: Microsoft's sending limits and terms forbid
it, and it would put the platform domain's reputation at risk.

Configured only by environment (or a secret manager that populates it); the
password is never logged.

    EMAIL_CAMPAIGN_TRANSPORT     smtp (default) | log
    EMAIL_CAMPAIGN_SMTP_HOST     e.g. email-smtp.us-west-2.amazonaws.com,
                                 smtp.sendgrid.net, smtp.postmarkapp.com
    EMAIL_CAMPAIGN_SMTP_PORT     587 (STARTTLS) or 465 (implicit TLS)
    EMAIL_CAMPAIGN_SMTP_USERNAME
    EMAIL_CAMPAIGN_SMTP_PASSWORD
    EMAIL_CAMPAIGN_FROM_ADDRESS  verified sending address, e.g. campaigns@mail.luxit.app
                                 (its domain needs SPF + DKIM + DMARC with the provider)

``log`` records the message in the application log instead of sending. It's
for staging dry runs, and it refuses to run when ``LUXIT_ENV=production``.
"""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
import uuid
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

logger = logging.getLogger(__name__)


class TransportError(RuntimeError):
    """Delivery attempt failed; ``permanent`` means don't expect a retry to help."""

    def __init__(self, message, permanent=False):
        super().__init__(message)
        self.permanent = permanent


@dataclass(frozen=True)
class OutboundEmail:
    to: str
    subject: str
    html: str
    text: str
    from_name: str
    reply_to: str | None
    unsubscribe_url: str
    campaign_id: int
    company_id: int


def from_address() -> str | None:
    return (os.environ.get("EMAIL_CAMPAIGN_FROM_ADDRESS") or "").strip() or None


def transport_name() -> str:
    return (os.environ.get("EMAIL_CAMPAIGN_TRANSPORT") or "smtp").strip().lower()


def configuration_problem() -> str | None:
    """None when the transport can send; otherwise why not (safe to show admins)."""
    name = transport_name()
    if name == "log":
        if (os.environ.get("LUXIT_ENV") or "").lower() == "production":
            return "EMAIL_CAMPAIGN_TRANSPORT=log is not allowed in production"
        return None
    if name != "smtp":
        return f"unknown EMAIL_CAMPAIGN_TRANSPORT {name!r}"
    missing = [k for k in ("EMAIL_CAMPAIGN_SMTP_HOST", "EMAIL_CAMPAIGN_SMTP_USERNAME",
                           "EMAIL_CAMPAIGN_SMTP_PASSWORD", "EMAIL_CAMPAIGN_FROM_ADDRESS") if not os.environ.get(k)]
    return f"missing {', '.join(missing)}" if missing else None


def build_message(msg: OutboundEmail) -> EmailMessage:
    m = EmailMessage()
    m["From"] = formataddr((msg.from_name, from_address() or "campaigns@localhost"))
    m["To"] = msg.to
    m["Subject"] = msg.subject
    m["Date"] = formatdate(localtime=False)
    m["Message-ID"] = make_msgid(domain=(from_address() or "localhost").split("@")[-1])
    if msg.reply_to:
        m["Reply-To"] = msg.reply_to
    # RFC 2369 + RFC 8058 one-click unsubscribe (Gmail/Yahoo bulk-sender rules).
    m["List-Unsubscribe"] = f"<{msg.unsubscribe_url}>"
    m["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    m["X-LUXit-Campaign"] = f"{msg.company_id}:{msg.campaign_id}"
    m.set_content(msg.text)
    m.add_alternative(msg.html, subtype="html")
    return m


class _Smtp:
    """One SMTP connection reused for a batch."""

    def __init__(self):
        self.host = os.environ["EMAIL_CAMPAIGN_SMTP_HOST"]
        self.port = int(os.environ.get("EMAIL_CAMPAIGN_SMTP_PORT", "587"))
        self.conn = None

    def __enter__(self):
        timeout = int(os.environ.get("EMAIL_CAMPAIGN_SMTP_TIMEOUT", "30"))
        ctx = ssl.create_default_context()
        if self.port == 465:
            self.conn = smtplib.SMTP_SSL(self.host, self.port, timeout=timeout, context=ctx)
        else:
            self.conn = smtplib.SMTP(self.host, self.port, timeout=timeout)
            self.conn.starttls(context=ctx)
        self.conn.login(os.environ["EMAIL_CAMPAIGN_SMTP_USERNAME"], os.environ["EMAIL_CAMPAIGN_SMTP_PASSWORD"])
        return self

    def __exit__(self, *exc):
        try:
            self.conn.quit()
        except Exception:  # noqa: BLE001
            pass

    def send(self, msg: OutboundEmail) -> str:
        message = build_message(msg)
        try:
            refused = self.conn.send_message(message)
        except smtplib.SMTPRecipientsRefused as exc:
            raise TransportError(f"recipient refused: {list(exc.recipients.values())[:1]}", permanent=True) from exc
        except smtplib.SMTPResponseException as exc:
            raise TransportError(f"smtp {exc.smtp_code}", permanent=500 <= exc.smtp_code < 600) from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise TransportError(type(exc).__name__) from exc
        if refused:
            raise TransportError("recipient refused", permanent=True)
        return message["Message-ID"]


class _Log:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def send(self, msg: OutboundEmail) -> str:
        logger.info("EMAIL_CAMPAIGN_TRANSPORT=log: campaign %s would send to recipient of company %s (%d bytes html)",
                    msg.campaign_id, msg.company_id, len(msg.html))
        return f"log:{uuid.uuid4().hex}"


def connection():
    """Context manager yielding an object with ``send(OutboundEmail) -> message_id``."""
    problem = configuration_problem()
    if problem:
        raise TransportError(f"email transport not configured: {problem}", permanent=True)
    return _Log() if transport_name() == "log" else _Smtp()
