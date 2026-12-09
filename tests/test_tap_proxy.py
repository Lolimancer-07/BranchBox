from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

from aiohttp import ClientSession, web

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


def test_tap_proxy_workspace_egress_and_git_cred_bridges(monkeypatch) -> None:
    monkeypatch.setenv("BRANCHBOX_FRAME_ANCESTORS", "frame-ancestors 'self'")
    spec = importlib.util.spec_from_file_location(
        "branchbox_tap_proxy_bridge_test",
        REPO_ROOT / "apps" / "tap-sidecar" / "tap_proxy.py",
    )
    assert spec and spec.loader
    tap_mod = importlib.util.module_from_spec(spec)
    sys.modules["branchbox_tap_proxy_bridge_test"] = tap_mod
    spec.loader.exec_module(tap_mod)

    assert tap_mod.is_allowed_iso_peer("172.29.0.2", "172.29.0.0/16")
    assert tap_mod.is_allowed_iso_peer("127.0.0.1", "172.29.0.0/16")
    assert not tap_mod.is_allowed_iso_peer("172.23.0.5", "172.29.0.0/16")
    assert not tap_mod.is_allowed_iso_peer("8.8.8.8", "")

    async def _run() -> None:
        # 1. Mock workspace-egress-proxy echo endpoint
        async def _upstream_tcp(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                data = await reader.read(64)
                if data:
                    writer.write(b"PROXY:" + data)
                    await writer.drain()
            finally:
                writer.close()

        upstream_srv = await asyncio.start_server(_upstream_tcp, "127.0.0.1", 0)
        up_port = upstream_srv.sockets[0].getsockname()[1]

        egress_srv = await asyncio.start_server(
            tap_mod.make_egress_tcp_handler(
                "unresolvable.invalid",
                up_port,
                fallback_host="127.0.0.1",
                iso_cidr="172.29.0.0/16",
            ),
            "127.0.0.1",
            0,
        )
        egress_port = egress_srv.sockets[0].getsockname()[1]

        # 2. Mock orchestrator /internal/git-credentials endpoint
        received_creds: list[dict[str, object]] = []

        async def _mock_orch_cred(request: web.Request) -> web.Response:
            for h in ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto"):
                assert h not in request.headers
            body = json.loads(await request.text())
            received_creds.append({"auth": request.headers.get("Authorization"), "body": body})
            return web.json_response(
                {"username": "x-access-token", "password": "ghu_bridge_secret"},
                headers={"Cache-Control": "no-store"},
            )

        orch_app = web.Application()
        orch_app.router.add_post("/internal/git-credentials", _mock_orch_cred)
        orch_runner = web.AppRunner(orch_app)
        await orch_runner.setup()
        orch_site = web.TCPSite(orch_runner, "127.0.0.1", 0)
        await orch_site.start()
        orch_port = orch_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        cred_handler, owned_sess = tap_mod.make_cred_bridge_handler(
            f"http://unresolvable.invalid:{orch_port}/internal/git-credentials",
            fallback_url=f"http://127.0.0.1:{orch_port}/internal/git-credentials",
            iso_cidr="172.29.0.0/16",
        )
        cred_app = web.Application()
        cred_app.router.add_route("*", "/{tail:.*}", cred_handler)
        cred_runner = web.AppRunner(cred_app)
        await cred_runner.setup()
        cred_site = web.TCPSite(cred_runner, "127.0.0.1", 0)
        await cred_site.start()
        cred_port = cred_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        try:
            # Test egress TCP relay + fallback resolution
            r, w = await asyncio.open_connection("127.0.0.1", egress_port)
            w.write(b"CONNECT github.com:443 HTTP/1.1\r\n")
            await w.drain()
            res = await r.read(128)
            w.close()
            assert res.startswith(b"PROXY:CONNECT github.com:443")

            # Test cred bridge strictly enforces path, method, and headers
            async with ClientSession(trust_env=False) as cli:
                ok_resp = await cli.post(
                    f"http://127.0.0.1:{cred_port}/internal/git-credentials",
                    headers={"Authorization": "Bearer bbwc_tok_1"},
                    json={"protocol": "https", "host": "github.com", "path": "octocat/demo.git"},
                )
                assert ok_resp.status == 200, await ok_resp.text()
                assert "no-store" in ok_resp.headers.get("Cache-Control", "")
                assert await ok_resp.json() == {"username": "x-access-token", "password": "ghu_bridge_secret"}
                assert len(received_creds) == 1

                bad_path = await cli.post(
                    f"http://127.0.0.1:{cred_port}/api/projects",
                    headers={"Authorization": "Bearer bbwc_tok_1"},
                    json={},
                )
                assert bad_path.status == 403

                bad_method = await cli.get(f"http://127.0.0.1:{cred_port}/internal/git-credentials")
                assert bad_method.status == 403

                bad_fwd = await cli.post(
                    f"http://127.0.0.1:{cred_port}/internal/git-credentials",
                    headers={"Authorization": "Bearer bbwc_tok_1", "X-Forwarded-For": "1.2.3.4"},
                    json={},
                )
                assert bad_fwd.status == 403
        finally:
            if owned_sess is not None:
                await owned_sess.close()
            await cred_runner.cleanup()
            await orch_runner.cleanup()
            egress_srv.close()
            await egress_srv.wait_closed()
            upstream_srv.close()
            await upstream_srv.wait_closed()

    asyncio.run(_run())
