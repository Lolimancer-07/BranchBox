from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_tap_proxy_redacts_secrets_and_rewrites_frame_ancestors(monkeypatch) -> None:
    monkeypatch.setenv("BRANCHBOX_FRAME_ANCESTORS", "frame-ancestors 'self' https://branchbox.dev")
    spec = importlib.util.spec_from_file_location(
        "branchbox_tap_proxy_test",
        REPO_ROOT / "apps" / "tap-sidecar" / "tap_proxy.py",
    )
    assert spec and spec.loader
    tap_mod = importlib.util.module_from_spec(spec)
    sys.modules["branchbox_tap_proxy_test"] = tap_mod
    spec.loader.exec_module(tap_mod)

    csp = tap_mod.sanitize_csp("default-src 'self'; frame-ancestors 'none'")
    assert "frame-ancestors 'self' https://branchbox.dev" in csp
    assert "'none'" not in csp

    ev = tap_mod.build_event(
        channel="http",
        method="POST",
        path="/login?token=secret123&ok=1",
        status_code=200,
        latency_ms=12.3,
        correlation_id="corr-1",
        content_type="application/json",
        payload_json={"access_token": "jwt-secret", "status": "ok"},
    )
    assert "secret123" not in ev["path"]
    assert "ok=1" in ev["path"]
    assert ev["payload_json"]["access_token"] == "***REDACTED***"
    assert ev["payload_json"]["status"] == "ok"
