from __future__ import annotations

import asyncio
import io
import json
import os
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
import app.services.session_orchestrator as so_mod
from app.schemas import SecurityPosture, ServiceHealth
from app.services.reaper import SandboxReaper


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _login_headers(client, *, username: str = "alice", access_key: str = "user-passcode-123") -> dict[str, str]:
    resp = client.post(
        "/api/auth/login",
        json={"access_key": access_key, "username": username, "mode": "passcode"},
    )
    assert resp.status_code == 200
    csrf = resp.json()["csrf_token"]
    tok = client.post(
        "/api/auth/token",
        headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"},
    )
    assert tok.status_code == 200
    return {
        "Authorization": f"Bearer {tok.json()['token']}",
        "Origin": "http://localhost:3002",
    }


def _mock_pipeline(monkeypatch: pytest.MonkeyPatch, orchestrator: Any) -> dict[str, Any]:
    recorded: dict[str, Any] = {
        "clone_called": False,
        "cache_keys": [],
        "build_keys": [],
        "clone_dirs": [],
        "stacks": [],
        "restarts": [],
    }

    async def fail_if_cloned(**_kwargs: Any) -> tuple[str, bool]:
        recorded["clone_called"] = True
        raise AssertionError("git clone must NOT be invoked for upload sessions")

    monkeypatch.setattr(so_mod, "fast_clone_with_mirror_cache", fail_if_cloned)

    orig_build_key_fn = so_mod.compute_build_key
    orig_shared_key_fn = so_mod.compute_shared_layer_cache_key

    def spy_build_key(**kwargs: Any) -> str:
        key = orig_build_key_fn(**kwargs)
        recorded["build_keys"].append(key)
        return key

    monkeypatch.setattr(so_mod, "compute_build_key", spy_build_key)

    def spy_shared_key(**kwargs: Any) -> str:
        key = orig_shared_key_fn(**kwargs)
        recorded["cache_keys"].append(key)
        return key

    monkeypatch.setattr(so_mod, "compute_shared_layer_cache_key", spy_shared_key)

    async def fake_build_single_stack(
        *,
        clone_dir: Path,
        img_name: str,
        stack: Any,
        public_env: dict[str, str],
        build_log: Any,
        sys_log: Any,
        cache_registry: str = "",
        cache_key: str = "",
        telemetry_out: Any = None,
        heal_opts: Any = None,
        **kwargs: Any,
    ) -> None:
        del img_name, public_env, build_log, sys_log, cache_registry, telemetry_out, heal_opts, kwargs
        recorded["clone_dirs"].append(clone_dir)
        recorded["stacks"].append(stack)
        recorded.setdefault("single_stack_cache_keys", []).append(cache_key)

    async def fake_start_container(**kwargs: Any) -> tuple[str, str, None, dict[str, int], SecurityPosture]:
        return f"cid-{kwargs['instance_id']}", kwargs["branch_slug"], None, {}, SecurityPosture(
            gvisor_enforced=False,
            runtime="runc",
        )

    async def fake_wait_ready(**_kwargs: Any) -> list[ServiceHealth]:
        return [
            ServiceHealth(
                name="web",
                state="RUNNING",
                port=3000,
                port_open=True,
                http_ok=True,
                is_primary_web=True,
            )
        ]

    async def fake_restart_container(**kwargs: Any) -> list[ServiceHealth]:
        recorded["restarts"].append(kwargs["container_id"])
        return [
            ServiceHealth(
                name="web",
                state="RUNNING",
                port=3000,
                port_open=True,
                http_ok=True,
                is_primary_web=True,
            )
        ]

    monkeypatch.setattr(orchestrator, "_build_single_stack", fake_build_single_stack)
    monkeypatch.setattr(orchestrator.sandbox_manager, "start_branch_container", fake_start_container)
    monkeypatch.setattr(orchestrator.sandbox_manager, "wait_until_ready", fake_wait_ready)
    monkeypatch.setattr(orchestrator.sandbox_manager, "restart_branch_container", fake_restart_container)
    monkeypatch.setattr(orchestrator, "_start_runtime_log_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(orchestrator, "_start_health_watcher", lambda *_a, **_kw: None)
    return recorded


async def _async_login_headers(
    ac: httpx.AsyncClient,
    *,
    username: str = "alice",
    access_key: str = "user-passcode-123",
) -> dict[str, str]:
    resp = await ac.post(
        "/api/auth/login",
        json={"access_key": access_key, "username": username, "mode": "passcode"},
    )
    assert resp.status_code == 200
    csrf = resp.json()["csrf_token"]
    tok = await ac.post(
        "/api/auth/token",
        headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"},
    )
    assert tok.status_code == 200
    return {
        "Authorization": f"Bearer {tok.json()['token']}",
        "Origin": "http://localhost:3002",
    }


def test_upload_requires_auth_and_csrf(client) -> None:
    payload = _zip_bytes({"package.json": b'{"name":"demo","scripts":{"start":"node index.js"}}'})
    unauth = client.post(
        "/api/sessions/upload",
        files={"archive": ("demo.zip", payload, "application/zip")},
        data={"project_name": "demo"},
    )
    assert unauth.status_code == 401

    login_resp = client.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "alice", "mode": "passcode"},
    )
    assert login_resp.status_code == 200
    # Cookie auth without CSRF token must fail closed with 403
    no_csrf = client.post(
        "/api/sessions/upload",
        files={"archive": ("demo.zip", payload, "application/zip")},
    )
    assert no_csrf.status_code == 403


