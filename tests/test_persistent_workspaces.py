from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.models import Project, ProjectSecret, User
from app.schemas import BranchInstance, DetectedStack, SandboxSession, ServiceSpec
from app.services.reaper import SandboxReaper
from app.services.sandbox_manager import SandboxManager
from fastapi.testclient import TestClient
from sqlalchemy import select

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_docker_proxy():
    spec = importlib.util.spec_from_file_location(
        "branchbox_docker_proxy_phase2",
        REPO_ROOT / "apps" / "docker-proxy" / "proxy.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["branchbox_docker_proxy_phase2"] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_zip_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)
    return buf.getvalue()


async def _seed_user_and_login(
    app: Any,
    tc: TestClient,
    *,
    user_id: str,
    github_id: int,
    username: str,
) -> str:
    now = datetime.now(UTC)
    async with app.state.db.session() as s:
        async with s.begin():
            s.add(
                User(
                    id=user_id,
                    github_id=github_id,
                    username=username,
                    email=f"{username}@example.com",
                    created_at=now,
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


def test_docker_proxy_allows_only_matching_workspace_volumes_and_blocks_host_binds() -> None:
    docker_proxy = _load_docker_proxy()

    # Volume create: strict name + labels
    assert docker_proxy.validate_volume_create_payload(
        {
            "Name": "branchbox-ws-proj-abc123",
            "Labels": {"branchbox.managed": "true", "branchbox.project_id": "proj-abc123"},
        }
    )[0]
    assert not docker_proxy.validate_volume_create_payload(
        {
            "Name": "arbitrary-volume",
            "Labels": {"branchbox.managed": "true", "branchbox.project_id": "proj-abc123"},
        }
    )[0]
    assert not docker_proxy.validate_volume_create_payload(
        {
            "Name": "branchbox-ws-proj-abc123",
            "Labels": {"branchbox.managed": "true", "branchbox.project_id": "proj-other"},
        }
    )[0]
    assert not docker_proxy.validate_volume_create_payload(
        {
            "Name": "branchbox-ws-proj-abc123",
            "Labels": {"branchbox.project_id": "proj-abc123"},
        }
    )[0]

    base_container = {
        "Labels": {
            "branchbox.managed": "true",
            "branchbox.role": "app",
            "branchbox.project_id": "proj-abc123",
        },
        "HostConfig": {
            "Runtime": "runsc",
            "CapDrop": ["ALL"],
            "ReadonlyRootfs": True,
            "SecurityOpt": ["no-new-privileges:true"],
            "NetworkMode": "branchbox-iso-1",
        },
    }

    # Valid Binds & Mounts
    valid_bind = {
        **base_container,
        "HostConfig": {**base_container["HostConfig"], "Binds": ["branchbox-ws-proj-abc123:/workspace:rw"]},
    }
    assert docker_proxy.validate_container_create_payload(valid_bind, require_gvisor=True)[0]

    valid_mount = {
        **base_container,
        "HostConfig": {
            **base_container["HostConfig"],
            "Mounts": [{"Type": "volume", "Source": "branchbox-ws-proj-abc123", "Target": "/workspace"}],
        },
    }
    assert docker_proxy.validate_container_create_payload(valid_mount, require_gvisor=True)[0]

    # Forbidden host binds, bad paths, wrong role, mismatched volume, or weakened security
    rejected_cases = [
        {**base_container["HostConfig"], "Binds": ["/etc:/workspace:ro"]},
        {**base_container["HostConfig"], "Binds": ["/var/run/docker.sock:/workspace:rw"]},
        {**base_container["HostConfig"], "Binds": ["/tmp:/workspace:rw"]},
        {**base_container["HostConfig"], "Binds": ["branchbox-ws-proj-abc123:/app:rw"]},
        {**base_container["HostConfig"], "Binds": ["branchbox-ws-other:/workspace:rw"]},
        {**base_container["HostConfig"], "Binds": ["branchbox-ws-proj-abc123:/workspace:rw", "/tmp:/tmp:rw"]},
        {
            **base_container["HostConfig"],
            "Mounts": [{"Type": "bind", "Source": "/etc", "Target": "/workspace"}],
        },
        {
            **base_container["HostConfig"],
            "Binds": ["branchbox-ws-proj-abc123:/workspace:rw"],
            "Runtime": "runc",
        },
        {
            **base_container["HostConfig"],
            "Binds": ["branchbox-ws-proj-abc123:/workspace:rw"],
            "ReadonlyRootfs": False,
        },
    ]
    for bad_hc in rejected_cases:
        ok, _ = docker_proxy.validate_container_create_payload(
            {"Labels": base_container["Labels"], "HostConfig": bad_hc},
            require_gvisor=True,
        )
        assert not ok, f"Expected policy rejection for {bad_hc}"

    # Tap containers must NEVER mount workspace volumes
    ok_tap_vol, _ = docker_proxy.validate_container_create_payload(
        {
            "Labels": {
                "branchbox.managed": "true",
                "branchbox.role": "tap",
                "branchbox.project_id": "proj-abc123",
            },
            "HostConfig": {**base_container["HostConfig"], "Runtime": "runc", "Binds": ["branchbox-ws-proj-abc123:/workspace:rw"]},
        },
        require_gvisor=True,
    )
    assert not ok_tap_vol

    async def fake_unix_get(path_only: str):
        if path_only == "/volumes/branchbox-ws-proj-abc123":
            return 200, {"Name": "branchbox-ws-proj-abc123", "Labels": {"branchbox.managed": "true"}}
        return 404, None

    orig_get = docker_proxy._unix_json_get
    docker_proxy._unix_json_get = fake_unix_get
    try:
        assert asyncio.run(docker_proxy.authorize_request("GET", "/volumes", b""))[0]
        assert asyncio.run(docker_proxy.authorize_request("GET", "/volumes/branchbox-ws-proj-abc123", b""))[0]
        assert not asyncio.run(docker_proxy.authorize_request("GET", "/volumes/host-vol", b""))[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/volumes/create",
                json.dumps(
                    {
                        "Name": "branchbox-ws-proj-abc123",
                        "Labels": {"branchbox.managed": "true", "branchbox.project_id": "proj-abc123"},
                    }
                ).encode(),
            )
        )[0]
        assert asyncio.run(docker_proxy.authorize_request("DELETE", "/volumes/branchbox-ws-proj-abc123", b""))[0]
        assert not asyncio.run(docker_proxy.authorize_request("DELETE", "/volumes/host-vol", b""))[0]
    finally:
        docker_proxy._unix_json_get = orig_get


def test_projects_crud_ownership_quotas_secrets_sleep_wake_and_delete(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, orchestrator, _, _ = isolated_app
    test_settings.max_projects_per_user = 2
    test_settings.max_running_workspaces_per_user = 1

    # Guest users cannot create persistent projects
    guest_tc = TestClient(app)
    g_login = guest_tc.post("/api/auth/login", json={"mode": "guest"})
    assert g_login.status_code == 200
    g_csrf = g_login.json()["csrf_token"]
    denied_guest = guest_tc.post(
        "/api/projects",
        headers={"X-CSRF-Token": g_csrf, "Origin": "http://localhost:3002"},
        json={"repo_url": "https://github.com/octocat/Hello-World"},
    )
    assert denied_guest.status_code == 401

    alice_tc = TestClient(app)
    bob_tc = TestClient(app)
    alice_csrf = asyncio.run(
        _seed_user_and_login(app, alice_tc, user_id="usr_alice", github_id=101, username="alice")
    )
    bob_csrf = asyncio.run(
        _seed_user_and_login(app, bob_tc, user_id="usr_bob", github_id=202, username="bob")
    )
    alice_hdrs = {"X-CSRF-Token": alice_csrf, "Origin": "http://localhost:3002"}
    bob_hdrs = {"X-CSRF-Token": bob_csrf, "Origin": "http://localhost:3002"}

    launched_sessions: list[dict[str, Any]] = []
    suspended_sessions: list[str] = []
    deleted_sessions: list[str] = []

    async def fake_create_session(
        repo_url: str,
        branches: list[str],
        token: str | None = None,
        *,
        owner_id: str = "local",
        overrides: Any = None,
        manual_config: Any = None,
        persistent_project_id: str | None = None,
        workspace_volume_name: str | None = None,
        extra_env_vars: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> SandboxSession:
        del token, overrides, manual_config, kwargs
        sid = f"sess-proj-{len(launched_sessions) + 1}"
        now = datetime.now(UTC).isoformat()
        sess = SandboxSession(
            session_id=sid,
            owner_id=owner_id,
            source_type="git",
            project_name=repo_url.rsplit("/", 1)[-1],
            persistent_project_id=persistent_project_id,
            workspace_volume_name=workspace_volume_name,
            repo_url=repo_url,
            owner="octocat",
            repo_name="hello",
            base_branch=branches[0],
            preview_url=f"http://{sid}.localtest.me",
            instances=[
                BranchInstance(
                    instance_id=f"{sid}-0",
                    branch_name=branches[0],
                    branch_slug=sid,
                    status="starting",
                    network_name=f"branchbox-iso-{sid}-0",
                    preview_url=f"http://{sid}.localtest.me",
                    persistent_project_id=persistent_project_id,
                    workspace_volume_name=workspace_volume_name,
                )
            ],
            status="initializing",
            created_at=now,
            expires_at=now,
            updated_at=now,
        )
        await orchestrator._save_session(sess)
        launched_sessions.append({"sid": sid, "env": dict(extra_env_vars or {}), "vol": workspace_volume_name})
        return sess

    async def fake_suspend(session_id: str, *, reason: str | None = None) -> None:
        del reason
        suspended_sessions.append(session_id)

    async def fake_delete(session_id: str, *, reason: str | None = None) -> None:
        del reason
        deleted_sessions.append(session_id)

    async def fake_prebaked(**kwargs: Any) -> SandboxSession:
        return await fake_create_session(
            kwargs["repo_url"],
            [kwargs["branch_name"]],
            owner_id=kwargs["owner_id"],
            persistent_project_id=kwargs["project_id"],
            workspace_volume_name=kwargs["workspace_volume_name"],
            extra_env_vars=kwargs.get("extra_env_vars"),
        )

    monkeypatch.setattr(orchestrator, "create_session", fake_create_session)
    monkeypatch.setattr(orchestrator, "suspend_persistent_session", fake_suspend)
    monkeypatch.setattr(orchestrator, "delete_session", fake_delete)
    monkeypatch.setattr(orchestrator, "create_prebaked_project_session", fake_prebaked)

    create_resp = alice_tc.post(
        "/api/projects",
        headers=alice_hdrs,
        json={
            "repo_url": "https://github.com/octocat/Hello-World",
            "name": "My Demo App",
            "branch": "main",
            "secrets": {"API_SECRET": "super-secret-value-123"},
            "auto_start": True,
        },
    )
    assert create_resp.status_code == 201
    proj = create_resp.json()
    proj_id = proj["id"]
    vol_name = proj["workspace_volume_name"]
    assert vol_name == f"branchbox-ws-{proj_id}"
    assert proj["workspace_status"] == "starting"
    assert proj["secret_count"] == 1
    assert launched_sessions[0]["env"] == {"API_SECRET": "super-secret-value-123"}
    assert vol_name in app.state.docker.volumes._volumes

    # Simulate provisioning finishing -> running with cached DetectedStack
    running_sess = asyncio.run(orchestrator.get_session(proj["active_session_id"]))
    assert running_sess is not None
    done_inst = running_sess.instances[0].model_copy(
        update={
            "status": "running",
            "detected_stack": DetectedStack(
                mode="standard",
                languages=["Next.js"],
                use_workspace_copy=True,
                services=[ServiceSpec(name="web", cmd="npm start", port=3000, is_primary_web=True)],
            ),
        }
    )
    asyncio.run(orchestrator._project_state_hook(running_sess, done_inst))
    assert alice_tc.get(f"/api/projects/{proj_id}").json()["workspace_status"] == "running"

    # Running workspace quota (1) rejects creating a second running project via zip upload
    zip_bytes = _make_zip_bytes({"package.json": '{"name":"demo","scripts":{"start":"node index.js"}}'})
    quota_running_resp = alice_tc.post(
        "/api/projects",
        headers=alice_hdrs,
        files={"archive": ("local-demo.zip", zip_bytes, "application/zip")},
        data={"project_name": "second-local"},
    )
    assert quota_running_resp.status_code == 429

    # Bob cannot see, read, wake, sleep, inspect secrets, update secrets, or delete Alice's project
    assert bob_tc.get("/api/projects").json() == []
    assert bob_tc.get(f"/api/projects/{proj_id}").status_code == 403
    assert bob_tc.post(f"/api/projects/{proj_id}/wake", headers=bob_hdrs).status_code == 403
    assert bob_tc.post(f"/api/projects/{proj_id}/sleep", headers=bob_hdrs).status_code == 403
    assert bob_tc.get(f"/api/projects/{proj_id}/secrets").status_code == 403
    assert bob_tc.put(f"/api/projects/{proj_id}/secrets", headers=bob_hdrs, json={"secrets": {"X": "1"}}).status_code == 403
    assert bob_tc.delete(f"/api/projects/{proj_id}/secrets/API_SECRET", headers=bob_hdrs).status_code == 403
    assert bob_tc.delete(f"/api/projects/{proj_id}", headers=bob_hdrs).status_code == 403

    # Secrets GET masks values and never exposes plaintext; DB stores ciphertext; reserved keys blocked
    sec_get = alice_tc.get(f"/api/projects/{proj_id}/secrets")
    assert sec_get.status_code == 200
    assert sec_get.json()["items"][0]["key"] == "API_SECRET"
    assert "super-secret-value-123" not in sec_get.text

    bad_sec = alice_tc.put(
        f"/api/projects/{proj_id}/secrets",
        headers=alice_hdrs,
        json={"secrets": {"LD_PRELOAD": "/tmp/evil.so"}},
    )
    assert bad_sec.status_code == 422

    add_sec = alice_tc.put(
        f"/api/projects/{proj_id}/secrets",
        headers=alice_hdrs,
        json={"secrets": {"DB_PASS": "db-pass-456"}},
    )
    assert add_sec.status_code == 200
    assert {item["key"] for item in add_sec.json()["items"]} == {"API_SECRET", "DB_PASS"}
    assert "db-pass-456" not in add_sec.text

    async def _check_raw_db_secret() -> list[str]:
        async with app.state.db.session() as s:
            rows = (await s.execute(select(ProjectSecret).where(ProjectSecret.project_id == proj_id))).scalars().all()
            return [r.value_enc for r in rows]

    raw_encs = asyncio.run(_check_raw_db_secret())
    assert all("super-secret" not in enc and "db-pass" not in enc for enc in raw_encs)

    # Sleep preserves Docker volume while tearing down container session
    sleep_resp = alice_tc.post(f"/api/projects/{proj_id}/sleep", headers=alice_hdrs)
    assert sleep_resp.status_code == 200
    assert sleep_resp.json()["workspace_status"] == "sleeping"
    assert sleep_resp.json()["active_session_id"] is None
    assert vol_name in app.state.docker.volumes._volumes
    assert len(suspended_sessions) == 1

    # Pure GET keeps sleeping status; GET ?auto_wake=true wakes and injects updated decrypted secrets!
    assert alice_tc.get(f"/api/projects/{proj_id}").json()["workspace_status"] == "sleeping"
    wake_resp = alice_tc.get(f"/api/projects/{proj_id}?auto_wake=true")
    assert wake_resp.status_code == 200
    assert wake_resp.json()["workspace_status"] == "starting"
    assert len(launched_sessions) == 2
    assert launched_sessions[1]["env"] == {"API_SECRET": "super-secret-value-123", "DB_PASS": "db-pass-456"}

    # Sleep first project so running slot frees, then verify max_projects_per_user=2 enforcement
    alice_tc.post(f"/api/projects/{proj_id}/sleep", headers=alice_hdrs)
    second_proj = alice_tc.post(
        "/api/projects",
        headers=alice_hdrs,
        json={"repo_url": "https://github.com/octocat/Hello-World", "auto_start": False},
    )
    assert second_proj.status_code == 201
    third_proj = alice_tc.post(
        "/api/projects",
        headers=alice_hdrs,
        json={"repo_url": "https://github.com/octocat/Hello-World", "auto_start": False},
    )
    assert third_proj.status_code == 429

    # Delete secret key cleanly
    del_sec = alice_tc.delete(f"/api/projects/{proj_id}/secrets/DB_PASS", headers=alice_hdrs)
    assert del_sec.status_code == 200
    assert [item["key"] for item in del_sec.json()["items"]] == ["API_SECRET"]

    # Delete project removes DB rows + named /workspace volume
    del_proj = alice_tc.delete(f"/api/projects/{proj_id}", headers=alice_hdrs)
    assert del_proj.status_code == 200
    assert vol_name not in app.state.docker.volumes._volumes
    assert alice_tc.get(f"/api/projects/{proj_id}").status_code == 404


def test_tmux_terminal_config_and_base_images_and_entrypoint() -> None:
    cmd, env, workdir = SandboxManager.build_terminal_exec_config(persistent_workspace=True)
    assert workdir == "/workspace"
    assert env["HISTFILE"] == "/workspace/.bb-meta/bash_history"
    assert env["HISTSIZE"] == "5000"
    assert env["PROMPT_COMMAND"] == "history -a"
    assert env["TMUX_TMPDIR"] == "/tmp/tmux"
    assert "tmux new-session -A -s branchbox -c /workspace" in cmd[2]
    assert "exec /bin/bash -l" in cmd[2]

    eph_cmd, eph_env, eph_workdir = SandboxManager.build_terminal_exec_config(persistent_workspace=False)
    assert eph_workdir == "/app"
    assert eph_env["HISTFILE"] == "/tmp/.bash_history"
    assert "tmux" not in eph_cmd[2]

    node_base = (REPO_ROOT / "infra" / "templates" / "Dockerfile.base-node20").read_text(encoding="utf-8")
    py_base = (REPO_ROOT / "infra" / "templates" / "Dockerfile.base-python-ml").read_text(encoding="utf-8")
    assert "tmux" in node_base
    assert "tmux" in py_base

    entry_tpl = (REPO_ROOT / "apps" / "orchestrator" / "app" / "templates" / "branchbox-entry.sh.j2").read_text(
        encoding="utf-8"
    )
    assert "/workspace/.bb-meta" in entry_tpl
    assert "BRANCHBOX_PERSISTENT_WORKSPACE" in entry_tpl


async def test_reaper_sleeps_idle_persistent_workspaces_without_deleting_volumes(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, orchestrator, _, _ = isolated_app
    test_settings.sandbox_idle_ttl_minutes = 5
    test_settings.workspace_idle_sleep_minutes = 20

    now = datetime.now(UTC)
    old_act = now - timedelta(minutes=25)
    proj_id = "proj-idle123"
    vol_name = f"branchbox-ws-{proj_id}"

    await orchestrator.sandbox_manager.ensure_workspace_volume(
        project_id=proj_id,
        volume_name=vol_name,
        user_id="usr_alice",
    )

    async with app.state.db.session() as s:
        async with s.begin():
            s.add(
                User(
                    id="usr_alice",
                    github_id=777,
                    username="alice",
                    created_at=old_act,
                    updated_at=old_act,
                )
            )
            s.add(
                Project(
                    id=proj_id,
                    user_id="usr_alice",
                    name="persistent-idle",
                    slug="persistent-idle-123",
                    source_type="git",
                    repo_url="https://github.com/octocat/Hello-World",
                    default_branch="main",
                    workspace_volume_name=vol_name,
                    workspace_status="running",
                    active_session_id="sess-pers-1",
                    preview_url="http://sess-pers-1.localtest.me",
                    last_active_at=old_act,
                    settings_json="{}",
                    created_at=old_act,
                )
            )

    pers_sess = SandboxSession(
        session_id="sess-pers-1",
        owner_id="usr_alice",
        persistent_project_id=proj_id,
        workspace_volume_name=vol_name,
        repo_url="https://github.com/octocat/Hello-World",
        owner="octocat",
        repo_name="Hello-World",
        base_branch="main",
        preview_url="http://sess-pers-1.localtest.me",
        instances=[
            BranchInstance(
                instance_id="sess-pers-1-0",
                branch_name="main",
                branch_slug="sess-pers-1",
                status="running",
                container_id="app-pers-1",
                tap_container_id="tap-pers-1",
                network_name="branchbox-iso-sess-pers-1-0",
                preview_url="http://sess-pers-1.localtest.me",
                persistent_project_id=proj_id,
                workspace_volume_name=vol_name,
            )
        ],
        status="running",
        created_at=old_act.isoformat(),
        expires_at=old_act.isoformat(),
        max_expires_at=old_act.isoformat(),
        last_activity_at=old_act.isoformat(),
        updated_at=old_act.isoformat(),
    )
    eph_sess = SandboxSession(
        session_id="sess-eph-1",
        owner_id="guest:anon",
        repo_url="https://github.com/octocat/Hello-World",
        owner="octocat",
        repo_name="Hello-World",
        base_branch="main",
        preview_url="http://sess-eph-1.localtest.me",
        instances=[
            BranchInstance(
                instance_id="sess-eph-1-0",
                branch_name="main",
                branch_slug="sess-eph-1",
                status="running",
                network_name="branchbox-iso-sess-eph-1-0",
                preview_url="http://sess-eph-1.localtest.me",
            )
        ],
        status="running",
        created_at=old_act.isoformat(),
        expires_at=old_act.isoformat(),
        max_expires_at=(now + timedelta(minutes=30)).isoformat(),
        last_activity_at=old_act.isoformat(),
        updated_at=old_act.isoformat(),
    )
    await orchestrator._save_session(pers_sess)
    await orchestrator._save_session(eph_sess)

    async def fake_measure(_container_ref: str) -> float:
        return 920.0

    monkeypatch.setattr(orchestrator.sandbox_manager, "measure_workspace_usage_mb", fake_measure)
    monkeypatch.setattr(orchestrator.sandbox_manager, "remove_container_if_exists", lambda _c: asyncio.sleep(0, result=True))
    monkeypatch.setattr(orchestrator.sandbox_manager, "teardown_isolated_network", lambda _n: asyncio.sleep(0, result=True))

    reaper = SandboxReaper(
        settings=test_settings,
        docker_client=app.state.docker,
        sandbox_manager=orchestrator.sandbox_manager,
        session_orchestrator=orchestrator,
        project_service=app.state.project_service,
    )
    reaped = await reaper.reap_expired_sandboxes()
    assert reaped >= 2

    # Ephemeral session was deleted cleanly
    eph_after = await orchestrator.get_session("sess-eph-1")
    assert eph_after is not None and eph_after.status == "stopped"

    # Persistent project transitioned to sleeping WITH /workspace volume preserved and disk measured
    async with app.state.db.session() as s:
        proj_after = (await s.execute(select(Project).where(Project.id == proj_id))).scalar_one()
        assert proj_after.workspace_status == "sleeping"
        assert proj_after.active_session_id is None
        assert proj_after.workspace_disk_mb == 920.0
    assert vol_name in app.state.docker.volumes._volumes
