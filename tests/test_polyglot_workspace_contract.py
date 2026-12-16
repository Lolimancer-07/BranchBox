from __future__ import annotations

import asyncio
import io
import os
import tarfile
from pathlib import Path
from typing import Any

from app.config import Settings
from app.schemas import DetectedStack, ServiceSpec
from app.services.builder import prepare_polyglot_artifacts
from app.services.sandbox_manager import SandboxManager


def _polyglot_stack(*, use_workspace_copy: bool) -> DetectedStack:
    return DetectedStack(
        mode="polyglot_supervisor",
        has_python=True,
        needs_writable_workspace=use_workspace_copy,
        use_workspace_copy=use_workspace_copy,
        python_requirements_files=["requirements.txt"],
        services=[
            ServiceSpec(
                name="api",
                cmd="uvicorn main:app --host 0.0.0.0 --port 8000",
                cwd="/app/backend",
                port=8000,
                is_primary_web=True,
                kind="python_web",
            )
        ],
    )


def _prepare_polyglot(repo: Path, *, use_workspace_copy: bool) -> tuple[str, str]:
    repo.mkdir()
    (repo / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (repo / "backend").mkdir()
    (repo / "backend" / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    prepare_polyglot_artifacts(repo, _polyglot_stack(use_workspace_copy=use_workspace_copy))
    dockerfile = (repo / ".branchbox" / "Dockerfile").read_text(encoding="utf-8")
    supervisor = (repo / ".branchbox" / "branchbox.conf").read_text(encoding="utf-8")
    return dockerfile, supervisor


def test_polyglot_image_seeds_runtime_workspace_when_copy_is_enabled(tmp_path: Path) -> None:
    dockerfile, supervisor = _prepare_polyglot(tmp_path / "repo", use_workspace_copy=True)

    assert "ENV BRANCHBOX_WORKSPACE_COPY=1" in dockerfile
    assert "directory=/workspace/backend" in supervisor


def test_polyglot_image_keeps_app_path_without_workspace_copy(tmp_path: Path) -> None:
    dockerfile, supervisor = _prepare_polyglot(tmp_path / "repo", use_workspace_copy=False)

    assert "ENV BRANCHBOX_WORKSPACE_COPY=1" not in dockerfile
    assert "directory=/app/backend" in supervisor


class _ArchiveContainer:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def get_archive(self, path: str) -> tuple[Any, dict[str, Any]]:
        del path
        return iter([self._payload]), {}


class _ArchiveContainers:
    def __init__(self, container: _ArchiveContainer) -> None:
        self._container = container

    def get(self, ref: str) -> _ArchiveContainer:
        del ref
        return self._container


class _ArchiveDocker:
    def __init__(self, container: _ArchiveContainer) -> None:
        self.containers = _ArchiveContainers(container)


def _workspace_tar() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tf:
        entries: list[tuple[str, str, str]] = [
            ("workspace/backend/main.py", "file", "print('ok')\n"),
            ("workspace/data-ingestion/__init__.py", "file", ""),
            ("workspace/data_ingestion", "symlink", "data-ingestion"),
            ("workspace/nested/link", "symlink", "../data-ingestion"),
            ("workspace/escape", "symlink", "../../etc/passwd"),
            ("workspace/absolute", "symlink", "/etc/passwd"),
            ("workspace/.env", "file", "SECRET=1\n"),
            ("workspace/node_modules/pkg/index.js", "file", "ignored\n"),
        ]
        for name, kind, payload in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                data = payload.encode("utf-8")
                info.size = len(data)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(data))
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.mode = 0o777
                info.linkname = payload
                tf.addfile(info)
    return buffer.getvalue()


def test_workspace_export_preserves_only_contained_symlinks(tmp_path: Path) -> None:
    payload = _workspace_tar()
    manager = SandboxManager(
        settings=Settings(SANDBOX_BASE_DIR=tmp_path),
        docker_client=_ArchiveDocker(_ArchiveContainer(payload)),  # type: ignore[arg-type]
    )
    dest = tmp_path / "staging"

    asyncio.run(manager.export_container_workspace_archive("container-1", dest))

    assert (dest / "backend" / "main.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert (dest / "data_ingestion").is_symlink()
    assert os.readlink(dest / "data_ingestion") == "data-ingestion"
    assert (dest / "nested" / "link").is_symlink()
    assert os.readlink(dest / "nested" / "link") == "../data-ingestion"
    assert not os.path.lexists(dest / "escape")
    assert not os.path.lexists(dest / "absolute")
    assert not (dest / ".env").exists()
    assert not (dest / "node_modules").exists()