async def test_upload_lifecycle_rate_limit_cache_git_guards_and_cleanup(
    isolated_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, orchestrator, snapshot_service, _ = isolated_app
    recorded = _mock_pipeline(monkeypatch, orchestrator)

    project_zip = _zip_bytes(
        {
            "my-local-app/package.json": json.dumps(
                {"name": "my-local-app", "scripts": {"dev": "node server.js"}}
            ).encode(),
            "my-local-app/package-lock.json": b'{"lockfileVersion":3}\n',
            "my-local-app/server.js": b"console.log('v1');\n",
        }
    )
    overrides = json.dumps({"deploy_mode": "manual", "runtime": "node20", "start_cmd": "node server.js", "preview_mode": "fast", "port": 4100, "env_overrides": {"API_SECRET": "super-secret-value"}})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        headers = await _async_login_headers(ac, username="alice")
        resp = await ac.post(
            "/api/sessions/upload",
            headers=headers,
            files={"archive": ("my-local-app.zip", project_zip, "application/zip")},
            data={"project_name": "My Local App", "overrides_json": overrides},
        )
        assert resp.status_code == 201, resp.text
        assert resp.headers["x-ratelimit-limit"] == str(test_settings.rate_limit_sessions_per_hour)
        assert int(resp.headers["x-ratelimit-remaining"]) == test_settings.rate_limit_sessions_per_hour - 1
        assert resp.headers["x-active-sessions"] == "1"
        assert resp.headers["x-max-active-sessions"] == str(test_settings.max_active_sessions)

        body = resp.json()
        session_id = body["session_id"]
        assert body["source_type"] == "upload"
        assert body["project_name"] == "My Local App"
        assert body["upload_file_count"] == 3
        assert body["upload_size_bytes"] == len(project_zip)
        assert body["base_branch"] == "local"
        assert body["compare_branch"] is None
        assert body["repo_url"] == "upload://local/my-local-app"
        assert body["overrides_configured"] is True
        assert len(body["instances"]) == 1
        inst = body["instances"][0]
        assert inst["branch_name"] == "local"
        assert inst["branch_slug"].startswith("local--my-local-app-")
        assert inst["source_type"] == "upload"

        task = orchestrator._session_tasks.get(session_id)
        if task is not None:
            await asyncio.wait_for(task, timeout=10.0)

        live_session = (await ac.get(f"/api/sessions/{session_id}", headers=headers)).json()
        assert live_session["status"] == "running", live_session
        assert recorded["clone_called"] is False
        assert len(recorded["clone_dirs"]) == 1
        workspace_dir = recorded["clone_dirs"][0]
        assert (workspace_dir / "package.json").is_file()
        assert (workspace_dir / "server.js").is_file()
        assert recorded["stacks"][0].preview_mode == "fast"
        assert live_session["instances"][0]["timings"]["clone_ms"] == 0.0

        # Staging .uploads folder must not retain consumed temporary zips
        uploads_dir = test_settings.sandbox_base_dir / ".uploads"
        assert not any(uploads_dir.glob("bb-upload-*.zip"))

        # Git-only endpoints reject uploaded sessions cleanly with HTTP 400
        assert (
            await ac.post(
                f"/api/sessions/{session_id}/compare",
                headers=headers,
                json={"branch": "dev"},
            )
        ).status_code == 400
        assert (await ac.get(f"/api/sessions/{session_id}/diff", headers=headers)).status_code == 400
        assert (
            await ac.get(
                f"/api/sessions/{session_id}/diff/file",
                headers=headers,
                params={"path": "package.json"},
            )
        ).status_code == 400

        # Restart works cleanly in-place
        restart_resp = await ac.post(
            f"/api/sessions/{session_id}/branches/{inst['branch_slug']}/restart",
            headers=headers,
        )
        assert restart_resp.status_code == 200
        assert len(recorded["restarts"]) == 1

        # Snapshot creation succeeds without Git diff errors, and relaunch returns clear 400
        snap_resp = await ac.post(
            f"/api/sessions/{session_id}/snapshot",
            headers=headers,
            json={"is_public": False},
        )
        assert snap_resp.status_code == 201
        snap_id = snap_resp.json()["snapshot_id"]
        relaunch_resp = await ac.post(f"/api/snapshots/{snap_id}/relaunch", headers=headers)
        assert relaunch_resp.status_code == 400
        assert snapshot_service is not None

        # Re-uploading after editing a source file (same lockfile) MUST reuse the same layer cache_key
        edited_zip = _zip_bytes(
            {
                "my-local-app/package.json": json.dumps(
                    {"name": "my-local-app", "scripts": {"dev": "node server.js"}}
                ).encode(),
                "my-local-app/package-lock.json": b'{"lockfileVersion":3}\n',
                "my-local-app/server.js": b"console.log('v2 edited source');\n",
            }
        )
        resp2 = await ac.post(
            "/api/sessions/upload",
            headers=headers,
            files={"archive": ("my-local-app.zip", edited_zip, "application/zip")},
            data={"project_name": "My Local App", "overrides_json": overrides},
        )
        assert resp2.status_code == 201
        session_id_2 = resp2.json()["session_id"]
        task2 = orchestrator._session_tasks.get(session_id_2)
        if task2 is not None:
            await asyncio.wait_for(task2, timeout=10.0)
        live2 = (await ac.get(f"/api/sessions/{session_id_2}", headers=headers)).json()
        assert live2["status"] == "running", live2
        assert len(recorded["single_stack_cache_keys"]) == 2
        assert recorded["single_stack_cache_keys"][0] == recorded["single_stack_cache_keys"][1]
        assert recorded["build_keys"][0] != recorded["build_keys"][1]

        # Deleting upload session removes extracted workspace folder cleanly
        del_resp = await ac.delete(f"/api/sessions/{session_id}", headers=headers)
        assert del_resp.status_code == 200
        assert not (test_settings.sandbox_base_dir / session_id).exists()

        del_resp2 = await ac.delete(f"/api/sessions/{session_id_2}", headers=headers)
        assert del_resp2.status_code == 200
        assert not (test_settings.sandbox_base_dir / session_id_2).exists()


async def test_upload_lockfile_change_rotates_cache_key(
    isolated_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _, orchestrator, _, _ = isolated_app
    recorded = _mock_pipeline(monkeypatch, orchestrator)

    zip_v1 = _zip_bytes(
        {
            "package.json": b'{"name":"demo","scripts":{"start":"node app.js"}}',
            "package-lock.json": b'{"lockfileVersion":3,"packages":{"a":"1.0.0"}}',
            "app.js": b"console.log(1);",
        }
    )
    zip_v2 = _zip_bytes(
        {
            "package.json": b'{"name":"demo","scripts":{"start":"node app.js"}}',
            "package-lock.json": b'{"lockfileVersion":3,"packages":{"a":"2.0.0"}}',
            "app.js": b"console.log(1);",
        }
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        headers = await _async_login_headers(ac, username="alice")
        r1 = await ac.post(
            "/api/sessions/upload",
            headers=headers,
            files={"archive": ("demo.zip", zip_v1, "application/zip")},
            data={"overrides_json": json.dumps({"deploy_mode": "manual", "runtime": "node20", "start_cmd": "node app.js"})},
        )
        r2 = await ac.post(
            "/api/sessions/upload",
            headers=headers,
            files={"archive": ("demo.zip", zip_v2, "application/zip")},
            data={"overrides_json": json.dumps({"deploy_mode": "manual", "runtime": "node20", "start_cmd": "node app.js"})},
        )
        assert r1.status_code == 201 and r2.status_code == 201
        for sid in (r1.json()["session_id"], r2.json()["session_id"]):
            t = orchestrator._session_tasks.get(sid)
            if t is not None:
                await asyncio.wait_for(t, timeout=10.0)
        assert recorded["single_stack_cache_keys"][0] != recorded["single_stack_cache_keys"][1]
        await ac.delete(f"/api/sessions/{r1.json()['session_id']}", headers=headers)
        await ac.delete(f"/api/sessions/{r2.json()['session_id']}", headers=headers)


def test_upload_rejects_oversized_invalid_disabled_and_bad_overrides(isolated_app, client) -> None:
    _, test_settings, _, _, _ = isolated_app
    headers = _login_headers(client, username="alice")
    uploads_dir = test_settings.sandbox_base_dir / ".uploads"

    # 1. Non-ZIP file rejected cleanly with 400 (magic byte check)
    bad = client.post(
        "/api/sessions/upload",
        headers=headers,
        files={"archive": ("not-a-zip.zip", b"#!/bin/sh\necho pwn\n", "application/zip")},
    )
    assert bad.status_code == 400
    assert not list(uploads_dir.glob("bb-upload-*.zip"))

    # 2. Compressed size exceeding MAX_UPLOAD_COMPRESSED_BYTES rejected with 413
    monkeypatch_orig = test_settings.max_upload_compressed_bytes
    test_settings.max_upload_compressed_bytes = 2048
    try:
        large_raw = b"PK\x03\x04" + b"X" * 600_000
        too_big = client.post(
            "/api/sessions/upload",
            headers=headers,
            files={"archive": ("big.zip", large_raw, "application/zip")},
        )
        assert too_big.status_code == 413
        assert not list(uploads_dir.glob("bb-upload-*.zip"))
    finally:
        test_settings.max_upload_compressed_bytes = monkeypatch_orig

    # 2b. Chunked streaming upload WITHOUT Content-Length exceeding limit aborts mid-stream with 413
    from app.services.upload_service import UploadTooLargeError, stream_multipart_upload_to_tempfile

    boundary = b"----bbChunkedTest"
    bad_payload = (
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="archive"; filename="big.zip"\r\n'
        b"Content-Type: application/zip\r\n\r\n"
        b"PK\x03\x04" + (b"Z" * 10_000) + b"\r\n"
        b"--" + boundary + b"--\r\n"
    )

    async def _chunked_body():
        for i in range(0, len(bad_payload), 512):
            yield bad_payload[i : i + 512]

    with pytest.raises(UploadTooLargeError):
        asyncio.run(
            stream_multipart_upload_to_tempfile(
                content_type="multipart/form-data; boundary=----bbChunkedTest",
                content_length=None,
                body_stream=_chunked_body,
                staging_dir=uploads_dir,
                max_compressed_bytes=4096,
            )
        )
    assert not list(uploads_dir.glob("bb-upload-*.zip"))

    # 3. Invalid overrides_json returns 422 and cleans up staged zip
    valid_zip = _zip_bytes({"index.html": b"<h1>hello</h1>"})
    bad_json = client.post(
        "/api/sessions/upload",
        headers=headers,
        files={"archive": ("site.zip", valid_zip, "application/zip")},
        data={"overrides_json": "{not-valid-json"},
    )
    assert bad_json.status_code == 422
    assert not list(uploads_dir.glob("bb-upload-*.zip"))

    # 4. UPLOAD_ENABLED=false returns 422
    test_settings.upload_enabled = False
    try:
        disabled = client.post(
            "/api/sessions/upload",
            headers=headers,
            files={"archive": ("site.zip", valid_zip, "application/zip")},
        )
        assert disabled.status_code == 422
    finally:
        test_settings.upload_enabled = True


async def test_upload_rate_limit_enforced(
    isolated_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, orchestrator, _, _ = isolated_app
    test_settings.rate_limit_sessions_per_hour = 2
    _mock_pipeline(monkeypatch, orchestrator)
    valid_zip = _zip_bytes({"index.html": b"<h1>hi</h1>"})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        headers = await _async_login_headers(ac, username="alice")
        launched: list[str] = []
        for _ in range(2):
            ok = await ac.post(
                "/api/sessions/upload",
                headers=headers,
                files={"archive": ("site.zip", valid_zip, "application/zip")},
                data={"overrides_json": json.dumps({"deploy_mode": "manual", "runtime": "static", "output_dir": "."})},
            )
            assert ok.status_code == 201
            launched.append(ok.json()["session_id"])

        limited = await ac.post(
            "/api/sessions/upload",
            headers=headers,
            files={"archive": ("site.zip", valid_zip, "application/zip")},
            data={"overrides_json": json.dumps({"deploy_mode": "manual", "runtime": "static", "output_dir": "."})},
        )
        assert limited.status_code == 429
        assert limited.headers["x-ratelimit-remaining"] == "0"
        assert int(limited.headers["retry-after"]) >= 1

        for sid in launched:
            await ac.delete(f"/api/sessions/{sid}", headers=headers)


def test_reaper_preserves_uploads_dir_and_sweeps_stale_upload_artifacts(
    isolated_app,
    fake_docker,
) -> None:
    _, test_settings, orchestrator, _, _ = isolated_app
    reaper = SandboxReaper(
        settings=test_settings,
        docker_client=fake_docker,
        sandbox_manager=orchestrator.sandbox_manager,
        session_orchestrator=orchestrator,
    )

    uploads_dir = test_settings.sandbox_base_dir / ".uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    stale_zip = uploads_dir / "bb-upload-old.zip"
    fresh_zip = uploads_dir / "bb-upload-fresh.zip"
    stale_zip.write_bytes(b"PK\x03\x04old")
    fresh_zip.write_bytes(b"PK\x03\x04fresh")
    old_ts = time.time() - 3600
    os.utime(uploads_dir, (old_ts, old_ts))
    os.utime(stale_zip, (old_ts, old_ts))

    stale_session_dir = test_settings.sandbox_base_dir / "orphaned-upload-session"
    stale_session_dir.mkdir(parents=True, exist_ok=True)
    (stale_session_dir / "package.json").write_text("{}", encoding="utf-8")
    os.utime(stale_session_dir, (old_ts, old_ts))

    removed = asyncio.run(reaper._sweep_stale_dirs(min_age_seconds=60))
    assert removed >= 2
    assert uploads_dir.is_dir()
    assert not stale_zip.exists()
    assert fresh_zip.exists()
    assert not stale_session_dir.exists()
