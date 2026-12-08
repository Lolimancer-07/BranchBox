from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tempfile
import zipfile
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header

ZIP_MAGIC_PREFIX = b"PK\x03\x04"
STREAM_CHUNK_BYTES = 65536
MAX_FORM_TEXT_BYTES = 128 * 1024
MULTIPART_OVERHEAD_BYTES = 512 * 1024
_DRIVE_LETTER_RE = re.compile(r"^[A-Za-z]:")
_PROJECT_SLUG_INVALID_RE = re.compile(r"[^a-z0-9_-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")

_MANIFEST_FILENAMES: frozenset[str] = frozenset(
    {
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        "yarn.lock",
        "requirements.txt",
        "pyproject.toml",
        "poetry.lock",
        "pipfile",
        "pipfile.lock",
        "go.mod",
        "go.sum",
        "cargo.toml",
        "cargo.lock",
        "dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
        ".branchbox.yml",
        "branchbox.yml",
    }
)


class AsyncReadableUpload(Protocol):
    async def read(self, size: int = -1) -> bytes: ...


class UploadError(RuntimeError):
    """Base error for hardened archive intake & extraction."""

    status_code: int = 400


class UploadDisabledError(UploadError):
    """Raised when local folder/archive uploads are disabled by server config."""

    status_code = 422


class UploadTooLargeError(UploadError):
    """Raised when compressed bytes, uncompressed bytes, or file count exceeds policy caps."""

    status_code = 413


class InvalidArchiveError(UploadError):
    """Raised when an archive fails magic-byte, structural, traversal, or symlink checks."""

    status_code = 400


@dataclass(frozen=True)
class UploadExtractResult:
    dest_dir: Path
    file_count: int
    uncompressed_bytes: int
    flattened_root: str | None
    content_fingerprint: str
    lockfile_fingerprint: str


@dataclass(frozen=True)
class MultipartUploadResult:
    zip_path: Path
    compressed_bytes: int
    filename: str | None
    project_name: str | None
    overrides_json: str | None


def _is_manifest_relpath(rel_posix: str) -> bool:
    name = Path(rel_posix).name.lower()
    return name in _MANIFEST_FILENAMES


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(STREAM_CHUNK_BYTES):
            hasher.update(chunk)
    return hasher.hexdigest()


def compute_workspace_fingerprints(workspace_dir: Path) -> tuple[str, str]:
    """Compute deterministic content and lockfile SHA-256 fingerprints for an extracted workspace."""
    if not workspace_dir.is_dir():
        return ("", "")
    file_entries: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(workspace_dir):
        dirs.sort()
        files.sort()
        rel_root = Path(root).relative_to(workspace_dir)
        for fname in files:
            fpath = Path(root) / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            rel_posix = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
            file_entries.append((rel_posix, fpath))

    file_entries.sort(key=lambda item: item[0])
    content_hasher = hashlib.sha256()
    lock_hasher = hashlib.sha256()
    has_lock_manifest = False
    for rel_posix, fpath in file_entries:
        digest = _sha256_file(fpath)
        content_hasher.update(f"{rel_posix}\0{digest}\n".encode())
        if _is_manifest_relpath(rel_posix):
            has_lock_manifest = True
            lock_hasher.update(f"{rel_posix}\0{digest}\n".encode())
    content_fp = content_hasher.hexdigest()[:24]
    lock_fp = lock_hasher.hexdigest()[:24] if has_lock_manifest else content_fp
    return content_fp, lock_fp


def sanitize_project_name(raw_name: str | None, *, fallback: str = "local-project") -> str:
    """Normalize an uploaded project/archive name into a safe display & URL-friendly slug."""
    cleaned = (raw_name or "").strip()
    if cleaned.lower().endswith(".zip"):
        cleaned = cleaned[:-4]
    cleaned = cleaned.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    cleaned = _PROJECT_SLUG_INVALID_RE.sub("-", cleaned)
    cleaned = _MULTI_DASH_RE.sub("-", cleaned).strip("-_")
    if not cleaned:
        return fallback
    return cleaned[:48].rstrip("-_") or fallback


