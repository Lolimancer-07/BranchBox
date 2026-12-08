from __future__ import annotations

import io
import stat
import zipfile
from pathlib import Path

import pytest

from app.config import Settings
from app.schemas import BranchInstance, SandboxSession
from app.services.upload_service import (
    InvalidArchiveError,
    UploadTooLargeError,
    _validate_and_normalize_entry,
    safe_extract_zip,
    sanitize_project_name,
    stream_upload_to_tempfile,
)


def _make_zip(
    path: Path,
    entries: list[tuple[str, bytes, int | None]],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
) -> Path:
    with zipfile.ZipFile(path, "w", compression=compression) as zf:
        for name, data, external_attr in entries:
            info = zipfile.ZipInfo(name)
            if external_attr is not None:
                info.external_attr = external_attr
            zf.writestr(info, data, compress_type=compression)
    return path


class _FakeUpload:
    def __init__(self, data: bytes, chunk_size: int = 8192) -> None:
        self._buf = io.BytesIO(data)
        self._chunk_size = chunk_size

    async def read(self, size: int = -1) -> bytes:
        n = self._chunk_size if size <= 0 else min(size, self._chunk_size)
        return self._buf.read(n)


def test_safe_extract_zip_flattens_wrapper_and_ignores_macos_metadata(tmp_path: Path) -> None:
    archive = tmp_path / "my-app.zip"
    _make_zip(
        archive,
        [
            ("my-app/", b"", None),
            ("my-app/package.json", b'{"name":"demo","scripts":{"dev":"next dev"}}\n', None),
            ("my-app/src/index.ts", b"console.log('hi');\n", None),
            ("my-app/scripts/run.sh", b"#!/bin/sh\necho ok\n", (0o100755 << 16)),
            ("__MACOSX/._package.json", b"appledouble", None),
            ("my-app/.DS_Store", b"junk", None),
        ],
    )
    dest = tmp_path / "workspace"
    result = safe_extract_zip(archive, dest)

    assert not archive.exists()  # temp archive deleted in finally
    assert result.flattened_root == "my-app"
    assert result.file_count == 3
    assert (dest / "package.json").is_file()
    assert (dest / "src" / "index.ts").read_text(encoding="utf-8") == "console.log('hi');\n"
    assert not (dest / "my-app").exists()
    assert not (dest / "__MACOSX").exists()
    assert not (dest / ".DS_Store").exists()
    assert len(result.content_fingerprint) == 24
    assert len(result.lockfile_fingerprint) == 24

    # Updating a source file preserves lockfile_fingerprint while changing content_fingerprint
    archive2 = tmp_path / "my-app-v2.zip"
    _make_zip(
        archive2,
        [
            ("my-app/package.json", b'{"name":"demo","scripts":{"dev":"next dev"}}\n', None),
            ("my-app/src/index.ts", b"console.log('updated');\n", None),
        ],
    )
    dest2 = tmp_path / "workspace2"
    result2 = safe_extract_zip(archive2, dest2)
    assert result2.lockfile_fingerprint == result.lockfile_fingerprint
    assert result2.content_fingerprint != result.content_fingerprint


def test_safe_extract_zip_does_not_flatten_multi_top_dirs_or_root_files(tmp_path: Path) -> None:
    archive = tmp_path / "monorepo.zip"
    _make_zip(
        archive,
        [
            ("apps/web/package.json", b'{"name":"web"}\n', None),
            ("services/api/main.py", b"print('api')\n", None),
            ("README.md", b"# Root\n", None),
        ],
    )
    dest = tmp_path / "ws"
    res = safe_extract_zip(archive, dest)
    assert res.flattened_root is None
    assert (dest / "apps" / "web" / "package.json").is_file()
    assert (dest / "services" / "api" / "main.py").is_file()
    assert (dest / "README.md").is_file()


@pytest.mark.parametrize(
    "evil_name",
    [
        "../../etc/passwd",
        "/etc/passwd",
        "a/../../outside.txt",
        r"C:\evil.txt",
        r"nested\sub\file.txt",
    ],
)
def test_safe_extract_zip_rejects_zip_slip_traversal_variants(tmp_path: Path, evil_name: str) -> None:
    archive = tmp_path / "evil.zip"
    _make_zip(archive, [(evil_name, b"pwn", None)])
    dest = tmp_path / "dest"

    with pytest.raises(InvalidArchiveError):
        safe_extract_zip(archive, dest)

    assert not dest.exists()
    assert not archive.exists()
    assert not (tmp_path / "etc").exists()
    assert not (tmp_path / "outside.txt").exists()


def test_validate_and_normalize_entry_rejects_null_byte() -> None:
    info = zipfile.ZipInfo("safe.txt")
    info.filename = "bad\x00name.txt"
    with pytest.raises(InvalidArchiveError, match="unsafe path"):
        _validate_and_normalize_entry(info)


def test_safe_extract_zip_rejects_symlinks_and_special_files(tmp_path: Path) -> None:
    symlink_zip = tmp_path / "symlink.zip"
    _make_zip(symlink_zip, [("leak.txt", b"/etc/passwd", (stat.S_IFLNK | 0o777) << 16)])
    dest1 = tmp_path / "dest1"
    with pytest.raises(InvalidArchiveError, match="symlink"):
        safe_extract_zip(symlink_zip, dest1)
    assert not dest1.exists()
    assert not symlink_zip.exists()

    fifo_zip = tmp_path / "fifo.zip"
    _make_zip(fifo_zip, [("pipe", b"", (stat.S_IFIFO | 0o600) << 16)])
    dest2 = tmp_path / "dest2"
    with pytest.raises(InvalidArchiveError, match="special file"):
        safe_extract_zip(fifo_zip, dest2)
    assert not dest2.exists()
    assert not fifo_zip.exists()


