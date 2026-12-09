from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.main import _require_internal_peer
from app.models import OAuthToken, Project, User
from app.schemas import BranchInstance, DetectedStack, SandboxSession, ServiceSpec
from app.services.builder import (
    _build_with_buildx,
    _create_sanitized_context_tar,
    _ensure_fast_dockerignore,
    scrub_git_config_credentials,
)
from app.services.git_credentials import format_github_noreply_email
from app.services.sandbox_manager import SandboxManager
from docker.errors import NotFound
from fastapi import HTTPException
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


async def _seed_user_and_login(
    app: Any,
    tc: TestClient,
    *,
    user_id: str,
    github_id: int,
    username: str,
    email: str | None = None,
    display_name: str | None = None,
    access_token: str = "ghu_initial_secret_token",  # noqa: S107 - test fixture token
    refresh_token: str | None = "ghr_initial_refresh_token",  # noqa: S107 - test fixture token
    expires_at: datetime | None = None,
) -> str:
    now = datetime.now(UTC)
    exp = expires_at or (now + timedelta(hours=1))
    async with app.state.db.session() as s:
        async with s.begin():
            s.add(
                User(
                    id=user_id,
                    github_id=github_id,
                    username=username,
                    email=email,
                    display_name=display_name or username,
                    created_at=now,
                    updated_at=now,
                )
            )
            s.add(
                OAuthToken(
                    user_id=user_id,
                    provider="github",
                    access_token_enc=app.state.crypto_service.encrypt(access_token),
                    refresh_token_enc=(
                        app.state.crypto_service.encrypt(refresh_token) if refresh_token else None
                    ),
                    expires_at=exp,
                    refresh_expires_at=now + timedelta(days=30),
                    updated_at=now,
                )
            )
    tok, csrf, _ = app.state.auth_service.issue_session_cookie_token(
        user_id=user_id,
        role="user",
        scopes=("sessions", "terminal"),
    )
    tc.cookies.set("branchbox_auth", tok)
    return csrf


def test_workspace_egress_proxy_allowlist_and_ssrf_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EGRESS_PROXY_MODE", "workspace")
    monkeypatch.delenv("WORKSPACE_EGRESS_ALLOWLIST", raising=False)
    monkeypatch.delenv("EGRESS_ALLOWLIST", raising=False)
    proxy_mod = _load_module(
        "branchbox_workspace_egress_proxy_test",
        REPO_ROOT / "apps" / "build-egress-proxy" / "proxy.py",
    )

    allowlist = proxy_mod.parse_allowlist()
    for allowed_host in (
        "github.com",
        "GitHub.COM",
        "api.github.com",
        "objects.githubusercontent.com",
        "gitlab.com",
        "bitbucket.org",
        "registry.npmjs.org",
        "pypi.org",
        "files.pythonhosted.org",
    ):
        assert proxy_mod.is_host_allowlisted(allowed_host, allowlist), allowed_host

    for blocked_host in (
        "evil.example.com",
        "evilgithub.com",
        "not-github.com",
        "internal.corp",
        "localhost",
        "169.254.169.254",
    ):
        assert not proxy_mod.is_host_allowlisted(blocked_host, allowlist), blocked_host

    for ssrf_ip in (
        "169.254.169.254",
        "169.254.1.1",
        "127.0.0.1",
        "127.0.1.5",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.10",
        "::1",
        "fc00::1",
        "fd00:1234::1",
        "::ffff:169.254.169.254",
        "::ffff:127.0.0.1",
    ):
        assert not proxy_mod.is_public_ip(ssrf_ip), f"Expected SSRF IP block for {ssrf_ip}"

    assert proxy_mod.is_public_ip("140.82.121.4")

    # Test literal IP SSRF and DNS rebinding through live proxy handler.
    async def _run_proxy_checks() -> None:
        upstream_srv = await asyncio.start_server(
            lambda r, w: _echo_handler(r, w),
            "127.0.0.1",
            0,
        )
        upstream_port = upstream_srv.sockets[0].getsockname()[1]

        proxy_srv = await asyncio.start_server(
            lambda r, w: proxy_mod.handle_client(r, w),
            "127.0.0.1",
            0,
        )
        proxy_port = proxy_srv.sockets[0].getsockname()[1]

        try:
            # 1. Blocked domain -> 403
            r1, w1 = await asyncio.open_connection("127.0.0.1", proxy_port)
            w1.write(b"CONNECT evil.example.com:443 HTTP/1.1\r\nHost: evil.example.com:443\r\n\r\n")
            await w1.drain()
            head1 = await r1.readuntil(b"\r\n\r\n")
            w1.close()
            assert b"403 Forbidden" in head1

            # 2. Metadata literal IP -> 403
            r2, w2 = await asyncio.open_connection("127.0.0.1", proxy_port)
            w2.write(b"CONNECT 169.254.169.254:80 HTTP/1.1\r\nHost: 169.254.169.254:80\r\n\r\n")
            await w2.drain()
            head2 = await r2.readuntil(b"\r\n\r\n")
            w2.close()
            assert b"403 Forbidden" in head2

            # 3. Allowlisted host DNS-rebound to 169.254.169.254 -> 403
            loop = asyncio.get_running_loop()

            async def fake_rebind_getaddrinfo(*_args: Any, **_kwargs: Any):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]

            with monkeypatch.context() as mc:
                mc.setattr(loop, "getaddrinfo", fake_rebind_getaddrinfo)
                r3, w3 = await asyncio.open_connection("127.0.0.1", proxy_port)
                w3.write(b"CONNECT github.com:443 HTTP/1.1\r\nHost: github.com:443\r\n\r\n")
                await w3.drain()
                head3 = await r3.readuntil(b"\r\n\r\n")
                w3.close()
                assert b"403 Forbidden" in head3

            # 4. Allowlisted host resolved to public IP -> connects cleanly (simulated upstream)
            orig_open_conn = asyncio.open_connection

            async def fake_public_getaddrinfo(*_args: Any, **_kwargs: Any):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("140.82.121.4", 443))]

            async def fake_open_conn(host: Any = None, port: Any = None, *args: Any, **kwargs: Any):
                if host == "140.82.121.4" and port == 443:
                    return await orig_open_conn("127.0.0.1", upstream_port, *args, **kwargs)
                return await orig_open_conn(host, port, *args, **kwargs)

            with monkeypatch.context() as mc:
                mc.setattr(loop, "getaddrinfo", fake_public_getaddrinfo)
                mc.setattr(proxy_mod.asyncio, "open_connection", fake_open_conn)
                r4, w4 = await orig_open_conn("127.0.0.1", proxy_port)
                w4.write(b"CONNECT github.com:443 HTTP/1.1\r\nHost: github.com:443\r\n\r\n")
                await w4.drain()
                head4 = await r4.readuntil(b"\r\n\r\n")
                assert b"200 Connection Established" in head4
                w4.write(b"ping")
                await w4.drain()
                echoed = await r4.readexactly(4)
                assert echoed == b"ping"
                w4.close()
        finally:
            proxy_srv.close()
            await proxy_srv.wait_closed()
            upstream_srv.close()
            await upstream_srv.wait_closed()

    async def _echo_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await reader.read(64)
            if data:
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()

    asyncio.run(_run_proxy_checks())


