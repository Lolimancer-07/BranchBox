from __future__ import annotations

import asyncio
import json
import shutil
import struct
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.models import Project, User
from app.schemas import BranchInstance, SandboxSession
from app.services.sandbox_manager import SandboxManager
from app.services.workspace_files_service import (
    _DISPATCH_SH,
    _NODE_HELPER,
    _PY_HELPER,
    MAX_FILE_BYTES,
    detect_language_hint,
    normalize_relative_workspace_path,
)
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]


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


def _make_csrf_headers(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"}


def _bind_local_helper(
    app: Any,
    ws_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    prefer_node: bool = False,
) -> None:
    """Execute the real Python (or Node) workspace helper script against a temporary workspace directory."""
    py_script = _PY_HELPER.replace('WS_ROOT = "/workspace"', f"WS_ROOT = {json.dumps(str(ws_dir))}")
    node_script = _NODE_HELPER.replace('const WS_ROOT = "/workspace";', f"const WS_ROOT = {json.dumps(str(ws_dir))};")

    async def _fake_exec(
        container_ref: str,
        cmd: list[str],
        stdin_data: bytes | str,
        *,
        workdir: str = "/workspace",
        timeout_seconds: float = 30.0,
    ) -> tuple[int, str, str]:
        del container_ref, workdir
        # Ensure caller used static dispatch script & helper strings without injecting req params into argv
        assert cmd[:3] == ["/bin/sh", "-c", _DISPATCH_SH]
        payload = stdin_data if isinstance(stdin_data, str) else stdin_data.decode("utf-8")
        if prefer_node:
            node_bin = shutil.which("node")
            assert node_bin is not None
            proc = subprocess.run(
                [node_bin, "-e", node_script],
                input=payload,
                text=True,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
        else:
            proc = subprocess.run(
                [sys.executable, "-c", py_script],
                input=payload,
                text=True,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
        return proc.returncode, proc.stdout, proc.stderr

    monkeypatch.setattr(app.state.sandbox_manager, "exec_container_with_stdin", _fake_exec)


def test_path_validation_and_language_hints() -> None:
    assert normalize_relative_workspace_path("", allow_root=True) == ""
    assert normalize_relative_workspace_path("src/app/page.tsx") == "src/app/page.tsx"
    assert normalize_relative_workspace_path("foo..bar.txt") == "foo..bar.txt"
    assert detect_language_hint("apps/web/src/page.tsx") == "typescript"
    assert detect_language_hint("Dockerfile.dev") == "dockerfile"
    assert detect_language_hint(".env.example") == "ini"

    for blocked in (
        "/etc/passwd",
        "../etc/shadow",
        "src/../../etc/passwd",
        ".git/config",
        "sub/.git/hooks/pre-commit",
        ".bb-meta/bash_history",
        ".branchbox/Dockerfile",
        ".branchbox_ready",
        "a\\b\\c",
        "bad\x00file.txt",
    ):
        with pytest.raises(Exception) as exc_info:
            normalize_relative_workspace_path(blocked, allow_root=False)
        assert getattr(exc_info.value, "status_code", 400) in {400, 403}


def test_workspace_files_api_security_crud_search_and_diff(
    isolated_app: Any,
    tmp_path: Path,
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
        )
    )
    bob_tc = TestClient(app)
    bob_csrf = asyncio.run(
        _seed_user_and_login(
            app,
            bob_tc,
            user_id="usr_bob",
            github_id=1002,
            username="bob",
        )
    )

    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)
    secret_outside = outside_dir / "host-secret.txt"
    secret_outside.write_text("TOP_SECRET_HOST_DATA\n", encoding="utf-8")

    # Seed realistic workspace files, protected/heavy dirs, binary file, oversized file, and symlinks
    (ws_dir / "src").mkdir()
    (ws_dir / "src" / "app.py").write_text("def greet():\n    return 'hello branchbox'\n", encoding="utf-8")
    (ws_dir / "src" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    (ws_dir / "README.md").write_text("# Demo App\n", encoding="utf-8")
    (ws_dir / ".gitignore").write_text("node_modules/\n", encoding="utf-8")

    # Internal & heavy dirs that must stay hidden and/or protected
    (ws_dir / ".bb-meta").mkdir()
    (ws_dir / ".bb-meta" / "bash_history").write_text("git push\n", encoding="utf-8")
    (ws_dir / ".branchbox").mkdir()
    (ws_dir / ".branchbox" / "entry.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (ws_dir / ".branchbox_ready").write_text("ok\n", encoding="utf-8")
    (ws_dir / "node_modules" / "pkg").mkdir(parents=True)
    (ws_dir / "node_modules" / "pkg" / "index.js").write_text("console.log('ignored')\n", encoding="utf-8")
    (ws_dir / ".next" / "cache").mkdir(parents=True)
    (ws_dir / ".next" / "cache" / "blob.txt").write_text("ignored next cache\n", encoding="utf-8")
    (ws_dir / "__pycache__").mkdir()
    (ws_dir / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"\x00\x01")
    (ws_dir / "big.txt").write_text("A" * (MAX_FILE_BYTES + 1024), encoding="utf-8")

    # Symlink escape targets (file symlink, dir symlink, broken symlink)
    (ws_dir / "escape.txt").symlink_to(secret_outside)
    (ws_dir / "escape_dir").symlink_to(outside_dir)
    (ws_dir / "broken_escape").symlink_to(outside_dir / "does-not-exist.txt")

    if shutil.which("git"):
        subprocess.run(["git", "-C", str(ws_dir), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws_dir), "config", "user.name", "Alice"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(ws_dir), "config", "user.email", "1001+alice@users.noreply.github.com"],
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "-C", str(ws_dir), "add", "src/app.py", "README.md", ".gitignore"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws_dir), "commit", "-m", "init"], check=True, capture_output=True)

    now = datetime.now(UTC)
    run_proj_id = "proj-ide-run"
    sleep_proj_id = "proj-ide-sleep"
    run_sess_id = "sess-ide-run"

    async def _seed_projects() -> None:
        async with app.state.db.session() as db_s:
            async with db_s.begin():
                db_s.add(
                    Project(
                        id=run_proj_id,
                        user_id="usr_alice",
                        name="IDE Demo",
                        slug="ide-demo-1",
                        source_type="git",
                        repo_url="https://github.com/octocat/Hello-World",
                        default_branch="main",
                        workspace_volume_name=f"branchbox-ws-{run_proj_id}",
                        workspace_status="running",
                        active_session_id=run_sess_id,
                        last_active_at=now,
                        created_at=now,
                    )
                )
                db_s.add(
                    Project(
                        id=sleep_proj_id,
                        user_id="usr_alice",
                        name="Sleeping App",
                        slug="sleeping-app-1",
                        source_type="upload",
                        repo_url="upload://local/sleeping-app",
                        default_branch="local",
                        workspace_volume_name=f"branchbox-ws-{sleep_proj_id}",
                        workspace_status="sleeping",
                        active_session_id=None,
                        last_active_at=now,
                        created_at=now,
                    )
                )
        sess = SandboxSession(
            session_id=run_sess_id,
            owner_id="usr_alice",
            persistent_project_id=run_proj_id,
            workspace_volume_name=f"branchbox-ws-{run_proj_id}",
            repo_url="https://github.com/octocat/Hello-World",
            owner="octocat",
            repo_name="Hello-World",
            base_branch="main",
            preview_url="http://ide.localtest.me",
            instances=[
                BranchInstance(
                    instance_id=f"{run_sess_id}-0",
                    branch_name="main",
                    branch_slug="main-ide",
                    status="running",
                    container_id="cid-ide-run-0",
                    network_name="branchbox-iso-ide",
                    preview_url="http://ide.localtest.me",
                    persistent_project_id=run_proj_id,
                    workspace_volume_name=f"branchbox-ws-{run_proj_id}",
                )
            ],
            status="running",
            created_at=now.isoformat(),
            expires_at=(now + timedelta(minutes=15)).isoformat(),
            updated_at=now.isoformat(),
        )
        await orchestrator._save_session(sess)

    asyncio.run(_seed_projects())
    _bind_local_helper(app, ws_dir, monkeypatch, prefer_node=False)

    # 1. Ownership & sleeping state enforcement
    assert bob_tc.get(f"/api/projects/{run_proj_id}/files/tree").status_code == 403
    assert bob_tc.put(
        f"/api/projects/{run_proj_id}/files/content",
        headers=_make_csrf_headers(bob_csrf),
        json={"path": "README.md", "content": "hacked"},
    ).status_code == 403
    assert bob_tc.get("/api/projects/proj-nonexistent/files/tree").status_code == 404
    assert alice_tc.get(f"/api/projects/{sleep_proj_id}/files/tree").status_code == 409

    # 2. Path traversal, symlink escape, and protected internal directory rejections
    for bad_path in (
        "../outside/host-secret.txt",
        "/etc/passwd",
        "/etc/shadow",
        "escape.txt",
        "escape_dir/host-secret.txt",
        "broken_escape",
        ".git/config",
        ".bb-meta/bash_history",
        ".branchbox/entry.sh",
        ".branchbox_ready",
    ):
        r_read = alice_tc.get(f"/api/projects/{run_proj_id}/files/content", params={"path": bad_path})
        assert r_read.status_code == 403, f"Expected 403 reading {bad_path}, got {r_read.status_code}"
        r_write = alice_tc.put(
            f"/api/projects/{run_proj_id}/files/content",
            headers=_make_csrf_headers(alice_csrf),
            json={"path": bad_path, "content": "owned"},
        )
        assert r_write.status_code == 403, f"Expected 403 writing {bad_path}, got {r_write.status_code}"
        r_del = alice_tc.delete(
            f"/api/projects/{run_proj_id}/files",
            headers=_make_csrf_headers(alice_csrf),
            params={"path": bad_path},
        )
        assert r_del.status_code == 403, f"Expected 403 deleting {bad_path}, got {r_del.status_code}"

    # Verify host secret outside workspace remained untouched
    assert secret_outside.read_text(encoding="utf-8") == "TOP_SECRET_HOST_DATA\n"
    assert not (outside_dir / "new-leak.txt").exists()
    assert alice_tc.post(
        f"/api/projects/{run_proj_id}/files/create",
        headers=_make_csrf_headers(alice_csrf),
        json={"path": "escape_dir/new-leak.txt", "type": "file", "content": "nope"},
    ).status_code == 403
    assert not (outside_dir / "new-leak.txt").exists()

    # 3. Tree listing hides internal/heavy dirs and symlink escapes while preserving dotfiles like .gitignore
    tree_resp = alice_tc.get(f"/api/projects/{run_proj_id}/files/tree", params={"depth": 2})
    assert tree_resp.status_code == 200
    tree = tree_resp.json()
    top_names = {entry["name"] for entry in tree["entries"]}
    assert {"src", ".gitignore", "README.md"}.issubset(top_names)
    for hidden_name in (".git", ".bb-meta", ".branchbox", ".branchbox_ready", "node_modules", ".next", "__pycache__", "escape.txt", "escape_dir", "broken_escape"):
        assert hidden_name not in top_names, f"Unexpected hidden entry in tree: {hidden_name}"

    # 4. Read UTF-8 text, binary detection, and >2 MB size limit rejection
    read_app = alice_tc.get(f"/api/projects/{run_proj_id}/files/content", params={"path": "src/app.py"})
    assert read_app.status_code == 200
    app_data = read_app.json()
    assert app_data["is_binary"] is False
    assert app_data["language_hint"] == "python"
    assert "hello branchbox" in app_data["content"]

    read_png = alice_tc.get(f"/api/projects/{run_proj_id}/files/content", params={"path": "src/logo.png"})
    assert read_png.status_code == 200
    assert read_png.json()["is_binary"] is True
    assert read_png.json()["content"] is None

    read_big = alice_tc.get(f"/api/projects/{run_proj_id}/files/content", params={"path": "big.txt"})
    assert read_big.status_code == 413

    too_big_write = alice_tc.put(
        f"/api/projects/{run_proj_id}/files/content",
        headers=_make_csrf_headers(alice_csrf),
        json={"path": "src/app.py", "content": "B" * (MAX_FILE_BYTES + 1)},
    )
    assert too_big_write.status_code == 413

    # 5. Atomic write with optimistic mtime check + Git diff against HEAD
    stale_write = alice_tc.put(
        f"/api/projects/{run_proj_id}/files/content",
        headers=_make_csrf_headers(alice_csrf),
        json={
            "path": "src/app.py",
            "content": "def greet():\n    return 'stale'\n",
            "expected_mtime_ms": 1.0,
        },
    )
    assert stale_write.status_code == 409

    good_write = alice_tc.put(
        f"/api/projects/{run_proj_id}/files/content",
        headers=_make_csrf_headers(alice_csrf),
        json={
            "path": "src/app.py",
            "content": "def greet():\n    return 'live hmr edit'\n",
            "expected_mtime_ms": app_data["mtime_ms"],
        },
    )
    assert good_write.status_code == 200
    assert "live hmr edit" in (ws_dir / "src" / "app.py").read_text(encoding="utf-8")

    if shutil.which("git"):
        diff_resp = alice_tc.get(f"/api/projects/{run_proj_id}/files/diff", params={"path": "src/app.py"})
        assert diff_resp.status_code == 200
        diff_json = diff_resp.json()
        assert diff_json["is_git_repo"] is True
        assert "hello branchbox" in diff_json["original_content"]
        assert "live hmr edit" in diff_json["modified_content"]
        assert "+    return 'live hmr edit'" in diff_json["diff"]

    # 6. Create, shell-metacharacter filename safety, rename, search, and delete
    weird_name = 'dir with spaces/file;rm -rf "quoted".ts'
    cr_resp = alice_tc.post(
        f"/api/projects/{run_proj_id}/files/create",
        headers=_make_csrf_headers(alice_csrf),
        json={"path": weird_name, "type": "file", "content": "export const token = 'SEARCH_HIT_123';\n"},
    )
    assert cr_resp.status_code == 201
    assert (ws_dir / "dir with spaces" / 'file;rm -rf "quoted".ts').is_file()

    # Duplicate create without overwrite fails 409
    assert alice_tc.post(
        f"/api/projects/{run_proj_id}/files/create",
        headers=_make_csrf_headers(alice_csrf),
        json={"path": weird_name, "type": "file"},
    ).status_code == 409

    # Search finds both filename & content matches and excludes node_modules / .bb-meta
    search_resp = alice_tc.get(f"/api/projects/{run_proj_id}/files/search", params={"q": "SEARCH_HIT_123"})
    assert search_resp.status_code == 200
    hits = search_resp.json()["matches"]
    assert any(h["path"] == weird_name and h["match_type"] == "content" and h["line_number"] == 1 for h in hits)

    search_ignored = alice_tc.get(f"/api/projects/{run_proj_id}/files/search", params={"q": "ignored next cache"})
    assert search_ignored.status_code == 200
    assert search_ignored.json()["matches"] == []

    # Rename weird filename safely and verify old path disappears
    renamed_path = "dir with spaces/renamed_file.ts"
    rn_resp = alice_tc.post(
        f"/api/projects/{run_proj_id}/files/rename",
        headers=_make_csrf_headers(alice_csrf),
        json={"old_path": weird_name, "new_path": renamed_path},
    )
    assert rn_resp.status_code == 200
    assert not (ws_dir / "dir with spaces" / 'file;rm -rf "quoted".ts').exists()
    assert (ws_dir / "dir with spaces" / "renamed_file.ts").is_file()

    # Delete directory refuses root and removes valid directory cleanly
    assert alice_tc.delete(
        f"/api/projects/{run_proj_id}/files",
        headers=_make_csrf_headers(alice_csrf),
        params={"path": "/"},
    ).status_code in {400, 403}

    del_resp = alice_tc.delete(
        f"/api/projects/{run_proj_id}/files",
        headers=_make_csrf_headers(alice_csrf),
        params={"path": "dir with spaces"},
    )
    assert del_resp.status_code == 200
    assert not (ws_dir / "dir with spaces").exists()

    # 7. Also verify Node.js helper parity when node is available
    if shutil.which("node"):
        _bind_local_helper(app, ws_dir, monkeypatch, prefer_node=True)
        node_tree = alice_tc.get(f"/api/projects/{run_proj_id}/files/tree")
        assert node_tree.status_code == 200
        assert alice_tc.get(f"/api/projects/{run_proj_id}/files/content", params={"path": "escape.txt"}).status_code == 403
        assert alice_tc.get(f"/api/projects/{run_proj_id}/files/content", params={"path": "broken_escape"}).status_code == 403
        assert alice_tc.get(f"/api/projects/{run_proj_id}/files/content", params={"path": "src/app.py"}).status_code == 200


