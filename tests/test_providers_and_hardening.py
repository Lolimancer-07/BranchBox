from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from app.config import Settings
from app.schemas import BackingServiceConfig, DetectedStack
from app.services import compose_translate, detector, git_provider, health_prober
from app.services.backing_services import BackingRequirements, resolve_backing_image
from app.services.builder import _JINJA_ENV
from app.services.diagnostics import classify_failure, scrub_diagnostic_text
from app.services.sandbox_manager import (
    SandboxManager,
    SandboxStartupError,
    apply_runtime_resource_env,
)
from app.services.security_policy import SecurityPolicyError
from docker.errors import NotFound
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
        (
            "/api/sessions",
            {
                "repo_url": "https://gitlab.com/acme/app",
                "branches": ["main"],
                "manual_config": {"runtime": "node20", "start_command": "npm start", "app_port": 3000},
            },
        ),
    ):
        resp = tc.post(path, headers=auth_headers, json=payload)
        assert resp.status_code == 422
        assert "PRIVATE_REPOS_ENABLED=false" in resp.json()["detail"]


def test_bb_node_build_helper_retries_next_without_typecheck_and_restores_config(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available on test runner")

    helper_path = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "orchestrator"
        / "app"
        / "templates"
        / "bb_node_build.mjs"
    )

    ts_app = tmp_path / "next-ts-app"
    (ts_app / "node_modules" / "next").mkdir(parents=True)
    (ts_app / "package.json").write_text(
        json.dumps({"name": "next-ts-app", "dependencies": {"next": "16.3.4"}}),
        encoding="utf-8",
    )
    (ts_app / "node_modules" / "next" / "package.json").write_text(
        json.dumps({"name": "next", "version": "16.3.4"}),
        encoding="utf-8",
    )
    orig_ts = 'const nextConfig = { images: { unoptimized: true } };\nexport default nextConfig;\n'
    (ts_app / "next.config.ts").write_text(orig_ts, encoding="utf-8")
    (ts_app / "build.mjs").write_text(
        """
import fs from "node:fs";
import path from "node:path";

const cfg = fs.readFileSync(path.join(process.cwd(), "next.config.ts"), "utf8");
if (!cfg.includes("ignoreBuildErrors: true")) {
  console.error("TypeScript error simulated on strict pass");
  process.exit(1);
}
if (!String(process.env.NODE_OPTIONS || "").includes("--max-old-space-size=1536")) {
  console.error("Expected --max-old-space-size=1536 in NODE_OPTIONS");
  process.exit(2);
}
fs.mkdirSync(path.join(process.cwd(), ".next"), { recursive: true });
fs.writeFileSync(path.join(process.cwd(), ".next", "BUILD_ID"), "fake-build-id\\n", "utf8");
""".lstrip(),
        encoding="utf-8",
    )

    clean_env = {k: v for k, v in os.environ.items() if k != "NODE_OPTIONS"}
    res = subprocess.run(
        [node_bin, str(helper_path), "--dir", str(ts_app), "--cmd", "node build.mjs"],
        capture_output=True,
        text=True,
        env=clean_env,
        timeout=20,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    assert (ts_app / ".next" / "BUILD_ID").read_text(encoding="utf-8").strip() == "fake-build-id"
    assert (ts_app / "next.config.ts").read_text(encoding="utf-8") == orig_ts
    assert not (ts_app / "next.config.branchbox_orig.ts").exists()
    assert "Next.js production fallback build succeeded" in res.stdout

    mjs_app = tmp_path / "next-mjs-app"
    (mjs_app / "node_modules" / "next").mkdir(parents=True)
    (mjs_app / "package.json").write_text(
        json.dumps({"name": "next-mjs-app", "dependencies": {"next": "16.3.4"}}),
        encoding="utf-8",
    )
    (mjs_app / "node_modules" / "next" / "package.json").write_text(
        json.dumps({"name": "next", "version": "16.3.4"}),
        encoding="utf-8",
    )
    orig_mjs = 'export default { images: { unoptimized: true } };\n'
    (mjs_app / "next.config.mjs").write_text(orig_mjs, encoding="utf-8")
    (mjs_app / "build.mjs").write_text(
        """
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const mod = await import(pathToFileURL(path.join(process.cwd(), "next.config.mjs")).href + `?t=${Date.now()}`);
const resolved = mod.default;
if (!resolved?.typescript?.ignoreBuildErrors) {
  process.exit(1);
}
if (!resolved?.images?.unoptimized || "eslint" in resolved) {
  process.exit(3);
}
fs.mkdirSync(path.join(process.cwd(), ".next"), { recursive: true });
fs.writeFileSync(path.join(process.cwd(), ".next", "BUILD_ID"), "mjs-build-id\\n", "utf8");
""".lstrip(),
        encoding="utf-8",
    )

    res_mjs = subprocess.run(
        [node_bin, str(helper_path), "--dir", str(mjs_app), "--cmd", "node build.mjs"],
        capture_output=True,
        text=True,
        env=clean_env,
        timeout=20,
        check=False,
    )
    assert res_mjs.returncode == 0, res_mjs.stderr or res_mjs.stdout
    assert (mjs_app / ".next" / "BUILD_ID").read_text(encoding="utf-8").strip() == "mjs-build-id"
    assert (mjs_app / "next.config.mjs").read_text(encoding="utf-8") == orig_mjs
    assert not (mjs_app / "next.config.branchbox_orig.mjs").exists()


def test_polyglot_ml_mem_limit_defaults_to_3g() -> None:
    settings = Settings()
    assert settings.polyglot_ml_mem_limit == "3g"
    assert settings.get_resource_limits("polyglot_ml").mem_limit == "3g"


def test_apply_runtime_resource_env_and_sandbox_manager_injection(tmp_path: Path) -> None:
    polyglot_stack = DetectedStack(
        mode="polyglot_supervisor",
        resource_profile="polyglot_ml",
        has_node=True,
        has_python=True,
        has_ml=True,
    )
    env_poly: dict[str, str] = {}
    apply_runtime_resource_env(env_poly, polyglot_stack, 3 * 1024 * 1024 * 1024)
    assert env_poly["NODE_OPTIONS"] == "--max-old-space-size=1536"
    assert env_poly["OMP_NUM_THREADS"] == "2"
    assert env_poly["OPENBLAS_NUM_THREADS"] == "2"
    assert env_poly["MKL_NUM_THREADS"] == "2"
    assert env_poly["NUMEXPR_NUM_THREADS"] == "2"
    assert env_poly["TORCH_NUM_THREADS"] == "2"

    std_stack = DetectedStack(mode="nixpacks", resource_profile="standard", has_node=True)
    env_std: dict[str, str] = {"NODE_OPTIONS": "--inspect"}
    apply_runtime_resource_env(env_std, std_stack, 512 * 1024 * 1024)
    assert env_std["NODE_OPTIONS"] == "--inspect --max-old-space-size=281"
    assert "OMP_NUM_THREADS" not in env_std

    custom_env = {"NODE_OPTIONS": "--max-old-space-size=768", "OMP_NUM_THREADS": "4"}
    apply_runtime_resource_env(custom_env, polyglot_stack, 3 * 1024 * 1024 * 1024)
    assert custom_env["NODE_OPTIONS"] == "--max-old-space-size=768"
    assert custom_env["OMP_NUM_THREADS"] == "4"
    assert custom_env["OPENBLAS_NUM_THREADS"] == "2"

    captured_runs: list[dict[str, Any]] = []
    captured_creates: list[dict[str, Any]] = []

    class _StubNet:
        def __init__(self) -> None:
            self.attrs: dict[str, Any] = {"Containers": {}}

        def reload(self) -> None:
            return None

        def connect(self, *_a: Any, **_kw: Any) -> None:
            return None

    class _StubNetworks:
        def __init__(self) -> None:
            self._nets: dict[str, _StubNet] = {}

        def get(self, name: str) -> _StubNet:
            if name in self._nets:
                return self._nets[name]
            if name.startswith("branchbox-iso-"):
                raise NotFound(name)
            return _StubNet()

        def create(self, name: str, *_a: Any, **_kw: Any) -> _StubNet:
            net = _StubNet()
            self._nets[name] = net
            return net

    class _StubContainers:
        def get(self, name: str) -> Any:
            raise NotFound(name)

        def list(self, **_kw: Any) -> list[Any]:
            return []

        def run(self, **kwargs: Any) -> Any:
            captured_runs.append(kwargs)
            return SimpleNamespace(id="app-container-1")

        def create(self, **kwargs: Any) -> Any:
            captured_creates.append(kwargs)
            return SimpleNamespace(id=f"container-{len(captured_creates)}", start=lambda: None, remove=lambda force=True: None)

    stub_docker = SimpleNamespace(
        info=lambda: {"Runtimes": {"runc": {}, "runsc": {}}},
        networks=_StubNetworks(),
        images=SimpleNamespace(get=lambda ref: SimpleNamespace(id=ref)),
        containers=_StubContainers(),
        api=SimpleNamespace(create_endpoint_config=lambda **kw: kw),
    )

    settings = Settings(
        SANDBOX_BASE_DIR=tmp_path / "sb",
        SANDBOX_RUNTIME="runsc",
        REQUIRE_GVISOR=True,
        PREVIEW_DOMAIN="localtest.me",
    )
    mgr = SandboxManager(settings=settings, docker_client=stub_docker)  # type: ignore[arg-type]

    asyncio.run(
        mgr.start_branch_container(
            session_id="sess1",
            instance_id="sess1-0",
            owner="acme",
            repo="uav",
            branch_name="main",
            branch_slug="main-uav-sess1",
            stack=polyglot_stack,
            secondary_urls={},
            public_env={},
            hydrated_env={"OPENBLAS_NUM_THREADS": "3"},
        )
    )

    assert len(captured_runs) == 0
    assert len(captured_creates) == 2
    run_call = next(c for c in captured_creates if c["runtime"] == "runsc")
    tap_call = next(c for c in captured_creates if c["runtime"] == "runc")
    assert run_call["mem_limit"] == "3g"
    assert run_call["environment"]["NODE_OPTIONS"] == "--max-old-space-size=1536"
    assert run_call["environment"]["OMP_NUM_THREADS"] == "2"
    assert run_call["environment"]["OPENBLAS_NUM_THREADS"] == "3"
    assert tap_call["labels"]["branchbox.runtime"] == "runc"