def test_internal_git_credentials_endpoint_lifecycle(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _, orchestrator, _, _ = isolated_app
    alice_tc = TestClient(app)
    alice_csrf = asyncio.run(
        _seed_user_and_login(
            app,
            alice_tc,
            user_id="usr_alice",
            github_id=1001,
            username="alice",
            email="alice@example.com",
            access_token="ghu_alice_token_111",
            refresh_token="ghr_alice_refresh_111",
        )
    )
    bob_tc = TestClient(app)
    asyncio.run(
        _seed_user_and_login(
            app,
            bob_tc,
            user_id="usr_bob",
            github_id=1002,
            username="bob",
            email="bob@example.com",
            access_token="ghu_bob_token_222",
        )
    )

    now = datetime.now(UTC)
    proj_id = "proj-git01"
    sess_id = "sess-git01"
    cid = "cid-alice-app-1"

    async def _seed_projects() -> None:
        async with app.state.db.session() as db_s:
            async with db_s.begin():
                db_s.add(
                    Project(
                        id=proj_id,
                        user_id="usr_alice",
                        name="Hello-World",
                        slug="hello-world-git01",
                        source_type="git",
                        repo_url="https://github.com/OctoCat/Hello-World.git",
                        default_branch="main",
                        workspace_volume_name=f"branchbox-ws-{proj_id}",
                        workspace_status="running",
                        active_session_id=sess_id,
                        last_active_at=now,
                        created_at=now,
                    )
                )
                db_s.add(
                    Project(
                        id="proj-bob01",
                        user_id="usr_bob",
                        name="PrivateApp",
                        slug="privateapp-bob01",
                        source_type="git",
                        repo_url="https://github.com/bob/PrivateApp",
                        default_branch="main",
                        workspace_volume_name="branchbox-ws-proj-bob01",
                        workspace_status="running",
                        active_session_id="sess-bob01",
                        last_active_at=now,
                        created_at=now,
                    )
                )

    asyncio.run(_seed_projects())

    tok = asyncio.run(
        app.state.cred_service.issue_container_token(
            project_id=proj_id,
            user_id="usr_alice",
            container_id=cid,
            session_id=sess_id,
            repo_url="https://github.com/OctoCat/Hello-World.git",
        )
    )
    assert tok and tok.startswith("bbwc_")

    internal_tc = TestClient(app)

    # 1. Valid request succeeds with Cache-Control: no-store
    ok_resp = internal_tc.post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {tok}"},
        json={"protocol": "https", "host": "github.com", "path": "octocat/hello-world.git"},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {"username": "x-access-token", "password": "ghu_alice_token_111"}
    assert "no-store" in ok_resp.headers.get("cache-control", "").lower()

    # 2. Invalid / missing tokens rejected cleanly
    assert internal_tc.post(
        "/internal/git-credentials",
        json={"protocol": "https", "host": "github.com", "path": "octocat/hello-world.git"},
    ).status_code == 401
    assert internal_tc.post(
        "/internal/git-credentials",
        headers={"Authorization": "Bearer wrong-token"},
        json={"protocol": "https", "host": "github.com", "path": "octocat/hello-world.git"},
    ).status_code == 401

    # 3. Non-github host, non-https protocol, empty/mismatched repo path rejected
    assert internal_tc.post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {tok}"},
        json={"protocol": "http", "host": "github.com", "path": "octocat/hello-world.git"},
    ).status_code == 403
    assert internal_tc.post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {tok}"},
        json={"protocol": "https", "host": "evil.example.com", "path": "octocat/hello-world.git"},
    ).status_code == 403
    assert internal_tc.post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {tok}"},
        json={"protocol": "https", "host": "github.com", "path": "bob/PrivateApp.git"},
    ).status_code == 403
    assert internal_tc.post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {tok}"},
        json={"protocol": "https", "host": "github.com", "path": ""},
    ).status_code == 403

    # 4. Proxy forwarding headers rejected (blocks accidental external Traefik exposure)
    assert internal_tc.post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {tok}", "X-Forwarded-For": "203.0.113.5"},
        json={"protocol": "https", "host": "github.com", "path": "octocat/hello-world.git"},
    ).status_code == 403

    # Direct unit verification of internal peer CIDR enforcement
    fake_pub_req = type("Req", (), {"headers": {}, "client": type("C", (), {"host": "8.8.8.8"})()})()
    with pytest.raises(HTTPException) as peer_exc:
        _require_internal_peer(fake_pub_req)
    assert peer_exc.value.status_code == 403
    fake_priv_req = type("Req", (), {"headers": {}, "client": type("C", (), {"host": "172.22.0.9"})()})()
    _require_internal_peer(fake_priv_req)

    # 5. Token auto-refreshes expired ghu_ token seamlessly via rotating refresh token
    async def _expire_alice_token() -> None:
        async with app.state.db.session() as db_s:
            async with db_s.begin():
                row = await db_s.get(OAuthToken, ("usr_alice", "github"))
                assert row is not None
                row.expires_at = datetime.now(UTC) - timedelta(minutes=10)

    asyncio.run(_expire_alice_token())

    class _MockRefreshClient:
        async def __aenter__(self) -> _MockRefreshClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, _url: str, **_kwargs: Any) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "access_token": "ghu_refreshed_alice_999",
                    "refresh_token": "ghr_rotated_alice_999",
                    "expires_in": 28800,
                    "refresh_token_expires_in": 15897600,
                },
            )

    monkeypatch.setattr(app.state.github_auth.settings, "github_client_id", "gh_test_client_id")
    monkeypatch.setattr(app.state.github_auth.settings, "github_client_secret", "gh_test_client_secret")
    monkeypatch.setattr(app.state.github_auth, "_http_client_factory", lambda: _MockRefreshClient())
    refreshed_resp = internal_tc.post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {tok}"},
        json={"protocol": "https", "host": "github.com", "path": "octocat/hello-world.git"},
    )
    assert refreshed_resp.status_code == 200
    assert refreshed_resp.json()["password"] == "ghu_refreshed_alice_999"

    # 6. Putting project to sleep / suspending session immediately revokes WORKSPACE_CRED_TOKEN
    monkeypatch.setattr(orchestrator, "suspend_persistent_session", lambda _sid, **_kw: asyncio.sleep(0))
    sleep_resp = alice_tc.post(
        f"/api/projects/{proj_id}/sleep",
        headers={"X-CSRF-Token": alice_csrf, "Origin": "http://localhost:3002"},
    )
    assert sleep_resp.status_code == 200
    revoked_resp = internal_tc.post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {tok}"},
        json={"protocol": "https", "host": "github.com", "path": "octocat/hello-world.git"},
    )
    assert revoked_resp.status_code == 401


