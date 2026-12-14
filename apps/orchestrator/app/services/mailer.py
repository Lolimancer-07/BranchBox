from __future__ import annotations

import asyncio
import logging
import re
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr

from app.config import Settings

logger = logging.getLogger("branchbox.mailer")

_EMAIL_RE = re.compile(r"^[^@\s<>()\[\],;:]+@[^@\s<>()\[\],;:]+\.[^@\s<>()\[\],;:]+$")


def _sanitize_header(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").strip()


def validate_email_address(value: str, *, field_name: str = "email") -> str:
    cleaned = _sanitize_header(value or "")
    if not cleaned or "\r" in value or "\n" in value or not _EMAIL_RE.match(cleaned):
        raise ValueError(f"Invalid {field_name} address: '{cleaned}'")
    return cleaned


@dataclass(frozen=True)
class MailDeliveryResult:
    ok: bool
    sent: bool
    skipped: bool
    to: str
    from_email: str
    reply_to: str | None
    detail: str
    error: str | None = None


class MailerService:
    """Transactional and admin SMTP mailer backed by smtplib (Titan / standard SMTP)."""

    def __init__(self, settings: Settings, *, timeout_seconds: float = 15.0) -> None:
        self.settings = settings
        self.timeout_seconds = timeout_seconds

    def is_configured(self) -> bool:
        return bool(self.settings.smtp_host.strip() and self.settings.smtp_user.strip())

    def _resolve_from(self) -> tuple[str, str]:
        from_name = _sanitize_header(self.settings.smtp_from_name) or "BranchBox"
        raw_from_email = (self.settings.smtp_from_email or self.settings.smtp_user or "rishi@branchbox.tech").strip()
        from_email = validate_email_address(raw_from_email, field_name="SMTP_FROM_EMAIL")
        return from_name, from_email

    def _send_sync(
        self,
        *,
        to_email: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        reply_to: str | None = None,
    ) -> MailDeliveryResult:
        clean_to = validate_email_address(to_email, field_name="recipient")
        clean_subject = _sanitize_header(subject) or "BranchBox Notification"
        from_name, from_email = self._resolve_from()
        clean_reply_to: str | None = None
        if reply_to and reply_to.strip():
            clean_reply_to = validate_email_address(reply_to, field_name="Reply-To")

        host = self.settings.smtp_host.strip()
        user = self.settings.smtp_user.strip()
        if not host or not user:
            logger.warning(
                "SMTP disabled (SMTP_HOST or SMTP_USER is empty); skipping email to %s (subject=%s)",
                clean_to,
                clean_subject,
            )
            return MailDeliveryResult(
                ok=True,
                sent=False,
                skipped=True,
                to=clean_to,
                from_email=from_email,
                reply_to=clean_reply_to,
                detail="SMTP is not configured (SMTP_HOST or SMTP_USER is empty); email skipped.",
            )

        msg = EmailMessage()
        msg["Subject"] = clean_subject
        msg["From"] = formataddr((from_name, from_email))
        msg["To"] = clean_to
        if clean_reply_to:
            msg["Reply-To"] = clean_reply_to
        msg.set_content(text_body)
        if html_body:
            msg.add_alternative(html_body, subtype="html")

        port = int(self.settings.smtp_port)
        password = self.settings.smtp_password
        use_ssl = (port == 465) or (bool(self.settings.smtp_secure) and port != 587)
        use_starttls = (not use_ssl) and (port == 587 or bool(self.settings.smtp_secure))
        tls_ctx = ssl.create_default_context()

        try:
            if use_ssl:
                with smtplib.SMTP_SSL(host, port, timeout=self.timeout_seconds, context=tls_ctx) as client:
                    if password:
                        client.login(user, password)
                    client.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=self.timeout_seconds) as client:
                    client.ehlo()
                    if use_starttls:
                        client.starttls(context=tls_ctx)
                        client.ehlo()
                    if password:
                        client.login(user, password)
                    client.send_message(msg)
        except Exception as exc:
            err_msg = f"SMTP delivery failed: {exc}"
            logger.warning("Failed sending email to %s via %s:%s: %s", clean_to, host, port, exc)
            return MailDeliveryResult(
                ok=False,
                sent=False,
                skipped=False,
                to=clean_to,
                from_email=from_email,
                reply_to=clean_reply_to,
                detail=err_msg,
                error=err_msg,
            )

        logger.info("Email delivered to %s via %s:%s (subject=%s)", clean_to, host, port, clean_subject)
        return MailDeliveryResult(
            ok=True,
            sent=True,
            skipped=False,
            to=clean_to,
            from_email=from_email,
            reply_to=clean_reply_to,
            detail=f"Email delivered to {clean_to}.",
        )

    async def send_email(
        self,
        *,
        to_email: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        reply_to: str | None = None,
    ) -> MailDeliveryResult:
        return await asyncio.to_thread(
            self._send_sync,
            to_email=to_email,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            reply_to=reply_to,
        )

    async def send_user_email(
        self,
        *,
        to_email: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        reply_to: str | None = None,
    ) -> MailDeliveryResult:
        """Send a user-facing email with Reply-To defaulted to SUPPORT_EMAIL."""
        effective_reply_to = (reply_to or self.settings.support_email or "").strip() or None
        return await self.send_email(
            to_email=to_email,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            reply_to=effective_reply_to,
        )

    async def send_admin_alert(
        self,
        *,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        to_email: str | None = None,
    ) -> MailDeliveryResult:
        """Route internal system or operational alerts to ADMIN_EMAIL."""
        target = (to_email or self.settings.admin_email or "").strip()
        return await self.send_email(
            to_email=target,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            reply_to=None,
        )