def test_sandbox_manager_stdin_exec_demux_and_proxy_policy() -> None:
    stdout_payload = b'{"ok":true}'
    stderr_payload = b"warn"
    framed = (
        struct.pack(">B3xI", 1, len(stdout_payload))
        + stdout_payload
        + struct.pack(">B3xI", 2, len(stderr_payload))
        + stderr_payload
    )
    out_txt, err_txt = SandboxManager._decode_multiplexed_output(framed)
    assert out_txt == '{"ok":true}'
    assert err_txt == "warn"

    class _FakeSock:
        def __init__(self, reply: bytes) -> None:
            self.sent = bytearray()
            self.shutdown_called = False
            self._reply = reply
            self._offset = 0
            self._sock = self

        def settimeout(self, _timeout: float) -> None:
            return None

        def sendall(self, data: bytes) -> None:
            self.sent.extend(data)

        def shutdown(self, _how: int) -> None:
            self.shutdown_called = True

        def read(self, n: int) -> bytes:
            if self._offset >= len(self._reply):
                return b""
            chunk = self._reply[self._offset : self._offset + n]
            self._offset += len(chunk)
            return chunk

        def close(self) -> None:
            return None

    fake_sock = _FakeSock(framed)

    class _FakeApi:
        def __init__(self) -> None:
            self.created_cmd: list[str] = []

        def exec_create(self, **kwargs: Any) -> dict[str, str]:
            assert kwargs["stdin"] is True
            assert kwargs["tty"] is False
            self.created_cmd = kwargs["cmd"]
            return {"Id": "exec-123"}

        def exec_start(self, **_kwargs: Any) -> _FakeSock:
            return fake_sock

        def exec_inspect(self, _exec_id: str) -> dict[str, int]:
            return {"ExitCode": 0}

    class _FakeDocker:
        def __init__(self) -> None:
            self.api = _FakeApi()

    from app.config import Settings

    mgr = SandboxManager(settings=Settings(), docker_client=_FakeDocker())
    code, out_s, err_s = asyncio.run(
        mgr.exec_container_with_stdin("cid-test", ["/bin/sh", "-c", "cat"], '{"op":"tree"}')
    )
    assert code == 0
    assert out_s == '{"ok":true}'
    assert err_s == "warn"
    assert bytes(fake_sock.sent) == b'{"op":"tree"}'
    assert fake_sock.shutdown_called is True
