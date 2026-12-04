from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from app.schemas import BackingServiceConfig
from app.services import compose_translate, detector, git_provider, health_prober
from app.services.backing_services import BackingRequirements, resolve_backing_image
from app.services.builder import _JINJA_ENV
from app.services.diagnostics import classify_failure, scrub_diagnostic_text
from app.services.sandbox_manager import SandboxStartupError
from app.services.security_policy import SecurityPolicyError
from fastapi.testclient import TestClient


def test_git_provider_parses_multi_provider_urls_and_rejects_ssrf(tmp_path: Path) -> None:
    gl = git_provider.parse_git_repo_url("https://gitlab.com/group/subgroup/service.git")
    assert gl.provider == "gitlab"
    assert gl.owner == "group/subgroup"
    assert gl.repo == "service"
    assert gl.canonical_url == "https://gitlab.com/group/subgroup/service"

    bb = git_provider.parse_git_repo_url("https://bitbucket.org/team/repo")
    assert bb.provider == "bitbucket"
    assert git_provider.git_auth_header_args(bb.canonical_url, "secret-tok", provider=bb.provider)

    gt = git_provider.parse_git_repo_url("https://codeberg.org/org/app")
    assert gt.provider == "gitea"

    for bad in (
        "git@github.com:org/repo.git",
        "https://user:pass@github.com/org/repo",
        "https://127.0.0.1/org/repo",
        "https://localhost/org/repo",
        "http://github.com/org/repo",
        "https://github.com/org/repo?token=abc",
    ):
        with pytest.raises(SecurityPolicyError):
            git_provider.parse_git_repo_url(bad, sandbox_base_dir=tmp_path)


def test_validate_submodule_config_blocks_unsafe_urls_and_limits(tmp_path: Path) -> None:
    good_dir = tmp_path / "good"
    good_dir.mkdir()
    (good_dir / ".gitmodules").write_text(
        '[submodule "lib"]\n\tpath = libs/a\n\turl = https://github.com/acme/lib.git\n',
        encoding="utf-8",
    )
    urls = git_provider.validate_submodule_config(good_dir, max_submodules=2)
    assert urls == ["https://github.com/acme/lib"]

    bad_dir = tmp_path / "bad_ssrf"
    bad_dir.mkdir()
    (bad_dir / ".gitmodules").write_text(
        '[submodule "evil"]\n\tpath = libs/evil\n\turl = http://127.0.0.1/private.git\n',
        encoding="utf-8",
    )
    with pytest.raises(SecurityPolicyError):
        git_provider.validate_submodule_config(bad_dir, max_submodules=5)

    over_dir = tmp_path / "over_limit"
    over_dir.mkdir()
    (over_dir / ".gitmodules").write_text(
        '[submodule "a"]\n\tpath = a\n\turl = https://github.com/acme/a.git\n'
        '[submodule "b"]\n\tpath = b\n\turl = https://github.com/acme/b.git\n',
        encoding="utf-8",
    )
    with pytest.raises(SecurityPolicyError):
        git_provider.validate_submodule_config(over_dir, max_submodules=1)