async def stream_upload_to_tempfile(
    upload: AsyncReadableUpload,
    *,
    staging_dir: Path,
    max_compressed_bytes: int,
) -> tuple[Path, int]:
    """Stream an upload to disk in 64 KB chunks with incremental size & ZIP magic verification."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix="bb-upload-", suffix=".zip", dir=str(staging_dir))
    tmp_path = Path(raw_tmp)
    total_bytes = 0
    header_buf = bytearray()
    header_verified = False

    try:
        with os.fdopen(fd, "wb") as fh:
            while True:
                chunk = await upload.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_compressed_bytes:
                    raise UploadTooLargeError(
                        f"Uploaded archive exceeds {max_compressed_bytes} byte compressed limit."
                    )
                if not header_verified:
                    need = 4 - len(header_buf)
                    header_buf.extend(chunk[:need])
                    if len(header_buf) >= 4:
                        if bytes(header_buf[:4]) != ZIP_MAGIC_PREFIX:
                            raise InvalidArchiveError(
                                "Uploaded file is not a valid ZIP archive (invalid magic bytes)."
                            )
                        header_verified = True
                fh.write(chunk)

        if total_bytes == 0:
            raise InvalidArchiveError("Uploaded archive is empty.")
        if not header_verified or bytes(header_buf[:4]) != ZIP_MAGIC_PREFIX:
            raise InvalidArchiveError(
                "Uploaded file is not a valid ZIP archive (invalid magic bytes)."
            )
        return tmp_path, total_bytes
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _decode_header_filename(raw_value: bytes | None) -> str | None:
    if not raw_value:
        return None
    decoded = raw_value.decode("utf-8", errors="replace").strip()
    return decoded or None


async def stream_multipart_upload_to_tempfile(
    *,
    content_type: str | None,
    content_length: str | None,
    body_stream: Callable[[], AsyncIterator[bytes]],
    staging_dir: Path,
    max_compressed_bytes: int,
) -> MultipartUploadResult:
    """Stream a multipart/form-data upload cleanly, verifying ZIP magic & size caps without buffering."""
    if not content_type:
        raise InvalidArchiveError("Expected multipart/form-data Content-Type header.")
    media_type, ct_params = parse_options_header(content_type.encode("latin-1"))
    boundary = ct_params.get(b"boundary")
    if media_type.lower() != b"multipart/form-data" or not boundary:
        raise InvalidArchiveError("Expected multipart/form-data upload with boundary.")

    if content_length:
        try:
            declared_len = int(content_length.strip())
        except ValueError:
            declared_len = -1
        if declared_len > max_compressed_bytes + MULTIPART_OVERHEAD_BYTES:
            raise UploadTooLargeError(
                f"Uploaded archive exceeds {max_compressed_bytes} byte compressed limit."
            )

    staging_dir.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix="bb-upload-", suffix=".zip", dir=str(staging_dir))
    tmp_path = Path(raw_tmp)

    header_field_buf = bytearray()
    header_value_buf = bytearray()
    part_headers: dict[bytes, bytes] = {}
    current_field_name: str | None = None
    current_filename: str | None = None
    archive_filename: str | None = None
    archive_seen = False
    archive_bytes = 0
    archive_header_buf = bytearray()
    archive_header_verified = False
    total_stream_bytes = 0
    total_text_bytes = 0
    max_stream_bytes = max_compressed_bytes + MULTIPART_OVERHEAD_BYTES
    text_parts: dict[str, bytearray] = {}

    tmp_fh = os.fdopen(fd, "wb")
    try:
        def _flush_header() -> None:
            if header_field_buf:
                part_headers[bytes(header_field_buf).strip().lower()] = bytes(header_value_buf).strip()
                header_field_buf.clear()
                header_value_buf.clear()

        def on_part_begin() -> None:
            nonlocal current_field_name, current_filename
            part_headers.clear()
            header_field_buf.clear()
            header_value_buf.clear()
            current_field_name = None
            current_filename = None

        def on_header_field(data: bytes, start: int, end: int) -> None:
            if len(header_field_buf) + (end - start) > 8192:
                raise InvalidArchiveError("Multipart part header name exceeds limit.")
            header_field_buf.extend(data[start:end])

        def on_header_value(data: bytes, start: int, end: int) -> None:
            if len(header_value_buf) + (end - start) > 8192:
                raise InvalidArchiveError("Multipart part header value exceeds limit.")
            header_value_buf.extend(data[start:end])

        def on_header_end() -> None:
            _flush_header()

        def on_headers_finished() -> None:
            nonlocal current_field_name, current_filename, archive_seen, archive_filename
            _flush_header()
            cd_raw = part_headers.get(b"content-disposition", b"")
            _, cd_params = parse_options_header(cd_raw)
            name_bytes = cd_params.get(b"name")
            current_field_name = name_bytes.decode("utf-8", errors="replace") if name_bytes else None
            current_filename = _decode_header_filename(cd_params.get(b"filename"))
            if current_field_name == "archive":
                if archive_seen:
                    raise InvalidArchiveError("Only one 'archive' file part is allowed per upload.")
                archive_seen = True
                archive_filename = current_filename

        def on_part_data(data: bytes, start: int, end: int) -> None:
            nonlocal archive_bytes, archive_header_verified, total_text_bytes
            chunk = data[start:end]
            if not chunk:
                return
            if current_field_name == "archive":
                archive_bytes += len(chunk)
                if archive_bytes > max_compressed_bytes:
                    raise UploadTooLargeError(
                        f"Uploaded archive exceeds {max_compressed_bytes} byte compressed limit."
                    )
                if not archive_header_verified:
                    need = 4 - len(archive_header_buf)
                    archive_header_buf.extend(chunk[:need])
                    if len(archive_header_buf) >= 4:
                        if bytes(archive_header_buf[:4]) != ZIP_MAGIC_PREFIX:
                            raise InvalidArchiveError(
                                "Uploaded file is not a valid ZIP archive (invalid magic bytes)."
                            )
                        archive_header_verified = True
                tmp_fh.write(chunk)
            elif current_field_name in {"project_name", "overrides_json"}:
                total_text_bytes += len(chunk)
                if total_text_bytes > MAX_FORM_TEXT_BYTES:
                    raise UploadTooLargeError("Multipart metadata fields exceed allowed limit.")
                buf = text_parts.setdefault(current_field_name, bytearray())
                buf.extend(chunk)

        def on_part_end() -> None:
            nonlocal current_field_name, current_filename
            current_field_name = None
            current_filename = None

        parser = MultipartParser(
            boundary,
            callbacks={
                "on_part_begin": on_part_begin,
                "on_header_field": on_header_field,
                "on_header_value": on_header_value,
                "on_header_end": on_header_end,
                "on_headers_finished": on_headers_finished,
                "on_part_data": on_part_data,
                "on_part_end": on_part_end,
            },
        )

        async for chunk in body_stream():
            if not chunk:
                continue
            total_stream_bytes += len(chunk)
            if total_stream_bytes > max_stream_bytes:
                raise UploadTooLargeError(
                    f"Uploaded request exceeds {max_compressed_bytes} byte compressed limit."
                )
            parser.write(chunk)
        parser.finalize()
        tmp_fh.close()

        if not archive_seen or archive_bytes == 0:
            raise InvalidArchiveError("Missing or empty 'archive' ZIP file in upload payload.")
        if not archive_header_verified or bytes(archive_header_buf[:4]) != ZIP_MAGIC_PREFIX:
            raise InvalidArchiveError(
                "Uploaded file is not a valid ZIP archive (invalid magic bytes)."
            )

        proj_raw = text_parts.get("project_name")
        ov_raw = text_parts.get("overrides_json")
        return MultipartUploadResult(
            zip_path=tmp_path,
            compressed_bytes=archive_bytes,
            filename=archive_filename,
            project_name=proj_raw.decode("utf-8", errors="replace").strip() if proj_raw is not None else None,
            overrides_json=ov_raw.decode("utf-8", errors="replace").strip() if ov_raw is not None else None,
        )
    except UploadError:
        tmp_fh.close()
        tmp_path.unlink(missing_ok=True)
        raise
    except MultipartParseError as exc:
        tmp_fh.close()
        tmp_path.unlink(missing_ok=True)
        raise InvalidArchiveError(f"Malformed multipart upload body: {exc}") from exc
    except Exception:
        tmp_fh.close()
        tmp_path.unlink(missing_ok=True)
        raise


def _is_macos_metadata(parts: list[str]) -> bool:
    if not parts:
        return True
    if parts[0] == "__MACOSX":
        return True
    if parts[-1] == ".DS_Store":
        return True
    return False


def _validate_and_normalize_entry(info: zipfile.ZipInfo) -> tuple[list[str], bool]:
    """Validate a single ZipInfo entry against encryption, symlinks, special files, and traversal."""
    if info.flag_bits & 0x1:
        raise InvalidArchiveError(
            f"Encrypted ZIP entries are not supported ('{info.filename}')."
        )

    unix_mode = (info.external_attr >> 16) & 0o170000
    if unix_mode != 0:
        if stat.S_ISLNK(unix_mode):
            raise InvalidArchiveError(
                f"Archive contains disallowed symlink entry '{info.filename}'."
            )
        if not (stat.S_ISREG(unix_mode) or stat.S_ISDIR(unix_mode)):
            raise InvalidArchiveError(
                f"Archive contains unsupported special file entry '{info.filename}'."
            )

    raw = info.filename
    if not raw or "\x00" in raw or "\\" in raw or _DRIVE_LETTER_RE.match(raw):
        raise InvalidArchiveError(
            f"Archive contains unsafe path '{info.filename}'."
        )
    if raw.startswith("/"):
        raise InvalidArchiveError(
            f"Archive contains disallowed absolute path '{info.filename}'."
        )

    stripped = raw.rstrip("/")
    raw_segments = stripped.split("/") if stripped else []
    if any(seg == ".." for seg in raw_segments):
        raise InvalidArchiveError(
            f"Archive contains path traversal segment '..' in '{info.filename}'."
        )

    parts = [seg for seg in raw_segments if seg not in {"", "."}]
    if not parts:
        return [], True
    if _is_macos_metadata(parts):
        return parts, True
    if info.is_dir():
        return parts, True
    return parts, False


def _assert_no_symlink_components(dest_root: Path, target_path: Path) -> None:
    rel = target_path.relative_to(dest_root)
    cur = dest_root
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise InvalidArchiveError(f"Extraction encountered symlink directory '{cur}'.")


def safe_extract_zip(
    zip_path: Path,
    dest_dir: Path,
    *,
    max_files: int = 5000,
    max_uncompressed_bytes: int = 200 * 1024 * 1024,
    delete_archive: bool = True,
) -> UploadExtractResult:
    """Safely validate and extract a ZIP archive into ``dest_dir`` with zip-slip/zip-bomb defenses."""
    created_dest = False
    try:
        if not zip_path.is_file():
            raise InvalidArchiveError("Uploaded archive file does not exist.")
        with zip_path.open("rb") as magic_fh:
            magic = magic_fh.read(4)
        if magic != ZIP_MAGIC_PREFIX:
            raise InvalidArchiveError("Uploaded file is not a valid ZIP archive (invalid magic bytes).")

        if dest_dir.exists():
            shutil.rmtree(dest_dir, ignore_errors=True)
        dest_dir.mkdir(parents=True, exist_ok=True)
        created_dest = True
        dest_root = dest_dir.resolve()

        content_hasher = hashlib.sha256()
        lock_hasher = hashlib.sha256()
        has_lock_manifest = False

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                validated: list[tuple[zipfile.ZipInfo, list[str]]] = []
                for info in zf.infolist():
                    parts, is_ignored = _validate_and_normalize_entry(info)
                    if not is_ignored:
                        validated.append((info, parts))

                if not validated:
                    raise InvalidArchiveError("Archive contains no extractable project files.")

                if len(validated) > max_files:
                    raise UploadTooLargeError(
                        f"Archive contains {len(validated)} files, exceeding the {max_files}-file limit."
                    )

                top_components = {parts[0] for _, parts in validated}
                flattened_root: str | None = None
                if len(top_components) == 1 and all(len(parts) >= 2 for _, parts in validated):
                    flattened_root = next(iter(top_components))

                # Detect post-flatten relative path collisions upfront.
                seen_relpaths: set[str] = set()
                planned: list[tuple[zipfile.ZipInfo, list[str], str]] = []
                for info, parts in validated:
                    final_parts = parts[1:] if flattened_root is not None else parts
                    rel_posix = "/".join(final_parts)
                    if not rel_posix or rel_posix in seen_relpaths:
                        raise InvalidArchiveError(
                            f"Duplicate or invalid normalized path '{rel_posix}' in archive."
                        )
                    seen_relpaths.add(rel_posix)
                    planned.append((info, final_parts, rel_posix))

                # Sort lexicographically for deterministic content/lockfile fingerprints.
                planned.sort(key=lambda item: item[2])

                total_uncompressed = 0
                for info, final_parts, rel_posix in planned:
                    target = (dest_root / Path(*final_parts)).resolve()
                    if not target.is_relative_to(dest_root) or target == dest_root:
                        raise InvalidArchiveError(
                            f"Archive entry escapes target workspace: '{info.filename}'."
                        )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    _assert_no_symlink_components(dest_root, target)
                    if target.is_symlink():
                        raise InvalidArchiveError(
                            f"Refusing to overwrite symlink '{target}' during extraction."
                        )

                    file_hasher = hashlib.sha256()
                    with zf.open(info, "r") as src_fh, target.open("wb") as out_fh:
                        while True:
                            chunk = src_fh.read(STREAM_CHUNK_BYTES)
                            if not chunk:
                                break
                            total_uncompressed += len(chunk)
                            if total_uncompressed > max_uncompressed_bytes:
                                raise UploadTooLargeError(
                                    f"Archive uncompressed content exceeds {max_uncompressed_bytes} byte limit."
                                )
                            file_hasher.update(chunk)
                            out_fh.write(chunk)

                    unix_perms = (info.external_attr >> 16) & 0o777
                    if unix_perms & 0o111:
                        os.chmod(target, 0o755)
                    else:
                        os.chmod(target, 0o644)

                    file_digest = file_hasher.hexdigest()
                    content_hasher.update(f"{rel_posix}\0{file_digest}\n".encode())
                    if _is_manifest_relpath(rel_posix):
                        has_lock_manifest = True
                        lock_hasher.update(f"{rel_posix}\0{file_digest}\n".encode())

                content_fp = content_hasher.hexdigest()[:24]
                lockfile_fp = lock_hasher.hexdigest()[:24] if has_lock_manifest else content_fp
                return UploadExtractResult(
                    dest_dir=dest_dir,
                    file_count=len(planned),
                    uncompressed_bytes=total_uncompressed,
                    flattened_root=flattened_root,
                    content_fingerprint=content_fp,
                    lockfile_fingerprint=lockfile_fp,
                )
        except (zipfile.BadZipFile, OSError, EOFError, ValueError) as exc:
            if isinstance(exc, UploadError):
                raise
            raise InvalidArchiveError(f"Corrupted or unreadable ZIP archive: {exc}") from exc
    except Exception:
        if created_dest and dest_dir.exists():
            shutil.rmtree(dest_dir, ignore_errors=True)
        raise
    finally:
        if delete_archive:
            zip_path.unlink(missing_ok=True)