def test_safe_extract_zip_rejects_encrypted_entries(tmp_path: Path) -> None:
    enc_zip = tmp_path / "encrypted.zip"
    _make_zip(enc_zip, [("secret.txt", b"encrypted", None)])
    # Mark bit 0 (encrypted) in both local file header (+6) and central directory (+8)
    raw = bytearray(enc_zip.read_bytes())
    lfh = raw.index(b"PK\x03\x04")
    cdh = raw.index(b"PK\x01\x02")
    raw[lfh + 6] |= 0x01
    raw[cdh + 8] |= 0x01
    enc_zip.write_bytes(bytes(raw))

    dest = tmp_path / "dest-enc"
    with pytest.raises(InvalidArchiveError, match="Encrypted"):
        safe_extract_zip(enc_zip, dest)
    assert not dest.exists()
    assert not enc_zip.exists()


def test_safe_extract_zip_enforces_uncompressed_zip_bomb_and_file_count_caps(tmp_path: Path) -> None:
    # Small highly-compressed payload (~1 KB on disk) that expands past 50 KB cap -> rejected by actual bytes written
    bomb_zip = tmp_path / "bomb.zip"
    _make_zip(bomb_zip, [("big.txt", b"A" * 60_000, None)], compression=zipfile.ZIP_DEFLATED)
    assert bomb_zip.stat().st_size < 5_000
    dest_bomb = tmp_path / "dest-bomb"
    with pytest.raises(UploadTooLargeError, match="uncompressed"):
        safe_extract_zip(bomb_zip, dest_bomb, max_uncompressed_bytes=50_000)
    assert not dest_bomb.exists()
    assert not bomb_zip.exists()

    # Max file count cap enforced
    many_zip = tmp_path / "many.zip"
    _make_zip(many_zip, [(f"f_{i}.txt", b"x", None) for i in range(6)])
    dest_many = tmp_path / "dest-many"
    with pytest.raises(UploadTooLargeError, match="5-file limit"):
        safe_extract_zip(many_zip, dest_many, max_files=5)
    assert not dest_many.exists()
    assert not many_zip.exists()


def test_safe_extract_zip_rejects_non_zip_corrupt_and_empty_archives(tmp_path: Path) -> None:
    not_zip = tmp_path / "fake.zip"
    not_zip.write_bytes(b"#!/bin/sh\nrm -rf /\n")
    dest = tmp_path / "dest"
    with pytest.raises(InvalidArchiveError, match="magic bytes"):
        safe_extract_zip(not_zip, dest)
    assert not dest.exists()
    assert not not_zip.exists()

    corrupt_zip = tmp_path / "corrupt.zip"
    corrupt_zip.write_bytes(b"PK\x03\x04broken-zip-payload")
    with pytest.raises(InvalidArchiveError):
        safe_extract_zip(corrupt_zip, dest)
    assert not dest.exists()
    assert not corrupt_zip.exists()

    empty_zip = tmp_path / "empty.zip"
    _make_zip(empty_zip, [("__MACOSX/._only", b"junk", None)])
    with pytest.raises(InvalidArchiveError, match="no extractable"):
        safe_extract_zip(empty_zip, dest)
    assert not dest.exists()
    assert not empty_zip.exists()


@pytest.mark.asyncio
async def test_stream_upload_to_tempfile_enforces_size_and_magic_and_cleans_up(tmp_path: Path) -> None:
    staging = tmp_path / ".uploads"

    # Valid upload streams cleanly
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("app/index.html", b"<h1>Hello</h1>")
    tmp_zip, nbytes = await stream_upload_to_tempfile(
        _FakeUpload(buf.getvalue(), chunk_size=32),
        staging_dir=staging,
        max_compressed_bytes=1024 * 1024,
    )
    assert tmp_zip.is_file()
    assert nbytes == len(buf.getvalue())
    tmp_zip.unlink()

    # Oversized upload aborts & cleans temp file
    with pytest.raises(UploadTooLargeError):
        await stream_upload_to_tempfile(
            _FakeUpload(buf.getvalue(), chunk_size=16),
            staging_dir=staging,
            max_compressed_bytes=40,
        )
    assert list(staging.glob("bb-upload-*")) == []

    # Invalid magic bytes rejected cleanly with cleanup
    with pytest.raises(InvalidArchiveError, match="magic bytes"):
        await stream_upload_to_tempfile(
            _FakeUpload(b"NOT_A_ZIP_PAYLOAD", chunk_size=8),
            staging_dir=staging,
            max_compressed_bytes=1024,
        )
    assert list(staging.glob("bb-upload-*")) == []


def test_upload_config_and_schema_defaults() -> None:
    s = Settings()
    assert s.upload_enabled is True
    assert s.max_upload_compressed_bytes == 50 * 1024 * 1024
    assert s.max_upload_uncompressed_bytes == 200 * 1024 * 1024
    assert s.max_upload_files == 5000

    assert sanitize_project_name("My Cool App!.zip") == "my-cool-app"
    assert sanitize_project_name("../../../etc.zip") == "etc"
    assert sanitize_project_name("") == "local-project"

    inst = BranchInstance(
        instance_id="sess1-0",
        branch_name="main",
        branch_slug="main--app-sess1",
        network_name="net",
        preview_url="http://main--app-sess1.localtest.me",
    )
    assert inst.source_type == "git"
    sess = SandboxSession(
        session_id="sess1",
        repo_url="https://github.com/octocat/Hello-World",
        owner="octocat",
        repo_name="Hello-World",
        base_branch="main",
        preview_url="http://main--hello-sess1.localtest.me",
        instances=[inst],
        created_at="2026-01-01T00:00:00Z",
        expires_at="2026-01-01T00:15:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    assert sess.source_type == "git"