def test_compose_translate_python_infers_frameworks_instead_of_sleep(tmp_path: Path) -> None:
    fastapi_dir = tmp_path / "fastapi"
    fastapi_dir.mkdir()
    (fastapi_dir / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (fastapi_dir / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    cmd = compose_translate._default_python_cmd(fastapi_dir, port=8000)
    assert "sleep infinity" not in cmd
    assert "uvicorn" in cmd

    django_dir = tmp_path / "django"
    django_dir.mkdir()
    (django_dir / "manage.py").write_text("print('django')\n", encoding="utf-8")
    d_cmd = compose_translate._default_python_cmd(django_dir, port=8000)
    assert "manage.py runserver" in d_cmd


def test_detector_supports_c3_languages_without_static_html_shadowing(tmp_path: Path) -> None:
    dart_repo = tmp_path / "dart-app"
    (dart_repo / "public").mkdir(parents=True)
    (dart_repo / "public" / "index.html").write_text("<h1>Hello</h1>", encoding="utf-8")
    (dart_repo / "pubspec.yaml").write_text("name: demo_dart\ndependencies:\n  shelf: ^1.4.0\n", encoding="utf-8")
    (dart_repo / "bin").mkdir()
    (dart_repo / "bin" / "server.dart").write_text("void main() {}\n", encoding="utf-8")
    dart_stack = detector.detect_stack(dart_repo)
    assert dart_stack.mode == "recipe"
    assert "Dart" in dart_stack.languages
    rendered = _JINJA_ENV.get_template("Dockerfile.recipe.j2").render(
        stack=dart_stack,
        primary_port=dart_stack.primary_web_port or 3000,
        start_cmd_json=json.dumps(dart_stack.services[0].cmd if dart_stack.services else "dart run"),
    )
    assert "FROM dart:stable" in rendered

    ruby_repo = tmp_path / "ruby-app"
    (ruby_repo / "public").mkdir(parents=True)
    (ruby_repo / "public" / "index.html").write_text("<h1>Static asset</h1>", encoding="utf-8")
    (ruby_repo / "Gemfile").write_text('source "https://rubygems.org"\ngem "rails"\n', encoding="utf-8")
    ruby_stack = detector.detect_stack(ruby_repo)
    assert ruby_stack.mode != "static_html"
    assert "Ruby" in ruby_stack.languages


def test_backing_image_version_and_custom_database_env_var() -> None:
    assert resolve_backing_image("postgres", "15-alpine") == "postgres:15-alpine"
    assert resolve_backing_image("postgres", "invalid tag; rm -rf /") == "postgres:16-alpine"

    req = BackingRequirements()
    req.apply_declared(
        [
            BackingServiceConfig(
                kind="postgres",
                version="15-alpine",
                database="orders_db",
                env_var="ORDERS_DATABASE_URL",
            )
        ]
    )
    assert req.needs_postgres is True
    assert req.versions["postgres"] == "15-alpine"
    assert req.databases["postgres"] == "orders_db"
    assert req.env_vars["postgres"] == "ORDERS_DATABASE_URL"


def test_loopback_forwarder_executes_relay_on_container() -> None:
    fake_container = MagicMock()
    fake_container.exec_run.return_value = MagicMock(exit_code=0, output=b"")
    fake_docker = MagicMock()
    fake_docker.containers.get.return_value = fake_container

    ok = health_prober.start_loopback_forwarder(fake_docker, "cid-123", port=3000)
    assert ok is True
    fake_container.exec_run.assert_called_once()
    cmd = fake_container.exec_run.call_args[0][0]
    assert "socat TCP-LISTEN:3000" in cmd[2]
    assert "TCP:127.0.0.1:3000" in cmd[2]


def test_build_egress_proxy_blocks_ipv4_mapped_ipv6() -> None:
    proxy_path = Path(__file__).resolve().parent.parent / "apps" / "build-egress-proxy" / "proxy.py"
    spec = importlib.util.spec_from_file_location("build_egress_proxy_mod", proxy_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.is_public_ip("::ffff:127.0.0.1") is False
    assert mod.is_public_ip("::ffff:169.254.169.254") is False
    assert mod.is_public_ip("8.8.8.8") is True


def test_diagnostics_classify_and_scrub_secrets_and_paths() -> None:
    cleaned = scrub_diagnostic_text(
        "Failed cloning https://oauth2:glpat-secret123@gitlab.com/org/repo at /tmp/branchbox-sess1/src",
        secret_values=["glpat-secret123"],
    )
    assert "glpat-secret123" not in cleaned
    assert "<workspace>" in cleaned

    detail = classify_failure(
        SandboxStartupError("port scan timed out: only listening on 127.0.0.1:8000"),
        failing_stage="health_probe",
        logs=["ERROR: server bound to 127.0.0.1:8000 with token ghp_secret999"],
        secret_values=["ghp_secret999"],
    )
    assert detail.error_code == "loopback_bind"
    assert detail.retryable_with_overrides is True
    assert all("ghp_secret999" not in line for line in detail.log_tail)


def test_private_token_endpoints_respect_private_repos_flag(isolated_app: Any) -> None:
    app, settings, _orch, _snaps, _redis = isolated_app
    tc = TestClient(app)
    login = tc.post("/api/auth/login", json={"access_key": "user-passcode-123", "mode": "passcode"})
    csrf = login.json()["csrf_token"]
    bearer = tc.post(
        "/api/auth/token",
        headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"},
    ).json()["token"]
    auth_headers = {"Authorization": f"Bearer {bearer}", "X-Git-Token": "glpat-private-token-123"}

    settings.private_repos_enabled = False
    for path, payload in (
        ("/api/repos/branches", {"repo_url": "https://gitlab.com/acme/app"}),
        ("/api/repos/inspect", {"repo_url": "https://gitlab.com/acme/app"}),
        ("/api/sessions", {"repo_url": "https://gitlab.com/acme/app", "branches": ["main"]}),
    ):
        resp = tc.post(path, headers=auth_headers, json=payload)
        assert resp.status_code == 422
        assert "PRIVATE_REPOS_ENABLED=false" in resp.json()["detail"]
