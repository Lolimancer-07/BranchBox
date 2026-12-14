from __future__ import annotations

import logging
import smtplib
from typing import Any

import pytest
from app.config import Settings
from app.services import mailer as mailer_mod
from app.services.mailer import MailerService
from fastapi.testclient import TestClient


class _FakeSMTPBase:
    instances: list[_FakeSMTPBase] = []

    def __init__(self, host: str, port: int, timeout: float = 15.0, **kwargs: Any) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.kwargs = kwargs
        self.ehlo_calls = 0
        self.starttls_calls = 0
        self.login_args: tuple[str, str] | None = None
        self.sent_messages: list[Any] = []
        self.closed = False
        type(self).instances.append(self)

    def __enter__(self) -> _FakeSMTPBase:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.closed = True

    def ehlo(self) -> None:
        self.ehlo_calls += 1

    def starttls(self, **_kwargs: Any) -> None:
        self.starttls_calls += 1

    def login(self, user: str, password: str) -> None:
        self.login_args = (user, password)

    def send_message(self, msg: Any) -> None:
        self.sent_messages.append(msg)


def test_mailer_gracefully_noops_when_smtp_unconfigured(caplog: pytest.LogCaptureFixture) -> None:
    cfg = Settings(
        SMTP_HOST="",
        SMTP_PORT=465,
        SMTP_USER="",
        SMTP_PASSWORD="",
        ADMIN_EMAIL="rishi@branchbox.tech",
        SUPPORT_EMAIL="sibani@branchbox.tech",
    )
    svc = MailerService(cfg)

    with caplog.at_level(logging.WARNING, logger="branchbox.mailer"):
        res = svc._send_sync(
            to_email="user@example.com",
            subject="Welcome",
            text_body="Hello",
            reply_to=cfg.support_email,
        )

    assert res.ok is True
    assert res.sent is False
    assert res.skipped is True
    assert "skipping email" in caplog.text.lower()


@pytest.mark.asyncio
async def test_mailer_uses_smtp_ssl_on_465_with_reply_to_support_and_admin_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeSMTPBase.instances = []
    monkeypatch.setattr(mailer_mod.smtplib, "SMTP_SSL", _FakeSMTPBase)

    cfg = Settings(
        SMTP_HOST="smtp.titan.email",
        SMTP_PORT=465,
        SMTP_SECURE=True,
        SMTP_USER="rishi@branchbox.tech",
        SMTP_PASSWORD="titan-secret-password",
        SMTP_FROM_NAME="BranchBox",
        SMTP_FROM_EMAIL="rishi@branchbox.tech",
        ADMIN_EMAIL="rishi@branchbox.tech",
        SUPPORT_EMAIL="sibani@branchbox.tech",
    )
    svc = MailerService(cfg)

    res = await svc.send_user_email(
        to_email="builder@example.com",
        subject="Preview Ready",
        text_body="Your preview is live.",
    )
    assert res.ok is True
    assert res.sent is True
    assert res.skipped is False
    assert res.reply_to == "sibani@branchbox.tech"

    assert len(_FakeSMTPBase.instances) == 1
    conn = _FakeSMTPBase.instances[0]
    assert conn.host == "smtp.titan.email"
    assert conn.port == 465
    assert conn.login_args == ("rishi@branchbox.tech", "titan-secret-password")
    assert len(conn.sent_messages) == 1
    msg = conn.sent_messages[0]
    assert msg["To"] == "builder@example.com"
    assert "rishi@branchbox.tech" in msg["From"]
    assert msg["Reply-To"] == "sibani@branchbox.tech"
    assert conn.closed is True

    alert_res = await svc.send_admin_alert(
        subject="Disk Pressure Alert",
        text_body="Builder disk at 78%.",
    )
    assert alert_res.sent is True
    assert alert_res.to == "rishi@branchbox.tech"
    assert _FakeSMTPBase.instances[1].sent_messages[0]["To"] == "rishi@branchbox.tech"
    assert _FakeSMTPBase.instances[1].sent_messages[0]["Reply-To"] is None


