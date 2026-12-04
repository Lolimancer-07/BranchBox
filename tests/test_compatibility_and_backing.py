from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from app.services.backing_services import (
    BackingRequirements,
    compute_backing_env,
    detect_backing_requirements,
    start_backing_services,
)
from app.services.detector import detect_stack
from app.services.detectors.capabilities import _detect_python_version_hint
from app.services.health_prober import probe_http_via_traefik

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_uav_digital_twin_prefers_polyglot_over_partial_root_dockerfile(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM python:3.11-slim\nCMD [\"python\", \"inference.py\"]\n", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n  mqtt:\n    image: eclipse-mosquitto:2\n  backend:\n    build: .\n  web:\n    build: ./frontend\n",
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("numpy==2.5.3\npaho-mqtt==2.1.0\n", encoding="utf-8")
    (tmp_path / "inference.py").write_text("import numpy\nimport paho.mqtt.client as mqtt\n", encoding="utf-8")
    (tmp_path / "mosquitto.conf").write_text("listener 1883\nlistener 9001\n", encoding="utf-8")
    (tmp_path / "simulator").mkdir()
    (tmp_path / "simulator" / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
    (tmp_path / "package.json").write_text('{"dependencies": {"lucide-react": "^1.0.0"}}', encoding="utf-8")
    (tmp_path / "package-lock.json").write_text('{"lockfileVersion": 3}', encoding="utf-8")
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text(
        '{"name": "uav-ui", "packageManager": "pnpm@10.33.0", "dependencies": {"next": "14.2.0", "react": "18.3.0"}, "scripts": {"dev": "next dev", "build": "next build", "start": "next start"}}',
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path)
    assert stack.mode == "polyglot_supervisor"
    assert stack.python_version_hint == "3.12"
    assert stack.node_workdir == "frontend"
    assert stack.node_install_dir == "frontend"
    assert stack.node_is_monorepo is False
    assert stack.node_package_manager == "pnpm"
    assert stack.has_compose_file is True
    assert stack.compose_services_count >= 2
    assert stack.primary_web_port == 3000

    # When fallback re-runs without native Dockerfile allowed, polyglot still resolves cleanly.
    fallback_stack = detect_stack(tmp_path, allow_native_dockerfile=False)
    assert fallback_stack.mode == "polyglot_supervisor"


def test_single_container_dockerfile_stays_native_and_can_fallback(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\nEXPOSE 8080\nCMD [\"python\", \"app.py\"]\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    stack = detect_stack(tmp_path)
    assert stack.mode == "native_dockerfile"
    assert stack.primary_web_port == 8080

    fallback_stack = detect_stack(tmp_path, allow_native_dockerfile=False)
    assert fallback_stack.mode == "recipe"


def test_python_version_hint_detects_modern_numpy_and_explicit_pins(tmp_path: Path) -> None:
    assert _detect_python_version_hint(tmp_path, ["numpy==2.5.3\ntensorflow>=2.16"], "") == "3.12"
    (tmp_path / ".python-version").write_text("3.11.9\n", encoding="utf-8")
    assert _detect_python_version_hint(tmp_path, [], "") == "3.11"
    (tmp_path / ".python-version").write_text("3.13.1\n", encoding="utf-8")
    assert _detect_python_version_hint(tmp_path, [], "") == "3.12"


def test_bb_pip_install_relaxes_and_skips_incompatible_specs(tmp_path: Path, monkeypatch: Any) -> None:
    bb_pip = _load_module("bb_pip_install_test", "apps/orchestrator/app/templates/bb_pip_install.py")
    req = tmp_path / "requirements.txt"
    req.write_text("numpy==2.5.3\nfast-good==1.0.0\nbroken-pkg==99.9.9\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run_pip(args: list[str]) -> int:
        calls.append(args)
        if args == ["-r", str(req)]:
            return 1
        if args in (["numpy==2.5.3"], ["broken-pkg==99.9.9"], ["broken-pkg"]):
            return 1
        return 0

    monkeypatch.setattr(bb_pip, "_run_uv_pip", lambda _args: 1)
    monkeypatch.setattr(bb_pip, "_run_pip", fake_run_pip)
    bb_pip.install_requirements_file(req)

    assert ["numpy"] in calls
    assert ["fast-good==1.0.0"] in calls
    assert ["broken-pkg"] in calls


def test_egress_proxy_allowlist_covers_nix_ubuntu_and_toolchains_while_blocking_private_ips() -> None:
    proxy_mod = _load_module("egress_proxy_test", "apps/build-egress-proxy/proxy.py")
    allowlist = proxy_mod.parse_allowlist()

    for expected_host in (
        "cache.nixos.org",
        "channels.nixos.org",
        "tarballs.nixos.org",
        "archive.ubuntu.com",
        "security.ubuntu.com",
        "download.pytorch.org",
        "static.rust-lang.org",
        "sh.rustup.rs",
        "repo1.maven.org",
        "rubygems.org",
        "astral.sh",
        "production.cloudfront.docker.com",
    ):
        assert proxy_mod.is_host_allowlisted(expected_host, allowlist) is True

    assert proxy_mod.is_host_allowlisted("evil.example.com", allowlist) is False
    assert proxy_mod.is_public_ip("127.0.0.1") is False
    assert proxy_mod.is_public_ip("10.0.0.5") is False
    assert proxy_mod.is_public_ip("169.254.169.254") is False
    assert proxy_mod.is_public_ip("1.1.1.1") is True


def test_backing_services_avoid_false_positives_on_simple_node_and_uav(tmp_path: Path) -> None:
    express_dir = tmp_path / "express"
    express_dir.mkdir()
    (express_dir / "package.json").write_text('{"name": "hello", "dependencies": {"express": "^4.19.0"}}', encoding="utf-8")
    reqs_express = detect_backing_requirements(express_dir)
    assert reqs_express.needs_postgres is False
    assert reqs_express.needs_redis is False

    uav_dir = tmp_path / "uav"
    uav_dir.mkdir()
    (uav_dir / "requirements.txt").write_text("numpy==2.5.3\npaho-mqtt==2.1.0\n", encoding="utf-8")
    (uav_dir / "docker-compose.yml").write_text("services:\n  mosquitto:\n    image: eclipse-mosquitto:2\n", encoding="utf-8")
    reqs_uav = detect_backing_requirements(uav_dir)
    assert reqs_uav.needs_postgres is False
    assert reqs_uav.needs_redis is False


def test_backing_services_detect_and_rewrite_postgres_and_redis(tmp_path: Path) -> None:
    app_dir = tmp_path / "fullstack"
    app_dir.mkdir()
    (app_dir / "requirements.txt").write_text("fastapi\npsycopg2-binary==2.9.9\nredis>=5.0\n", encoding="utf-8")
    (app_dir / ".env.example").write_text(
        "DATABASE_URL=postgresql://devuser:devpass@localhost:5432/appdb\nREDIS_URL=redis://:secret@127.0.0.1:6379/2\n",
        encoding="utf-8",
    )

    hydrated = {
        "DATABASE_URL": "postgresql://devuser:devpass@localhost:5432/appdb",
        "REDIS_URL": "redis://:secret@127.0.0.1:6379/2",
        "REDIS_PASSWORD": "secret",
    }
    reqs = detect_backing_requirements(app_dir, hydrated)
    assert reqs.needs_postgres is True
    assert reqs.needs_redis is True

    env_map = compute_backing_env(
        hydrated,
        postgres_creds=("devuser", "devpass", "appdb"),
        redis_started=True,
        explicit_sqlite=reqs.explicit_sqlite,
    )
    assert env_map["DATABASE_URL"] == "postgresql://devuser:devpass@postgres:5432/appdb"
    assert env_map["PGHOST"] == "postgres"
    assert env_map["REDIS_URL"] == "redis://redis:6379/2"
    assert env_map["REDIS_HOST"] == "redis"
    assert env_map["REDIS_PASSWORD"] == ""


def test_start_backing_services_skips_cleanly_when_images_not_cached() -> None:
    from docker.errors import ImageNotFound

    class _FakeImages:
        def get(self, _name: str) -> None:
            raise ImageNotFound("missing")

    class _FakeDocker:
        images = _FakeImages()

    started = start_backing_services(
        _FakeDocker(),
        session_id="sess1",
        instance_id="inst1",
        net_name="branchbox-iso-inst1",
        effective_runtime="runc",
        requirements=BackingRequirements(needs_postgres=True, needs_redis=True),
    )
    assert started.postgres_running is False
    assert started.redis_running is False
    assert any("not cached locally" in note for note in started.notes)


async def test_probe_http_via_traefik_rejects_websocket_426_as_primary_http() -> None:
    import httpx

    def _make_handler(status_code: int) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if "/api/http/routers/" in request.url.path:
                return httpx.Response(200, json={"status": "enabled"})
            return httpx.Response(status_code, text="resp")

        return httpx.MockTransport(handler)

    async with httpx.AsyncClient(transport=_make_handler(426)) as client_426:
        router_ok, http_ok, code, _err = await probe_http_via_traefik(
            client_426,
            "http://traefik:8080",
            "http://traefik:80",
            "branchbox-x",
            "example.localtest.me",
        )
        assert router_ok is True
        assert http_ok is False
        assert code == 426

    async with httpx.AsyncClient(transport=_make_handler(200)) as client_200:
        router_ok, http_ok, code, _err = await probe_http_via_traefik(
            client_200,
            "http://traefik:8080",
            "http://traefik:80",
            "branchbox-x",
            "example.localtest.me",
        )
        assert router_ok is True
        assert http_ok is True
        assert code == 200


async def test_docker_proxy_unix_json_get_reassembles_chunked_stream() -> None:
    import asyncio
    import json

    dp = _load_module("docker_proxy_test", "apps/docker-proxy/proxy.py")
    payload = json.dumps({"Config": {"Labels": {"branchbox.managed": "true"}}, "Pad": "x" * 70000}).encode("utf-8")
    raw_resp = (
        f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
    ).encode("ascii") + payload

    class _SplitReader:
        def __init__(self, data: bytes, chunk_size: int = 8192) -> None:
            self._data = data
            self._pos = 0
            self._chunk_size = chunk_size

        async def read(self, n: int = 65536) -> bytes:
            if self._pos >= len(self._data):
                return b""
            end = min(self._pos + min(n, self._chunk_size), len(self._data))
            out = self._data[self._pos : end]
            self._pos = end
            await asyncio.sleep(0)
            return out

    class _DummyWriter:
        def write(self, _d: bytes) -> None:
            return None

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

        async def wait_closed(self) -> None:
            return None

    async def fake_conn(_sock: str):
        return _SplitReader(raw_resp), _DummyWriter()

    orig_open = dp.asyncio.open_unix_connection
    dp.asyncio.open_unix_connection = fake_conn
    try:
        code, info = await dp._unix_json_get("/containers/abc/json")
    finally:
        dp.asyncio.open_unix_connection = orig_open

    assert code == 200
    assert isinstance(info, dict)
    assert info["Config"]["Labels"]["branchbox.managed"] == "true"


def test_all_jinja_templates_compile_and_render_cleanly(tmp_path: Path) -> None:
    from app.services.builder import _JINJA_ENV

    templates_dir = REPO_ROOT / "apps" / "orchestrator" / "app" / "templates"
    for tmpl_path in templates_dir.glob("*.j2"):
        _JINJA_ENV.get_template(tmpl_path.name)

    (tmp_path / "package.json").write_text(
        '{"name": "app", "packageManager": "pnpm@10.33.0", "dependencies": {"next": "15.0.0"}, "scripts": {"dev": "next dev", "build": "next build", "start": "next start"}}',
        encoding="utf-8",
    )
    stack = detect_stack(tmp_path)
    rendered_std = _JINJA_ENV.get_template("Dockerfile.standard.j2").render(
        stack=stack,
        prewarmed_base="",
        prewarmed_has_node=False,
        python_base_image="python:3.12-slim",
        primary_port=3000,
        start_cmd_json='"npm start"',
    )
    rendered_poly = _JINJA_ENV.get_template("Dockerfile.polyglot.j2").render(
        stack=stack,
        prewarmed_base="",
        prewarmed_has_supervisor=False,
        prewarmed_has_c_mosquitto=False,
        prewarmed_has_node=False,
        python_base_image="python:3.12-slim",
        polyglot_pyproject_dirs=[],
        exposed_ports=[3000],
    )
    assert "npm install -g --force" in rendered_std
    assert "pnpm_config_manage_package_manager_versions=false" in rendered_poly
    web_svc = next(s for s in stack.services if s.is_primary_web)
    assert "--webpack" in web_svc.cmd


def test_compose_with_skipped_app_services_and_mosquitto_falls_back_to_heuristic(tmp_path: Path) -> None:
    """When compose rejects all app services (e.g. depends_on/host volumes), broker-only must not mask heuristic web/backend."""
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\nCMD [\"python\", \"backend/inference.py\"]\n", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text(
        (
            "services:\n"
            "  mosquitto:\n"
            "    image: eclipse-mosquitto:2.0\n"
            "  backend:\n"
            "    build: .\n"
            "    volumes:\n"
            "      - ./data:/app/data\n"
            "    depends_on:\n"
            "      - mosquitto\n"
            "  frontend:\n"
            "    build: ./frontend\n"
            "    depends_on:\n"
            "      - backend\n"
        ),
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("paho-mqtt\nwebsockets\n", encoding="utf-8")
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "inference.py").write_text(
        "import asyncio, websockets\nasync def main(): pass\nif __name__ == '__main__':\n    asyncio.run(main())\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text(
        '{"name": "ui", "packageManager": "pnpm@10.33.0", "dependencies": {"next": "15.0.0"}, "scripts": {"dev": "next dev", "build": "next build", "start": "next start"}}',
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path)
    assert stack.source == "heuristic"
    assert stack.mode == "polyglot_supervisor"
    kinds = {s.kind for s in stack.services}
    assert "broker" in kinds
    assert "node_web" in kinds
    assert any(s.is_primary_web and s.port == 3000 for s in stack.services)


async def test_priority_build_scheduler_redis_slot_acquire_and_release() -> None:
    from app.services.build_scheduler import PriorityBuildScheduler

    calls: list[tuple[str, tuple[object, ...]]] = []

    class _FakeRedis:
        async def eval(self, script: str, numkeys: int, *args: object) -> int:
            calls.append(("acquire" if "ZADD" in script else "release", args))
            return 1

    sched = PriorityBuildScheduler(max_concurrent=2, per_session_limit=1, redis_client=_FakeRedis())  # type: ignore[arg-type]
    async with sched.slot("sess-redis-test"):
        assert sched.active_count == 1
    assert [c[0] for c in calls] == ["acquire", "release"]