def test_git_credential_branchbox_helper_script(tmp_path: Path) -> None:
    helper_src = REPO_ROOT / "apps" / "orchestrator" / "app" / "templates" / "git-credential-branchbox"
    infra_src = REPO_ROOT / "infra" / "templates" / "git-credential-branchbox"
    assert helper_src.read_text(encoding="utf-8") == infra_src.read_text(encoding="utf-8")

    received: list[tuple[str | None, dict[str, Any]]] = []

    class _CredHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length).decode("utf-8")
            received.append((self.headers.get("Authorization"), json.loads(body)))
            payload = json.dumps({"username": "x-access-token", "password": "ghu_helper_live_token"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = HTTPServer(("127.0.0.1", 0), _CredHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        iso_home = tmp_path / "home"
        iso_home.mkdir()
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(iso_home),
            # Intentionally point HTTP_PROXY/HTTPS_PROXY at a dead port to prove ProxyHandler({}) bypasses them.
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
            "BRANCHBOX_CREDENTIAL_URL": f"http://127.0.0.1:{port}/internal/git-credentials",
            "WORKSPACE_CRED_TOKEN": "bbwc_helper_tok_123",
        }
        proc = subprocess.run(
            [str(helper_src), "get"],
            input="protocol=https\nhost=github.com\npath=octocat/Hello-World.git\n\n",
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "username=x-access-token\n" in proc.stdout
        assert "password=ghu_helper_live_token\n" in proc.stdout
        assert len(received) == 1
        assert received[0][0] == "Bearer bbwc_helper_tok_123"
        assert received[0][1]["path"] == "octocat/Hello-World.git"

        # Non-github host is ignored locally without contacting orchestrator
        other = subprocess.run(
            [str(helper_src), "get"],
            input="protocol=https\nhost=evil.example.com\npath=foo/bar\n\n",
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
            check=False,
        )
        assert other.returncode == 0
        assert other.stdout == ""
        assert len(received) == 1

        # store/erase are strict no-ops writing nothing to disk
        for op in ("store", "erase"):
            noop = subprocess.run(
                [str(helper_src), op],
                input="protocol=https\nhost=github.com\nusername=x\npassword=secret\n\n",
                text=True,
                capture_output=True,
                env=env,
                timeout=10,
                check=False,
            )
            assert noop.returncode == 0
        assert list(iso_home.iterdir()) == []
    finally:
        server.shutdown()
        server.server_close()


def test_persistent_git_container_config_build_preservation_and_status(
    isolated_app: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, orchestrator, _, _ = isolated_app
    tc = TestClient(app)
    csrf = asyncio.run(
        _seed_user_and_login(
            app,
            tc,
            user_id="usr_alice",
            github_id=7001,
            username="alice-octo",
            email="alice-private@gmail.com",
            display_name="Alice Octocat",
            access_token="ghu_super_secret_do_not_expose",
        )
    )
    bob_tc = TestClient(app)
    asyncio.run(
        _seed_user_and_login(
            app,
            bob_tc,
            user_id="usr_bob",
            github_id=7002,
            username="bob",
            email="bob@example.com",
        )
    )

    now = datetime.now(UTC)
    proj_id = "proj-ws01"
    upload_proj_id = "proj-up01"
    sess_id = "sess-ws01"

    async def _seed() -> None:
        async with app.state.db.session() as db_s:
            async with db_s.begin():
                db_s.add(
                    Project(
                        id=proj_id,
                        user_id="usr_alice",
                        name="Demo Repo",
                        slug="demo-repo-ws01",
                        source_type="git",
                        repo_url="https://github.com/octocat/Hello-World.git",
                        default_branch="main",
                        workspace_volume_name=f"branchbox-ws-{proj_id}",
                        workspace_status="running",
                        active_session_id=sess_id,
                        last_active_at=now,
                        created_at=now,
                    )
                )
                db_s.add(
                    Project(
                        id=upload_proj_id,
                        user_id="usr_alice",
                        name="Local Folder",
                        slug="local-folder-up01",
                        source_type="upload",
                        repo_url="upload://local/local-folder",
                        default_branch="local",
                        workspace_volume_name=f"branchbox-ws-{upload_proj_id}",
                        workspace_status="running",
                        active_session_id="sess-up01",
                        last_active_at=now,
                        created_at=now,
                    )
                )

    asyncio.run(_seed())

    # 1. Reserved secrets block tampering with credential helper or egress proxy vars
    bad_secret_resp = tc.put(
        f"/api/projects/{proj_id}/secrets",
        headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"},
        json={"secrets": {"WORKSPACE_CRED_TOKEN": "forged"}},
    )
    assert bad_secret_resp.status_code == 422
    bad_proxy_resp = tc.put(
        f"/api/projects/{proj_id}/secrets",
        headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"},
        json={"secrets": {"HTTP_PROXY": "http://attacker:3128"}},
    )
    assert bad_proxy_resp.status_code == 422

    # 2. Persistent container creation keeps app on isolated net only, routes proxy & creds via tap sidecar IP,
    #    and never exposes static GitHub PAT
    created_containers: dict[str, Any] = {}
    connected_nets: list[tuple[str, str]] = []
    exec_outputs: dict[str, tuple[int, bytes]] = {}

    class _FakeContainer:
        def __init__(self, cid: str, kwargs: dict[str, Any]) -> None:
            self.id = cid
            self.name = kwargs["name"]
            self.kwargs = kwargs
            self.started = False
            self.removed = False
            self.status = "created"
            self.attrs: dict[str, Any] = {"NetworkSettings": {"Networks": {}}}
            init_net = str(kwargs.get("network") or "").strip()
            if init_net:
                self._assign_ip(init_net)

        def _assign_ip(self, net_name: str, ip: str | None = None) -> None:
            nets = self.attrs["NetworkSettings"]["Networks"]
            if ip:
                assigned = ip
            elif net_name.startswith("branchbox-iso-"):
                assigned = "172.29.0.3" if "-tap-" in self.name else "172.29.0.2"
            elif net_name == "branchbox-ws-egress":
                assigned = "172.26.0.10"
            else:
                assigned = "172.23.0.10"
            nets[net_name] = {"IPAddress": assigned}

        def reload(self) -> None:
            return None

        def start(self) -> None:
            self.started = True
            self.status = "running"

        def remove(self, force: bool = False) -> None:
            del force
            self.removed = True
            created_containers.pop(self.name, None)
            created_containers.pop(self.id, None)

        def exec_run(self, cmd: list[str], **_kwargs: Any) -> Any:
            key = " ".join(cmd)
            code, out = exec_outputs.get(key, (0, b"## main...origin/main\n"))
            return type("ExecRes", (), {"exit_code": code, "output": out})()

    class _FakeNetwork:
        def __init__(
            self,
            name: str,
            *,
            subnet: str = "",
            containers: dict[str, dict[str, str]] | None = None,
        ) -> None:
            self.name = name
            ipam_cfg = [{"Subnet": subnet}] if subnet else []
            self.attrs: dict[str, Any] = {
                "IPAM": {"Config": ipam_cfg},
                "Containers": dict(containers or {}),
            }

        def connect(self, container: _FakeContainer) -> None:
            connected_nets.append((self.name, container.name))
            container._assign_ip(self.name)
            ip = container.attrs["NetworkSettings"]["Networks"][self.name]["IPAddress"]
            self.attrs["Containers"][container.id] = {
                "Name": container.name,
                "IPv4Address": f"{ip}/16",
            }

        def disconnect(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def reload(self) -> None:
            return None

        def remove(self) -> None:
            return None

    class _MockDocker:
        def __init__(self) -> None:
            self._nets = {
                "branchbox-tap-edge": _FakeNetwork("branchbox-tap-edge", subnet="172.23.0.0/16"),
                "branchbox-ws-egress": _FakeNetwork(
                    "branchbox-ws-egress",
                    subnet="172.26.0.0/16",
                    containers={
                        "orch-1": {"Name": "branchbox-orchestrator", "IPv4Address": "172.26.0.2/16"},
                        "egress-1": {"Name": "branchbox-workspace-egress-proxy", "IPv4Address": "172.26.0.4/16"},
                    },
                ),
            }
            self.images = app.state.docker.images
            self.volumes = app.state.docker.volumes
            self.images.add(test_settings.tap_image)
            self._ctr_seq = 0
            self.containers = self
            self.networks = self
            self.api = self

        def info(self) -> dict[str, Any]:
            return {"Runtimes": {"runc": {}}}

        def get(self, ref: str) -> Any:
            if ref in self._nets:
                return self._nets[ref]
            if ref in created_containers:
                return created_containers[ref]
            raise NotFound(ref)

        def list(self, **_kwargs: Any) -> list[Any]:
            return []

        def create(self, *args: Any, **kwargs: Any) -> Any:
            # Distinguishes containers.create (image=...) vs networks.create(name, driver=...)
            if "image" in kwargs:
                self._ctr_seq += 1
                cid = f"fake-cid-{self._ctr_seq}"
                c = _FakeContainer(cid, kwargs)
                created_containers[c.name] = c
                created_containers[cid] = c
                return c
            net_name = str(args[0])
            net = _FakeNetwork(net_name, subnet="172.29.0.0/16")
            self._nets[net_name] = net
            return net

        def create_endpoint_config(self, **kwargs: Any) -> dict[str, Any]:
            return dict(kwargs)

    mock_docker = _MockDocker()
    mgr = SandboxManager(
        settings=test_settings,
        docker_client=mock_docker,
        cred_service=app.state.cred_service,
    )
    app_stack = DetectedStack(
        mode="standard",
        languages=["Node.js"],
        use_workspace_copy=True,
        services=[ServiceSpec(name="web", cmd="npm start", port=3000, is_primary_web=True)],
    )

    cid, net_name, tap_cid, _pmap, posture = asyncio.run(
        mgr.start_branch_container(
            session_id=sess_id,
            instance_id=f"{sess_id}-0",
            owner="octocat",
            repo="Hello-World",
            branch_name="main",
            branch_slug="main-demo",
            stack=app_stack,
            secondary_urls={},
            public_env={},
            persistent_project_id=proj_id,
            workspace_volume_name=f"branchbox-ws-{proj_id}",
            workspace_owner_id="usr_alice",
            source_type="git",
            repo_url="https://github.com/octocat/Hello-World.git",
        )
    )
    app_ctr = created_containers[cid]
    tap_ctr = created_containers[tap_cid]
    assert app_ctr.started is True
    assert tap_ctr.started is True
    assert app_ctr.kwargs["read_only"] is True
    assert app_ctr.kwargs["cap_drop"] == ["ALL"]
    assert app_ctr.kwargs["volumes"] == {f"branchbox-ws-{proj_id}": {"bind": "/workspace", "mode": "rw"}}
    assert posture.read_only_rootfs is True
    # App stays strictly isolated on branchbox-iso-*; tap sidecar bridges branchbox-ws-egress
    assert ("branchbox-ws-egress", app_ctr.name) not in connected_nets
    assert ("branchbox-ws-egress", tap_ctr.name) in connected_nets

    env = app_ctr.kwargs["environment"]
    assert env["HTTP_PROXY"] == "http://172.29.0.3:8888"
    assert env["HTTPS_PROXY"] == "http://172.29.0.3:8888"
    assert env["BRANCHBOX_CREDENTIAL_URL"] == "http://172.29.0.3:8889/internal/git-credentials"
    assert env["GIT_CONFIG_GLOBAL"] == "/tmp/bb-gitconfig"
    assert env["BRANCHBOX_GIT_USER_NAME"] == "Alice Octocat"
    assert env["BRANCHBOX_GIT_USER_EMAIL"] == "7001+alice-octo@users.noreply.github.com"
    assert env["WORKSPACE_CRED_TOKEN"].startswith("bbwc_")

    tap_env = tap_ctr.kwargs["environment"]
    assert tap_env["TAP_EGRESS_LISTEN_PORT"] == "8888"
    assert tap_env["WORKSPACE_EGRESS_UPSTREAM"] == test_settings.workspace_egress_proxy_url
    assert tap_env["WORKSPACE_EGRESS_FALLBACK_HOST"] == "172.26.0.4"
    assert tap_env["TAP_CRED_LISTEN_PORT"] == "8889"
    assert tap_env["WORKSPACE_CRED_UPSTREAM"] == test_settings.workspace_cred_url
    assert tap_env["WORKSPACE_CRED_FALLBACK_URL"] == "http://172.26.0.2:8000/internal/git-credentials"
    assert tap_env["TAP_ISO_CIDR"] == "172.29.0.0/16"

    # No static GitHub access or refresh token leaks anywhere in container env
    env_dump = json.dumps(env)
    assert "ghu_super_secret" not in env_dump

    # Terminal PTY env also exports GIT_CONFIG_GLOBAL
    pty_cmd, pty_env, pty_wd = mgr.build_terminal_exec_config(persistent_workspace=True)
    assert pty_wd == "/workspace"
    assert pty_env["GIT_CONFIG_GLOBAL"] == "/tmp/bb-gitconfig"
    assert 'GIT_CONFIG_GLOBAL="/tmp/bb-gitconfig"' in " ".join(pty_cmd)

    # Issued container token works immediately against /internal/git-credentials
    check_cred = TestClient(app).post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {env['WORKSPACE_CRED_TOKEN']}"},
        json={"protocol": "https", "host": "github.com", "path": "octocat/Hello-World.git"},
    )
    assert check_cred.status_code == 200
    assert check_cred.json()["password"] == "ghu_super_secret_do_not_expose"

    # Stopping / removing container immediately revokes WORKSPACE_CRED_TOKEN
    assert asyncio.run(mgr.remove_container_if_exists(cid)) is True
    after_rm = TestClient(app).post(
        "/internal/git-credentials",
        headers={"Authorization": f"Bearer {env['WORKSPACE_CRED_TOKEN']}"},
        json={"protocol": "https", "host": "github.com", "path": "octocat/Hello-World.git"},
    )
    assert after_rm.status_code == 401

    # 3. GET /api/projects/{id}/git-status parses git porcelain status and enforces ownership/type
    fake_sess = SandboxSession(
        session_id=sess_id,
        owner_id="usr_alice",
        source_type="git",
        persistent_project_id=proj_id,
        workspace_volume_name=f"branchbox-ws-{proj_id}",
        repo_url="https://github.com/octocat/Hello-World.git",
        owner="octocat",
        repo_name="Hello-World",
        base_branch="main",
        preview_url="http://demo.localtest.me",
        instances=[
            BranchInstance(
                instance_id=f"{sess_id}-0",
                branch_name="main",
                branch_slug="main-demo",
                status="running",
                container_id="live-git-cid",
                network_name=net_name,
                preview_url="http://demo.localtest.me",
            )
        ],
        status="running",
        created_at=now.isoformat(),
        expires_at=now.isoformat(),
        updated_at=now.isoformat(),
    )
    asyncio.run(orchestrator._save_session(fake_sess))
    live_ctr = _FakeContainer("live-git-cid", {"name": "branchbox-live-git"})
    created_containers["live-git-cid"] = live_ctr
    exec_outputs["git -C /workspace status --porcelain=v1 -b"] = (
        0,
        b"## feat/ws...origin/feat/ws [ahead 2, behind 1]\nM  staged.py\n M dirty.py\n?? new.txt\n",
    )
    monkeypatch.setattr(app.state, "sandbox_manager", mgr)
    app.state.project_service.sandbox_manager = mgr

    status_resp = tc.get(f"/api/projects/{proj_id}/git-status")
    assert status_resp.status_code == 200
    assert status_resp.json() == {
        "project_id": proj_id,
        "branch": "feat/ws",
        "upstream": "origin/feat/ws",
        "ahead": 2,
        "behind": 1,
        "dirty": True,
        "modified_count": 1,
        "untracked_count": 1,
        "staged_count": 1,
        "clean": False,
    }
    assert tc.get(f"/api/projects/{upload_proj_id}/git-status").status_code == 400
    assert bob_tc.get(f"/api/projects/{proj_id}/git-status").status_code == 403

    # 4. Rendered entrypoint configures /tmp/bb-gitconfig + core.excludesFile, hides BranchBox scaffolding,
    #    never drops synthetic .dockerignore into /workspace, and scrubs .git/config cleanly
    if shutil.which("git"):
        ws_root = tmp_path / "ws-sim"
        app_dir = ws_root / "app"
        app_dir.mkdir(parents=True)
        repo_dir = ws_root / "workspace"
        repo_dir.mkdir(parents=True)
        sim_tmp = ws_root / "tmp"
        sim_tmp.mkdir(parents=True)

        (app_dir / "main.py").write_text("print('ok')\n", encoding="utf-8")
        (app_dir / ".branchbox").mkdir(parents=True)
        (app_dir / ".branchbox" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        _ensure_fast_dockerignore(app_dir, exclude_vcs=False)

        subprocess.run(["git", "-C", str(app_dir), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(app_dir), "config", "user.name", "Test"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(app_dir), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(app_dir), "remote", "add", "origin", "git@github.com:octocat/Hello-World.git"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(app_dir), "config", "http.extraheader", "AUTHORIZATION: basic dG9rZW4="],
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "-C", str(app_dir), "add", "main.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(app_dir), "commit", "-m", "init"], check=True, capture_output=True)

        jinja_env = Environment(
            loader=FileSystemLoader(str(REPO_ROOT / "apps" / "orchestrator" / "app" / "templates")),
            autoescape=select_autoescape(enabled_extensions=()),
        )
        rendered = jinja_env.get_template("branchbox-entry.sh.j2").render()
        test_entry = tmp_path / "entry-test.sh"
        sim_script = (
            rendered.replace("/tmp/", f"{sim_tmp}/")
            .replace("/workspace", str(repo_dir))
            .replace("/app", str(app_dir))
        )
        test_entry.write_text(sim_script, encoding="utf-8")
        test_entry.chmod(0o755)
        bb_gitconfig = sim_tmp / "bb-gitconfig"
        bb_gitignore = sim_tmp / "bb-gitignore"
        entry_proc = subprocess.run(
            [str(test_entry), "true"],
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "BRANCHBOX_WORKSPACE_COPY": "1",
                "BRANCHBOX_PERSISTENT_WORKSPACE": "1",
                "GIT_CONFIG_GLOBAL": str(bb_gitconfig),
                "BRANCHBOX_GIT_EXCLUDES_FILE": str(bb_gitignore),
                "BRANCHBOX_GIT_USER_NAME": "Alice Octocat",
                "BRANCHBOX_GIT_USER_EMAIL": "alice@example.com",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert entry_proc.returncode == 0, entry_proc.stderr
        cfg_txt = bb_gitconfig.read_text(encoding="utf-8")
        assert f"excludesFile = {bb_gitignore}" in cfg_txt
        assert "helper = /usr/local/bin/git-credential-branchbox" in cfg_txt
        assert "useHttpPath = true" in cfg_txt
        assert "insteadOf = git@github.com:" in cfg_txt
        assert "name = Alice Octocat" in cfg_txt
        assert "email = alice@example.com" in cfg_txt

        ignore_lines = bb_gitignore.read_text(encoding="utf-8").splitlines()
        assert ignore_lines == [".bb-meta/", ".branchbox/", ".branchbox_ready"]

        # Create bash_history & stray .branchbox inside workspace to confirm global excludes hide them all
        (repo_dir / ".bb-meta").mkdir(parents=True, exist_ok=True)
        (repo_dir / ".bb-meta" / "bash_history").write_text("git status\n", encoding="utf-8")
        assert (repo_dir / ".branchbox_ready").is_file()
        assert not (repo_dir / ".branchbox").exists()
        assert not (repo_dir / ".dockerignore").exists()

        git_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_GLOBAL": str(bb_gitconfig)}
        st_proc = subprocess.run(
            ["git", "-C", str(repo_dir), "status", "--porcelain=v1"],
            env=git_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert st_proc.stdout.strip() == "", f"Expected clean git status, got: {st_proc.stdout!r}"
        subprocess.run(["git", "-C", str(repo_dir), "add", "."], env=git_env, check=True)
        staged_proc = subprocess.run(
            ["git", "-C", str(repo_dir), "diff", "--cached", "--name-only"],
            env=git_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert staged_proc.stdout.strip() == ""

        ws_git_cfg = (repo_dir / ".git" / "config").read_text(encoding="utf-8")
        assert "https://github.com/octocat/Hello-World.git" in ws_git_cfg
        assert "dG9rZW4=" not in ws_git_cfg
        assert "bbwc_" not in ws_git_cfg
        assert "ghu_" not in ws_git_cfg

        # User-authored .dockerignore is preserved cleanly without synthetic/augmented additions in /workspace
        aug_app = tmp_path / "aug-app"
        aug_app.mkdir()
        (aug_app / ".dockerignore").write_text("dist/\n", encoding="utf-8")
        _ensure_fast_dockerignore(aug_app, exclude_vcs=False)
        aug_ws = tmp_path / "aug-ws"
        aug_ws.mkdir()
        aug_tmp = tmp_path / "aug-tmp"
        aug_tmp.mkdir()
        aug_entry = tmp_path / "entry-aug.sh"
        aug_entry.write_text(
            rendered.replace("/tmp/", f"{aug_tmp}/").replace("/workspace", str(aug_ws)).replace("/app", str(aug_app)),
            encoding="utf-8",
        )
        aug_entry.chmod(0o755)
        aug_res = subprocess.run(
            [str(aug_entry), "true"],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "BRANCHBOX_WORKSPACE_COPY": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert aug_res.returncode == 0, aug_res.stderr
        assert (aug_ws / ".dockerignore").read_text(encoding="utf-8") == "dist/\n"

    # 5. Build context and .dockerignore preserve .git when include_vcs=True / exclude_vcs=False
    ctx_dir = tmp_path / "build-ctx"
    (ctx_dir / ".git").mkdir(parents=True)
    (ctx_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (ctx_dir / ".git" / "config").write_text(
        '[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n'
        '\turl = https://x-access-token:ghp_secret999@github.com/octocat/Hello-World.git\n'
        '\textraheader = AUTHORIZATION: basic c2VjcmV0\n',
        encoding="utf-8",
    )
    (ctx_dir / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (ctx_dir / "app.py").write_text("print('ok')\n", encoding="utf-8")

    scrub_git_config_credentials(ctx_dir)
    scrubbed_cfg = (ctx_dir / ".git" / "config").read_text(encoding="utf-8")
    assert "ghp_secret999" not in scrubbed_cfg
    assert "c2VjcmV0" not in scrubbed_cfg
    assert "https://github.com/octocat/Hello-World.git" in scrubbed_cfg

    _ensure_fast_dockerignore(ctx_dir, exclude_vcs=False)
    di_text = (ctx_dir / ".dockerignore").read_text(encoding="utf-8")
    assert ".env" in di_text
    assert ".git\n" not in di_text

    tar_with_git = tmp_path / "with-git.tar.gz"
    _create_sanitized_context_tar(ctx_dir, tar_with_git, exclude_vcs=False)
    with tarfile.open(tar_with_git, "r:gz") as tf:
        names = set(tf.getnames())
    assert ".git/HEAD" in names
    assert ".git/config" in names
    assert ".env" not in names

    tar_without_git = tmp_path / "without-git.tar.gz"
    _create_sanitized_context_tar(ctx_dir, tar_without_git, exclude_vcs=True)
    with tarfile.open(tar_without_git, "r:gz") as tf:
        no_git_names = set(tf.getnames())
    assert ".git/HEAD" not in no_git_names

    worker_mod = _load_module(
        "branchbox_build_worker_phase3_test",
        REPO_ROOT / "apps" / "build-worker" / "worker.py",
    )
    di_worker_dir = tmp_path / "worker-ctx"
    di_worker_dir.mkdir()
    worker_mod.enforce_context_dockerignore(di_worker_dir, include_vcs=True)
    w_di = (di_worker_dir / ".dockerignore").read_text(encoding="utf-8")
    assert ".env" in w_di
    assert ".git" not in w_di


def test_github_noreply_email_and_idempotent_workspace_git_excludes(
    isolated_app: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _, _, _, _ = isolated_app
    tc = TestClient(app)
    asyncio.run(
        _seed_user_and_login(
            app,
            tc,
            user_id="usr_priv",
            github_id=88001,
            username="priv-dev",
            email="priv-personal@gmail.com",
            display_name="Private Dev",
        )
    )

    assert format_github_noreply_email(88001, "priv-dev") == "88001+priv-dev@users.noreply.github.com"

    # 1. Private primary email in users.email must NOT be exposed as Git commit author (prevents GH007)
    name, email = asyncio.run(app.state.cred_service.resolve_git_author("usr_priv"))
    assert name == "Private Dev"
    assert email == "88001+priv-dev@users.noreply.github.com"

    # Public email on user profile still defaults to noreply unless explicit preference is enabled
    async def _set_email_pref(*, public_email: str | None, prefer_public: bool) -> None:
        from sqlalchemy import select

        async with app.state.db.session() as db_s:
            async with db_s.begin():
                usr = (await db_s.execute(select(User).where(User.id == "usr_priv"))).scalar_one()
                usr.public_email = public_email
                usr.prefer_public_git_email = prefer_public

    asyncio.run(_set_email_pref(public_email="public-verified@example.org", prefer_public=False))
    _, email_default_safe = asyncio.run(app.state.cred_service.resolve_git_author("usr_priv"))
    assert email_default_safe == "88001+priv-dev@users.noreply.github.com"

    asyncio.run(_set_email_pref(public_email="public-verified@example.org", prefer_public=True))
    _, email_opted_in = asyncio.run(app.state.cred_service.resolve_git_author("usr_priv"))
    assert email_opted_in == "public-verified@example.org"

    # GitHub OAuth profile fetch treats /user/emails private entries as non-public while keeping noreply default
    def _gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/user"):
            return httpx.Response(
                200,
                json={"id": 99002, "login": "octo-priv", "name": None, "email": None},
            )
        if request.url.path.endswith("/user/emails"):
            return httpx.Response(
                200,
                json=[
                    {
                        "email": "private-real@gmail.com",
                        "primary": True,
                        "verified": True,
                        "visibility": "private",
                    }
                ],
            )
        return httpx.Response(404)

    app.state.github_auth._http_client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(_gh_handler)
    )

    async def _fetch_prof() -> dict[str, Any]:
        async with app.state.github_auth._http_client_factory() as cli:
            return await app.state.github_auth._fetch_github_profile(client=cli, access_token="ghu_test")

    fetched = asyncio.run(_fetch_prof())
    assert fetched["email"] == "private-real@gmail.com"
    assert fetched["public_email"] is None

    # Even if /user reports an email, /user/emails visibility=private clears public_email
    def _gh_private_profile_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/user"):
            return httpx.Response(
                200,
                json={"id": 99002, "login": "octo-priv", "email": "private-real@gmail.com"},
            )
        if request.url.path.endswith("/user/emails"):
            return httpx.Response(
                200,
                json=[
                    {
                        "email": "private-real@gmail.com",
                        "primary": True,
                        "verified": True,
                        "visibility": "private",
                    }
                ],
            )
        return httpx.Response(404)

    app.state.github_auth._http_client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(_gh_private_profile_handler)
    )
    fetched_priv_override = asyncio.run(_fetch_prof())
    assert fetched_priv_override["public_email"] is None

    # 2. Booting workspace populates /workspace/.git/info/exclude idempotently + /tmp/bb-gitignore,
    #    removes synthetic /workspace/.dockerignore even on existing volumes, and blocks git add .
    if shutil.which("git"):
        ws_dir = tmp_path / "persisted-ws"
        ws_dir.mkdir(parents=True)
        sim_tmp = tmp_path / "sim-tmp"
        sim_tmp.mkdir(parents=True)
        empty_app = tmp_path / "empty-app"
        empty_app.mkdir(parents=True)

        subprocess.run(["git", "-C", str(ws_dir), "init"], check=True, capture_output=True)
        (ws_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ws_dir), "config", "user.name", "Init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws_dir), "config", "user.email", "init@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws_dir), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws_dir), "commit", "-m", "initial"], check=True, capture_output=True)

        # Simulate pre-existing /workspace volume artifacts + synthetic .dockerignore before restart
        (ws_dir / ".branchbox_ready").write_text("", encoding="utf-8")
        (ws_dir / ".bb-meta").mkdir(parents=True, exist_ok=True)
        (ws_dir / ".bb-meta" / "bash_history").write_text("git push\n", encoding="utf-8")
        (ws_dir / ".branchbox").mkdir(parents=True, exist_ok=True)
        (ws_dir / ".branchbox" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        (ws_dir / ".dockerignore").write_text("# branchbox-synthetic-dockerignore\n.env\n", encoding="utf-8")
        exclude_file = ws_dir / ".git" / "info" / "exclude"
        exclude_file.write_text("# user rule without trailing newline\n*.log", encoding="utf-8")

        jinja_env = Environment(
            loader=FileSystemLoader(str(REPO_ROOT / "apps" / "orchestrator" / "app" / "templates")),
            autoescape=select_autoescape(enabled_extensions=()),
        )
        rendered = jinja_env.get_template("branchbox-entry.sh.j2").render()
        test_entry = tmp_path / "entry-idempotent.sh"
        test_entry.write_text(
            rendered.replace("/tmp/", f"{sim_tmp}/")
            .replace("/workspace", str(ws_dir))
            .replace("/app", str(empty_app)),
            encoding="utf-8",
        )
        test_entry.chmod(0o755)

        bb_gitconfig = sim_tmp / "bb-gitconfig"
        bb_gitignore = sim_tmp / "bb-gitignore"
        entry_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "BRANCHBOX_WORKSPACE_COPY": "0",
            "BRANCHBOX_PERSISTENT_WORKSPACE": "1",
            "GIT_CONFIG_GLOBAL": str(bb_gitconfig),
            "BRANCHBOX_GIT_EXCLUDES_FILE": str(bb_gitignore),
            "BRANCHBOX_GIT_USER_NAME": "Private Dev",
            "BRANCHBOX_GIT_USER_EMAIL": "88001+priv-dev@users.noreply.github.com",
        }
        # Also verify legacy pre-marker BranchBox .dockerignore is removed on boot without touching user .dockerignore
        (ws_dir / ".dockerignore").write_text("**/__pycache__\n*.pyc\n!.branchbox\n!.branchbox/**\n", encoding="utf-8")
        proc_legacy = subprocess.run([str(test_entry), "true"], env=entry_env, capture_output=True, text=True, check=False)
        assert proc_legacy.returncode == 0, proc_legacy.stderr
        assert not (ws_dir / ".dockerignore").exists()

        # Boot twice to verify /workspace/.git/info/exclude idempotency on restart
        for _ in range(2):
            proc = subprocess.run([str(test_entry), "true"], env=entry_env, capture_output=True, text=True, check=False)
            assert proc.returncode == 0, proc.stderr

        # A persisted repository's local identity takes precedence over the global
        # config. New commits must use the account preference even after a restart.
        def commit_identity(env: dict[str, str]) -> list[str]:
            subprocess.run(
                ["git", "-C", str(ws_dir), "commit", "--allow-empty", "-m", "workspace commit"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            return subprocess.run(
                ["git", "-C", str(ws_dir), "log", "-1", "--format=%an%n%ae%n%cn%n%ce"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()

        assert commit_identity(entry_env) == [name, email, name, email]
        # Applying the preference must not rewrite existing commits.
        original_email = subprocess.run(
            ["git", "-C", str(ws_dir), "log", "-1", "--format=%ae", "HEAD~1"],
            env=entry_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert original_email == "init@example.com"

        public_env = {**entry_env, "BRANCHBOX_GIT_USER_EMAIL": email_opted_in}
        subprocess.run([str(test_entry), "true"], env=public_env, capture_output=True, check=True)
        assert commit_identity(public_env) == [name, email_opted_in, name, email_opted_in]
        subprocess.run([str(test_entry), "true"], env=entry_env, capture_output=True, check=True)
        assert commit_identity(entry_env) == [name, email, name, email]

        assert not (ws_dir / ".dockerignore").exists()
        assert bb_gitignore.read_text(encoding="utf-8").splitlines() == [
            ".bb-meta/",
            ".branchbox/",
            ".branchbox_ready",
        ]
        excl_text = exclude_file.read_text(encoding="utf-8")
        assert excl_text.count("# branchbox-managed-ignores") == 1
        assert (
            "# user rule without trailing newline\n"
            "*.log\n"
            "# branchbox-managed-ignores\n"
            ".bb-meta/\n"
            ".branchbox/\n"
            ".branchbox_ready\n"
        ) == excl_text

        # Even if GIT_CONFIG_GLOBAL is unset/overridden, git status and git add . never see internal files
        no_global_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path / "empty-home")}
        Path(no_global_env["HOME"]).mkdir(exist_ok=True)
        st = subprocess.run(
            ["git", "-C", str(ws_dir), "status", "--porcelain=v1"],
            env=no_global_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert st.stdout.strip() == "", f"Unexpected untracked files without GIT_CONFIG_GLOBAL: {st.stdout!r}"
        subprocess.run(["git", "-C", str(ws_dir), "add", "."], env=no_global_env, check=True)
        staged = subprocess.run(
            ["git", "-C", str(ws_dir), "diff", "--cached", "--name-only"],
            env=no_global_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert staged.stdout.strip() == ""

    # 3. Synthetic .dockerignore self-excludes .dockerignore and _build_with_buildx restores clone_dir
    clean_clone = tmp_path / "clean-clone"
    clean_clone.mkdir()
    (clean_clone / "Dockerfile").write_text("FROM alpine:3.20\n", encoding="utf-8")
    _ensure_fast_dockerignore(clean_clone, exclude_vcs=False)
    assert ".dockerignore" in (clean_clone / ".dockerignore").read_text(encoding="utf-8").splitlines()
    (clean_clone / ".dockerignore").unlink()

    async def _noop_log(_line: str) -> None:
        return None

    async def _fake_run_cmd(*_args: Any, **_kwargs: Any) -> int:
        return 0

    monkeypatch.setattr("app.services.builder._run_streaming_command", _fake_run_cmd)
    asyncio.run(
        _build_with_buildx(
            clone_dir=clean_clone,
            dockerfile_path=clean_clone / "Dockerfile",
            image_name="bb-test:latest",
            docker_buildkit=True,
            log_cb=_noop_log,
            timeout_seconds=30,
            step_label="test",
            exclude_vcs_context=False,
        )
    )
    assert not (clean_clone / ".dockerignore").exists()