@pytest.mark.asyncio
async def test_mailer_supports_starttls_on_port_587(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeSMTPBase.instances = []
    monkeypatch.setattr(mailer_mod.smtplib, "SMTP", _FakeSMTPBase)

    cfg = Settings(
        SMTP_HOST="smtp.titan.email",
        SMTP_PORT=587,
        SMTP_SECURE=False,
        SMTP_USER="rishi@branchbox.tech",
        SMTP_PASSWORD="titan-secret-password",
        SMTP_FROM_NAME="BranchBox",
        SMTP_FROM_EMAIL="rishi@branchbox.tech",
        ADMIN_EMAIL="rishi@branchbox.tech",
        SUPPORT_EMAIL="sibani@branchbox.tech",
    )
    svc = MailerService(cfg)

    res = await svc.send_user_email(
        to_email="dev@example.com",
        subject="STARTTLS Test",
        text_body="Hello via 587",
    )
    assert res.sent is True
    conn = _FakeSMTPBase.instances[0]
    assert conn.port == 587
    assert conn.starttls_calls == 1
    assert conn.ehlo_calls >= 2
    assert conn.login_args == ("rishi@branchbox.tech", "titan-secret-password")


def test_admin_test_email_endpoint_enforces_admin_and_mocks_smtp(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeSMTPBase.instances = []
    monkeypatch.setattr(mailer_mod.smtplib, "SMTP_SSL", _FakeSMTPBase)

    app, test_settings, *_ = isolated_app
    test_settings.admin_bypass_token = "adm-secret-token"
    test_settings.smtp_host = "smtp.titan.email"
    test_settings.smtp_port = 465
    test_settings.smtp_secure = True
    test_settings.smtp_user = "rishi@branchbox.tech"
    test_settings.smtp_password = "titan-secret-password"
    test_settings.smtp_from_name = "BranchBox"
    test_settings.smtp_from_email = "rishi@branchbox.tech"
    test_settings.admin_email = "rishi@branchbox.tech"
    test_settings.support_email = "sibani@branchbox.tech"
    app.state.mailer = MailerService(test_settings)

    tc = TestClient(app)

    # 1. Unauthenticated denied
    assert tc.post("/api/admin/test-email", json={}).status_code == 401

    # 2. Non-admin user denied (403)
    login_resp = tc.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "alice", "mode": "passcode"},
    )
    assert login_resp.status_code == 200
    tok_resp = tc.post(
        "/api/auth/token",
        headers={"X-CSRF-Token": login_resp.json()["csrf_token"], "Origin": "http://localhost:3002"},
    )
    assert tok_resp.status_code == 200
    non_admin_hdrs = {"Authorization": f"Bearer {tok_resp.json()['token']}"}
    assert tc.post("/api/admin/test-email", headers=non_admin_hdrs, json={}).status_code == 403

    # 3. Admin bypass token succeeds & defaults recipient to ADMIN_EMAIL with Reply-To SUPPORT_EMAIL
    admin_hdrs = {"X-BranchBox-Admin-Key": "adm-secret-token"}
    r_default = tc.post("/api/admin/test-email", headers=admin_hdrs, json={})
    assert r_default.status_code == 200, r_default.text
    d1 = r_default.json()
    assert d1["ok"] is True
    assert d1["sent"] is True
    assert d1["skipped"] is False
    assert d1["to"] == "rishi@branchbox.tech"
    assert d1["from_email"] == "rishi@branchbox.tech"
    assert d1["reply_to"] == "sibani@branchbox.tech"

    # 4. Explicit custom recipient works cleanly
    r_custom = tc.post("/api/admin/test-email", headers=admin_hdrs, json={"to": "sibani@branchbox.tech"})
    assert r_custom.status_code == 200, r_custom.text
    assert r_custom.json()["to"] == "sibani@branchbox.tech"
    assert len(_FakeSMTPBase.instances) == 2

    # 5. Header injection attempt is rejected
    r_bad = tc.post("/api/admin/test-email", headers=admin_hdrs, json={"to": "bad@example.com\r\nBcc: evil@x.com"})
    assert r_bad.status_code == 400

    # 6. SMTP errors surface cleanly without leaking secrets
    def _fail_ssl(*_args: Any, **_kwargs: Any) -> Any:
        raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Authentication failed")

    monkeypatch.setattr(mailer_mod.smtplib, "SMTP_SSL", _fail_ssl)
    r_err = tc.post("/api/admin/test-email", headers=admin_hdrs, json={})
    assert r_err.status_code == 502
    assert "titan-secret-password" not in r_err.text
