from __future__ import annotations

import json
import logging
import posixpath
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, status

from app.schemas import (
    WorkspaceDiffResponse,
    WorkspaceFileContentResponse,
    WorkspaceFileCreateResponse,
    WorkspaceFileDeleteResponse,
    WorkspaceFileEntry,
    WorkspaceFileRenameResponse,
    WorkspaceFileWriteResponse,
    WorkspaceSearchMatch,
    WorkspaceSearchResponse,
    WorkspaceTreeResponse,
)
from app.services.auth_service import AuthPrincipal

if TYPE_CHECKING:
    from app.services.project_service import ProjectService
    from app.services.sandbox_manager import SandboxManager
    from app.services.session_orchestrator import SessionOrchestrator

logger = logging.getLogger("branchbox.workspace_files")

WORKSPACE_ROOT = "/workspace"
MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap for editor read/write/search
MAX_TREE_ENTRIES = 2000
PROTECTED_DIRS = frozenset({".git", ".bb-meta", ".branchbox"})
PROTECTED_ROOT_FILES = frozenset({".branchbox_ready"})
HIDDEN_HEAVY_DIRS = frozenset(
    {
        "node_modules",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        "build",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)

_EXT_TO_LANGUAGE: dict[str, str] = {
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".py": "python",
    ".pyi": "python",
    ".json": "json",
    ".jsonc": "json",
    ".css": "css",
    ".scss": "scss",
    ".less": "less",
    ".html": "html",
    ".htm": "html",
    ".md": "markdown",
    ".mdx": "markdown",
    ".sh": "shell",
    ".bash": "shell",
    ".zsh": "shell",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".toml": "toml",
    ".sql": "sql",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".xml": "xml",
    ".svg": "xml",
    ".env": "ini",
    ".ini": "ini",
    ".conf": "ini",
    ".txt": "plaintext",
}


def detect_language_hint(rel_path: str) -> str:
    clean = (rel_path or "").strip()
    name = posixpath.basename(clean).lower()
    if name == "dockerfile" or name.startswith("dockerfile."):
        return "dockerfile"
    if name in {"makefile", "gnumakefile"}:
        return "makefile"
    if name.startswith(".env"):
        return "ini"
    suffix = Path(name).suffix.lower()
    return _EXT_TO_LANGUAGE.get(suffix, "plaintext")


def normalize_relative_workspace_path(raw_path: str | None, *, allow_root: bool = False) -> str:
    """Validate and normalize a client-supplied path relative to /workspace."""
    if raw_path is None:
        if allow_root:
            return ""
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path is required.")

    if "\x00" in raw_path or "\n" in raw_path or "\r" in raw_path:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path contains invalid control characters.")

    if "\\" in raw_path:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Backslashes are not permitted in workspace paths.")

    if raw_path.startswith("/"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Absolute paths outside /workspace are forbidden.",
        )

    stripped = raw_path.strip("/")
    if not stripped or stripped == ".":
        if allow_root:
            return ""
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A non-root workspace path is required.")

    parts: list[str] = []
    for seg in stripped.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Path traversal ('..') outside /workspace is forbidden.",
            )
        if seg in PROTECTED_DIRS:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access to protected internal directory '{seg}' is forbidden.",
            )
        parts.append(seg)

    if not parts:
        if allow_root:
            return ""
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A non-root workspace path is required.")

    if len(parts) == 1 and parts[0] in PROTECTED_ROOT_FILES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access to protected internal file '{parts[0]}' is forbidden.",
        )

    return "/".join(parts)


_PY_HELPER = r'''
import json, os, shutil, subprocess, sys, tempfile

WS_ROOT = "/workspace"
WS_REAL = os.path.realpath(WS_ROOT)
MAX_BYTES = 2 * 1024 * 1024
MAX_TREE = 2000
PROTECTED_DIRS = {".git", ".bb-meta", ".branchbox"}
PROTECTED_ROOT = {".branchbox_ready"}
SKIP_DIRS = PROTECTED_DIRS | {
    "node_modules", ".next", ".nuxt", ".svelte-kit", ".turbo",
    "__pycache__", ".venv", "venv", "dist", "build",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
}


class HelperError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def is_inside(real_p):
    return real_p == WS_REAL or real_p.startswith(WS_REAL + os.sep)


def validate_rel(raw_path, allow_root=False):
    if raw_path is None:
        if allow_root:
            return []
        raise HelperError("BAD_REQUEST", "Path is required.")
    if not isinstance(raw_path, str):
        raise HelperError("BAD_REQUEST", "Path must be a string.")
    if "\x00" in raw_path or "\n" in raw_path or "\r" in raw_path:
        raise HelperError("BAD_REQUEST", "Invalid characters in path.")
    if "\\" in raw_path or raw_path.startswith("/"):
        raise HelperError("FORBIDDEN", "Path escapes /workspace.")
    parts = [s for s in raw_path.strip("/").split("/") if s and s != "."]
    for seg in parts:
        if seg == "..":
            raise HelperError("FORBIDDEN", "Path traversal is forbidden.")
        if seg in PROTECTED_DIRS:
            raise HelperError("FORBIDDEN", f"Protected directory '{seg}' cannot be accessed.")
    if len(parts) == 1 and parts[0] in PROTECTED_ROOT:
        raise HelperError("FORBIDDEN", f"Protected file '{parts[0]}' cannot be accessed.")
    if not parts and not allow_root:
        raise HelperError("BAD_REQUEST", "Root /workspace cannot be targeted by this operation.")
    return parts


def check_ancestors_confined(parts):
    cur = WS_REAL
    if not is_inside(os.path.realpath(cur)):
        raise HelperError("FORBIDDEN", "Workspace root unavailable.")
    for seg in parts[:-1]:
        cur = os.path.join(cur, seg)
        if os.path.lexists(cur):
            real_cur = os.path.realpath(cur)
            if not is_inside(real_cur):
                raise HelperError("FORBIDDEN", "Path symlink escapes /workspace.")
    full = os.path.join(WS_REAL, *parts) if parts else WS_REAL
    if os.path.lexists(full):
        real_full = os.path.realpath(full)
        if not is_inside(real_full):
            raise HelperError("FORBIDDEN", "Target symlink resolves outside /workspace.")
    return full


def atomic_write_bytes(target_path, data_bytes, mode=None):
    parent = os.path.dirname(target_path)
    fd, tmp_name = tempfile.mkstemp(prefix=".bb-edit-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        else:
            os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def git_status_map():
    res_map = {}
    if not os.path.isdir(os.path.join(WS_REAL, ".git")):
        return res_map
    try:
        proc = subprocess.run(
            ["git", "-C", WS_REAL, "status", "--porcelain=v1", "-z"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return res_map
        tokens = proc.stdout.split(b"\x00")
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if not tok:
                i += 1
                continue
            dec = tok.decode("utf-8", errors="replace")
            if len(dec) >= 4:
                xy = dec[:2].strip() or dec[:2]
                rel = dec[3:]
                if rel and (dec[0] in ("R", "C") or dec[1] in ("R", "C")):
                    i += 1
                if rel:
                    res_map[rel] = xy
            i += 1
    except Exception:
        pass
    return res_map


def handle_tree(req):
    parts = validate_rel(req.get("path", ""), allow_root=True)
    target = check_ancestors_confined(parts)
    if not os.path.exists(target):
        raise HelperError("NOT_FOUND", "Directory not found.")
    if not os.path.isdir(target):
        raise HelperError("BAD_REQUEST", "Target path is not a directory.")
    depth = max(1, min(5, int(req.get("depth", 2))))
    statuses = git_status_map()
    counter = [0]
    truncated = [False]

    def walk(dir_abs, rel_prefix, cur_depth):
        if counter[0] >= MAX_TREE:
            truncated[0] = True
            return []
        try:
            it = list(os.scandir(dir_abs))
        except OSError:
            return []
        dirs = []
        files = []
        for ent in it:
            name = ent.name
            if ent.is_symlink():
                try:
                    if not is_inside(os.path.realpath(ent.path)):
                        continue
                except OSError:
                    continue
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            try:
                is_dir = ent.is_dir(follow_symlinks=True)
            except OSError:
                continue
            if is_dir:
                if name in SKIP_DIRS:
                    continue
                dirs.append((name, rel, ent.path))
            else:
                if (not rel_prefix and name in PROTECTED_ROOT) or name.startswith(".bb-edit-"):
                    continue
                files.append((name, rel, ent.path))

        dirs.sort(key=lambda x: (x[0].lower(), x[0]))
        files.sort(key=lambda x: (x[0].lower(), x[0]))
        out = []

        for name, rel, full_p in dirs:
            if counter[0] >= MAX_TREE:
                truncated[0] = True
                break
            counter[0] += 1
            children = None
            has_children = False
            if cur_depth < depth:
                children = walk(full_p, rel, cur_depth + 1)
                has_children = len(children) > 0
            else:
                try:
                    with os.scandir(full_p) as sub:
                        for s in sub:
                            if not s.name:
                                continue
                            if s.is_dir(follow_symlinks=False) and s.name in SKIP_DIRS:
                                continue
                            if not rel and s.name in PROTECTED_ROOT:
                                continue
                            has_children = True
                            break
                except OSError:
                    has_children = False
            out.append({
                "name": name,
                "path": rel,
                "type": "dir",
                "git_status": statuses.get(rel),
                "has_children": has_children,
                "children": children,
            })

        for name, rel, full_p in files:
            if counter[0] >= MAX_TREE:
                truncated[0] = True
                break
            counter[0] += 1
            try:
                st = os.stat(full_p)
                sz = int(st.st_size)
                mt = round(st.st_mtime * 1000.0, 3)
            except OSError:
                sz = 0
                mt = 0.0
            out.append({
                "name": name,
                "path": rel,
                "type": "file",
                "size": sz,
                "mtime_ms": mt,
                "git_status": statuses.get(rel),
                "has_children": False,
                "children": None,
            })
        return out

    base_rel = "/".join(parts)
    entries = walk(target, base_rel, 1)
    return {"ok": True, "root_path": base_rel, "entries": entries, "truncated": truncated[0]}


def handle_read(req):
    parts = validate_rel(req.get("path"), allow_root=False)
    target = check_ancestors_confined(parts)
    if not os.path.lexists(target):
        raise HelperError("NOT_FOUND", "File not found.")
    if os.path.isdir(target):
        raise HelperError("BAD_REQUEST", "Cannot read a directory.")
    st = os.stat(target)
    if st.st_size > MAX_BYTES:
        raise HelperError("TOO_LARGE", "File exceeds the 2 MB editor limit.")
    with open(target, "rb") as fh:
        raw = fh.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise HelperError("TOO_LARGE", "File exceeds the 2 MB editor limit.")
    mtime_ms = round(st.st_mtime * 1000.0, 3)
    if b"\x00" in raw:
        return {"ok": True, "path": "/".join(parts), "content": None, "size": st.st_size, "mtime_ms": mtime_ms, "is_binary": True}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"ok": True, "path": "/".join(parts), "content": None, "size": st.st_size, "mtime_ms": mtime_ms, "is_binary": True}
    return {"ok": True, "path": "/".join(parts), "content": text, "size": st.st_size, "mtime_ms": mtime_ms, "is_binary": False}


def handle_write(req):
    parts = validate_rel(req.get("path"), allow_root=False)
    content = req.get("content")
    if not isinstance(content, str):
        raise HelperError("BAD_REQUEST", "File content must be a string.")
    data = content.encode("utf-8")
    if len(data) > MAX_BYTES:
        raise HelperError("TOO_LARGE", "File exceeds the 2 MB editor limit.")
    target = check_ancestors_confined(parts)
    expected_mtime = req.get("expected_mtime_ms")
    mode = None
    if os.path.lexists(target):
        if os.path.isdir(target):
            raise HelperError("BAD_REQUEST", "Cannot overwrite a directory with file content.")
        st = os.stat(target)
        mode = st.st_mode & 0o777
        cur_mtime = round(st.st_mtime * 1000.0, 3)
        if expected_mtime is not None and abs(cur_mtime - float(expected_mtime)) > 1.5:
            raise HelperError("CONFLICT", "File was modified externally since it was last read.")
    elif expected_mtime is not None:
        raise HelperError("CONFLICT", "File no longer exists on disk.")

    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    if not is_inside(os.path.realpath(parent)):
        raise HelperError("FORBIDDEN", "Parent resolves outside /workspace.")
    atomic_write_bytes(target, data, mode=mode)
    new_st = os.stat(target)
    return {
        "ok": True,
        "path": "/".join(parts),
        "size": int(new_st.st_size),
        "mtime_ms": round(new_st.st_mtime * 1000.0, 3),
    }


def handle_create(req):
    parts = validate_rel(req.get("path"), allow_root=False)
    entry_type = req.get("type", "file")
    if entry_type not in ("file", "dir"):
        raise HelperError("BAD_REQUEST", "Entry type must be 'file' or 'dir'.")
    content = req.get("content", "")
    if not isinstance(content, str):
        raise HelperError("BAD_REQUEST", "Initial content must be a string.")
    data = content.encode("utf-8")
    if len(data) > MAX_BYTES:
        raise HelperError("TOO_LARGE", "File exceeds the 2 MB editor limit.")
    overwrite = bool(req.get("overwrite", False))
    target = check_ancestors_confined(parts)
    if os.path.lexists(target) and not overwrite:
        raise HelperError("CONFLICT", "Target path already exists.")
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    if not is_inside(os.path.realpath(parent)):
        raise HelperError("FORBIDDEN", "Parent resolves outside /workspace.")
    if entry_type == "dir":
        if os.path.lexists(target) and not os.path.isdir(target):
            raise HelperError("CONFLICT", "A file already exists at that path.")
        os.makedirs(target, exist_ok=True)
        return {"ok": True, "path": "/".join(parts), "type": "dir", "size": 0, "mtime_ms": None}
    if os.path.lexists(target) and os.path.isdir(target):
        raise HelperError("CONFLICT", "A directory already exists at that path.")
    atomic_write_bytes(target, data)
    st = os.stat(target)
    return {
        "ok": True,
        "path": "/".join(parts),
        "type": "file",
        "size": int(st.st_size),
        "mtime_ms": round(st.st_mtime * 1000.0, 3),
    }


def handle_rename(req):
    old_parts = validate_rel(req.get("old_path"), allow_root=False)
    new_parts = validate_rel(req.get("new_path"), allow_root=False)
    old_target = check_ancestors_confined(old_parts)
    new_target = check_ancestors_confined(new_parts)
    if not os.path.lexists(old_target):
        raise HelperError("NOT_FOUND", "Source path not found.")
    if os.path.lexists(new_target):
        raise HelperError("CONFLICT", "Destination path already exists.")
    old_real = os.path.realpath(old_target)
    new_parent_real = os.path.realpath(os.path.dirname(new_target)) if os.path.exists(os.path.dirname(new_target)) else None
    if os.path.isdir(old_target):
        cand_norm = os.path.normpath(new_target)
        if cand_norm == old_real or cand_norm.startswith(old_real + os.sep):
            raise HelperError("BAD_REQUEST", "Cannot move a directory inside itself.")
    os.makedirs(os.path.dirname(new_target), exist_ok=True)
    if new_parent_real is None and not is_inside(os.path.realpath(os.path.dirname(new_target))):
        raise HelperError("FORBIDDEN", "Destination resolves outside /workspace.")
    entry_type = "dir" if os.path.isdir(old_target) else "file"
    os.rename(old_target, new_target)
    return {"ok": True, "old_path": "/".join(old_parts), "new_path": "/".join(new_parts), "type": entry_type}


def handle_delete(req):
    parts = validate_rel(req.get("path"), allow_root=False)
    target = check_ancestors_confined(parts)
    if not os.path.lexists(target):
        raise HelperError("NOT_FOUND", "Target path not found.")
    if os.path.islink(target) or not os.path.isdir(target):
        os.unlink(target)
    else:
        shutil.rmtree(target)
    return {"ok": True, "path": "/".join(parts), "deleted": True}


def handle_search(req):
    query = req.get("query") or ""
    if not isinstance(query, str) or not query.strip():
        raise HelperError("BAD_REQUEST", "Search query is required.")
    max_results = max(1, min(200, int(req.get("max_results", 100))))
    q_low = query.lower()
    matches = []
    truncated = False

    for cur_root, dirnames, filenames in os.walk(WS_REAL, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not os.path.islink(os.path.join(cur_root, d))
        )
        rel_dir = os.path.relpath(cur_root, WS_REAL)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        for fname in sorted(filenames):
            if (not rel_dir and fname in PROTECTED_ROOT) or fname.startswith(".bb-edit-"):
                continue
            fpath = os.path.join(cur_root, fname)
            if os.path.islink(fpath):
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            if q_low in rel.lower():
                matches.append({"path": rel, "line_number": None, "line_text": rel, "match_type": "filename"})
                if len(matches) >= max_results:
                    truncated = True
                    return {"ok": True, "query": query, "matches": matches, "truncated": truncated}

    rg_bin = shutil.which("rg")
    if rg_bin:
        cmd = [
            rg_bin, "--json", "-i", "-F", "--max-filesize", "2M",
            "--no-messages", "--hidden",
        ]
        for d in sorted(SKIP_DIRS):
            cmd.extend(["-g", f"!{d}/**", "-g", f"!{d}"])
        cmd.extend(["-g", "!.branchbox_ready", "-g", "!.bb-edit-*", "--", query, "."])
        proc = subprocess.run(cmd, cwd=WS_REAL, capture_output=True, text=True, timeout=10, check=False)
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("type") != "match":
                continue
            data = ev.get("data") or {}
            p_raw = ((data.get("path") or {}).get("text") or "").removeprefix("./")
            if not p_raw or p_raw in PROTECTED_ROOT:
                continue
            line_num = data.get("line_number")
            line_txt = ((data.get("lines") or {}).get("text") or "").rstrip("\r\n")
            matches.append({
                "path": p_raw,
                "line_number": int(line_num) if line_num else 1,
                "line_text": line_txt[:400],
                "match_type": "content",
            })
            if len(matches) >= max_results:
                truncated = True
                break
        return {"ok": True, "query": query, "matches": matches, "truncated": truncated}

    for cur_root, dirnames, filenames in os.walk(WS_REAL, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not os.path.islink(os.path.join(cur_root, d))
        )
        rel_dir = os.path.relpath(cur_root, WS_REAL)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        for fname in sorted(filenames):
            if (not rel_dir and fname in PROTECTED_ROOT) or fname.startswith(".bb-edit-"):
                continue
            fpath = os.path.join(cur_root, fname)
            if os.path.islink(fpath):
                continue
            try:
                st = os.stat(fpath)
                if st.st_size > MAX_BYTES:
                    continue
                with open(fpath, "rb") as fh:
                    raw = fh.read()
                if b"\x00" in raw:
                    continue
                text = raw.decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            for idx, ln in enumerate(text.splitlines(), start=1):
                if q_low in ln.lower():
                    matches.append({
                        "path": rel,
                        "line_number": idx,
                        "line_text": ln[:400],
                        "match_type": "content",
                    })
                    if len(matches) >= max_results:
                        truncated = True
                        return {"ok": True, "query": query, "matches": matches, "truncated": truncated}
    return {"ok": True, "query": query, "matches": matches, "truncated": truncated}


def handle_diff(req):
    raw_path = req.get("path")
    parts = validate_rel(raw_path, allow_root=True)
    rel_path = "/".join(parts) if parts else None
    if rel_path:
        check_ancestors_confined(parts)

    if not os.path.isdir(os.path.join(WS_REAL, ".git")):
        modified_content = None
        is_binary = False
        if rel_path:
            fpath = os.path.join(WS_REAL, *parts)
            if os.path.isfile(fpath):
                st = os.stat(fpath)
                if st.st_size <= MAX_BYTES:
                    with open(fpath, "rb") as fh:
                        raw = fh.read()
                    if b"\x00" in raw:
                        is_binary = True
                    else:
                        try:
                            modified_content = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            is_binary = True
        return {
            "ok": True,
            "path": rel_path,
            "is_git_repo": False,
            "diff": "",
            "original_content": None,
            "modified_content": modified_content,
            "is_binary": is_binary,
        }

    head_ok = subprocess.run(
        ["git", "-C", WS_REAL, "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        check=False,
    ).returncode == 0

    diff_cmd = ["git", "-C", WS_REAL, "diff", "HEAD" if head_ok else "--cached"]
    if rel_path:
        diff_cmd.extend(["--", rel_path])
    diff_proc = subprocess.run(diff_cmd, capture_output=True, text=True, timeout=10, check=False)
    diff_text = diff_proc.stdout if diff_proc.returncode in (0, 1) else ""

    original_content = None
    modified_content = None
    is_binary = False
    if rel_path:
        if head_ok:
            show_proc = subprocess.run(
                ["git", "-C", WS_REAL, "show", f"HEAD:{rel_path}"],
                capture_output=True,
                timeout=10,
                check=False,
            )
            if show_proc.returncode == 0:
                raw_orig = show_proc.stdout
                if len(raw_orig) <= MAX_BYTES:
                    if b"\x00" in raw_orig:
                        is_binary = True
                    else:
                        try:
                            original_content = raw_orig.decode("utf-8")
                        except UnicodeDecodeError:
                            is_binary = True
        fpath = os.path.join(WS_REAL, *parts)
        if os.path.isfile(fpath):
            st = os.stat(fpath)
            if st.st_size <= MAX_BYTES:
                with open(fpath, "rb") as fh:
                    raw_mod = fh.read()
                if b"\x00" in raw_mod:
                    is_binary = True
                else:
                    try:
                        modified_content = raw_mod.decode("utf-8")
                    except UnicodeDecodeError:
                        is_binary = True
            if not diff_text and original_content is None and not is_binary:
                ni = subprocess.run(
                    ["git", "-C", WS_REAL, "diff", "--no-index", "--", "/dev/null", rel_path],
                    cwd=WS_REAL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if ni.returncode in (0, 1):
                    diff_text = ni.stdout
        if is_binary:
            original_content = None
            modified_content = None

    return {
        "ok": True,
        "path": rel_path,
        "is_git_repo": True,
        "diff": diff_text,
        "original_content": original_content,
        "modified_content": modified_content,
        "is_binary": is_binary,
    }


OPS = {
    "tree": handle_tree,
    "read": handle_read,
    "write": handle_write,
    "create": handle_create,
    "rename": handle_rename,
    "delete": handle_delete,
    "search": handle_search,
    "diff": handle_diff,
}

try:
    req = json.loads(sys.stdin.read() or "{}")
    op = req.get("op")
    if op not in OPS:
        raise HelperError("BAD_REQUEST", f"Unknown operation: {op}")
    res = OPS[op](req)
    sys.stdout.write(json.dumps(res))
except HelperError as exc:
    sys.stdout.write(json.dumps({"ok": False, "code": exc.code, "error": exc.message}))
except Exception as exc:
    sys.stdout.write(json.dumps({"ok": False, "code": "INTERNAL", "error": str(exc)}))
'''

_NODE_HELPER = r'''
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");

const WS_ROOT = "/workspace";
const WS_REAL = fs.realpathSync(WS_ROOT);
const MAX_BYTES = 2 * 1024 * 1024;
const MAX_TREE = 2000;
const PROTECTED_DIRS = new Set([".git", ".bb-meta", ".branchbox"]);
const PROTECTED_ROOT = new Set([".branchbox_ready"]);
const SKIP_DIRS = new Set([
  ...PROTECTED_DIRS,
  "node_modules", ".next", ".nuxt", ".svelte-kit", ".turbo",
  "__pycache__", ".venv", "venv", "dist", "build",
  ".pytest_cache", ".mypy_cache", ".ruff_cache",
]);

class HelperError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

function isInside(realP) {
  return realP === WS_REAL || realP.startsWith(WS_REAL + path.sep);
}

function validateRel(raw, allowRoot = false) {
  if (raw === null || raw === undefined) {
    if (allowRoot) return [];
    throw new HelperError("BAD_REQUEST", "Path is required.");
  }
  if (typeof raw !== "string") throw new HelperError("BAD_REQUEST", "Path must be a string.");
  if (/[\x00\r\n]/.test(raw)) throw new HelperError("BAD_REQUEST", "Invalid characters in path.");
  if (raw.includes("\\") || raw.startsWith("/")) throw new HelperError("FORBIDDEN", "Path escapes /workspace.");
  const parts = raw.replace(/^\/+|\/+$/g, "").split("/").filter((s) => s && s !== ".");
  for (const seg of parts) {
    if (seg === "..") throw new HelperError("FORBIDDEN", "Path traversal is forbidden.");
    if (PROTECTED_DIRS.has(seg)) throw new HelperError("FORBIDDEN", `Protected directory '${seg}' cannot be accessed.`);
  }
  if (parts.length === 1 && PROTECTED_ROOT.has(parts[0])) {
    throw new HelperError("FORBIDDEN", `Protected file '${parts[0]}' cannot be accessed.`);
  }
  if (parts.length === 0 && !allowRoot) throw new HelperError("BAD_REQUEST", "Root /workspace not allowed.");
  return parts;
}

function safeRealpathConfined(p) {
  try {
    return isInside(fs.realpathSync(p));
  } catch (err) {
    try {
      const lst = fs.lstatSync(p, { throwIfNoEntry: false });
      if (lst && lst.isSymbolicLink()) return false;
    } catch (_) {}
    throw err;
  }
}

function checkAncestors(parts) {
  let cur = WS_REAL;
  for (let i = 0; i < Math.max(0, parts.length - 1); i++) {
    cur = path.join(cur, parts[i]);
    if (fs.lstatSync(cur, { throwIfNoEntry: false })) {
      if (!safeRealpathConfined(cur)) throw new HelperError("FORBIDDEN", "Symlink escapes /workspace.");
    }
  }
  const full = parts.length ? path.join(WS_REAL, ...parts) : WS_REAL;
  if (fs.lstatSync(full, { throwIfNoEntry: false })) {
    if (!safeRealpathConfined(full)) throw new HelperError("FORBIDDEN", "Target resolves outside /workspace.");
  }
  return full;
}

function atomicWrite(target, buf, mode = 0o644) {
  const dir = path.dirname(target);
  const tmp = path.join(dir, `.bb-edit-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}`);
  const fd = fs.openSync(tmp, "wx", mode);
  try {
    fs.writeSync(fd, buf, 0, buf.length);
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fs.chmodSync(tmp, mode);
    fs.renameSync(tmp, target);
  } catch (e) {
    try { fs.closeSync(fd); } catch (_) {}
    try { fs.unlinkSync(tmp); } catch (_) {}
    throw e;
  }
}

function gitStatusMap() {
  const map = {};
  if (!fs.existsSync(path.join(WS_REAL, ".git"))) return map;
  try {
    const out = execFileSync("git", ["-C", WS_REAL, "status", "--porcelain=v1", "-z"], { timeout: 5000 });
    const tokens = out.toString("utf8").split("\0");
    for (let i = 0; i < tokens.length; i++) {
      const tok = tokens[i];
      if (!tok || tok.length < 4) continue;
      const xy = tok.slice(0, 2).trim() || tok.slice(0, 2);
      const rel = tok.slice(3);
      if (tok[0] === "R" || tok[0] === "C" || tok[1] === "R" || tok[1] === "C") i++;
      if (rel) map[rel] = xy;
    }
  } catch (_) {}
  return map;
}

function runOp(req) {
  const op = req.op;
  if (op === "tree") {
    const parts = validateRel(req.path || "", true);
    const target = checkAncestors(parts);
    if (!fs.existsSync(target)) throw new HelperError("NOT_FOUND", "Directory not found.");
    if (!fs.statSync(target).isDirectory()) throw new HelperError("BAD_REQUEST", "Not a directory.");
    const depth = Math.max(1, Math.min(5, Number(req.depth || 2)));
    const statuses = gitStatusMap();
    let count = 0;
    let truncated = false;
    function walk(dirAbs, relPrefix, curDepth) {
      if (count >= MAX_TREE) { truncated = true; return []; }
      const dirents = fs.readdirSync(dirAbs, { withFileTypes: true });
      const dirs = [];
      const files = [];
      for (const ent of dirents) {
        const full = path.join(dirAbs, ent.name);
        if (ent.isSymbolicLink()) {
          try { if (!isInside(fs.realpathSync(full))) continue; } catch (_) { continue; }
        }
        const rel = relPrefix ? `${relPrefix}/${ent.name}` : ent.name;
        let isDir = false;
        try { isDir = fs.statSync(full).isDirectory(); } catch (_) { continue; }
        if (isDir) {
          if (!SKIP_DIRS.has(ent.name)) dirs.push([ent.name, rel, full]);
        } else {
          if (!((!relPrefix && PROTECTED_ROOT.has(ent.name)) || ent.name.startsWith(".bb-edit-"))) files.push([ent.name, rel, full]);
        }
      }
      dirs.sort((a, b) => a[0].toLowerCase().localeCompare(b[0].toLowerCase()) || a[0].localeCompare(b[0]));
      files.sort((a, b) => a[0].toLowerCase().localeCompare(b[0].toLowerCase()) || a[0].localeCompare(b[0]));
      const res = [];
      for (const [name, rel, full] of dirs) {
        if (count >= MAX_TREE) { truncated = true; break; }
        count++;
        const children = curDepth < depth ? walk(full, rel, curDepth + 1) : null;
        let hasChildren = false;
        if (children) hasChildren = children.length > 0;
        else {
          try {
            hasChildren = fs.readdirSync(full, { withFileTypes: true }).some((s) => !(s.isDirectory() && SKIP_DIRS.has(s.name)));
          } catch (_) {}
        }
        res.push({ name, path: rel, type: "dir", git_status: statuses[rel] || null, has_children: hasChildren, children });
      }
      for (const [name, rel, full] of files) {
        if (count >= MAX_TREE) { truncated = true; break; }
        count++;
        const st = fs.statSync(full);
        res.push({ name, path: rel, type: "file", size: st.size, mtime_ms: Math.round(st.mtimeMs * 1000) / 1000, git_status: statuses[rel] || null, has_children: false, children: null });
      }
      return res;
    }
    const baseRel = parts.join("/");
    return { ok: true, root_path: baseRel, entries: walk(target, baseRel, 1), truncated };
  }
  if (op === "read") {
    const parts = validateRel(req.path, false);
    const target = checkAncestors(parts);
    if (!fs.lstatSync(target, { throwIfNoEntry: false })) throw new HelperError("NOT_FOUND", "File not found.");
    if (fs.statSync(target).isDirectory()) throw new HelperError("BAD_REQUEST", "Cannot read directory.");
    const st = fs.statSync(target);
    if (st.size > MAX_BYTES) throw new HelperError("TOO_LARGE", "File exceeds the 2 MB editor limit.");
    const buf = fs.readFileSync(target);
    const mtime_ms = Math.round(st.mtimeMs * 1000) / 1000;
    if (buf.includes(0)) return { ok: true, path: parts.join("/"), content: null, size: st.size, mtime_ms, is_binary: true };
    const text = new TextDecoder("utf-8", { fatal: true });
    try {
      return { ok: true, path: parts.join("/"), content: text.decode(buf), size: st.size, mtime_ms, is_binary: false };
    } catch (_) {
      return { ok: true, path: parts.join("/"), content: null, size: st.size, mtime_ms, is_binary: true };
    }
  }
  if (op === "write") {
    const parts = validateRel(req.path, false);
    if (typeof req.content !== "string") throw new HelperError("BAD_REQUEST", "Content must be a string.");
    const buf = Buffer.from(req.content, "utf8");
    if (buf.length > MAX_BYTES) throw new HelperError("TOO_LARGE", "File exceeds the 2 MB editor limit.");
    const target = checkAncestors(parts);
    let mode = 0o644;
    if (fs.lstatSync(target, { throwIfNoEntry: false })) {
      const st = fs.statSync(target);
      if (st.isDirectory()) throw new HelperError("BAD_REQUEST", "Target is a directory.");
      mode = st.mode & 0o777;
      const curMtime = Math.round(st.mtimeMs * 1000) / 1000;
      if (req.expected_mtime_ms !== null && req.expected_mtime_ms !== undefined && Math.abs(curMtime - Number(req.expected_mtime_ms)) > 1.5) {
        throw new HelperError("CONFLICT", "File was modified externally.");
      }
    } else if (req.expected_mtime_ms !== null && req.expected_mtime_ms !== undefined) {
      throw new HelperError("CONFLICT", "File no longer exists.");
    }
    fs.mkdirSync(path.dirname(target), { recursive: true });
    if (!isInside(fs.realpathSync(path.dirname(target)))) throw new HelperError("FORBIDDEN", "Parent escapes /workspace.");
    atomicWrite(target, buf, mode);
    const st = fs.statSync(target);
    return { ok: true, path: parts.join("/"), size: st.size, mtime_ms: Math.round(st.mtimeMs * 1000) / 1000 };
  }
  if (op === "create") {
    const parts = validateRel(req.path, false);
    const entryType = req.type || "file";
    if (entryType !== "file" && entryType !== "dir") throw new HelperError("BAD_REQUEST", "Invalid entry type.");
    const buf = Buffer.from(String(req.content || ""), "utf8");
    if (buf.length > MAX_BYTES) throw new HelperError("TOO_LARGE", "File exceeds the 2 MB editor limit.");
    const target = checkAncestors(parts);
    if (fs.lstatSync(target, { throwIfNoEntry: false }) && !req.overwrite) throw new HelperError("CONFLICT", "Target already exists.");
    fs.mkdirSync(path.dirname(target), { recursive: true });
    if (!isInside(fs.realpathSync(path.dirname(target)))) throw new HelperError("FORBIDDEN", "Parent escapes /workspace.");
    if (entryType === "dir") {
      fs.mkdirSync(target, { recursive: true });
      return { ok: true, path: parts.join("/"), type: "dir", size: 0, mtime_ms: null };
    }
    atomicWrite(target, buf);
    const st = fs.statSync(target);
    return { ok: true, path: parts.join("/"), type: "file", size: st.size, mtime_ms: Math.round(st.mtimeMs * 1000) / 1000 };
  }
  if (op === "rename") {
    const oldP = validateRel(req.old_path, false);
    const newP = validateRel(req.new_path, false);
    const oldT = checkAncestors(oldP);
    const newT = checkAncestors(newP);
    if (!fs.lstatSync(oldT, { throwIfNoEntry: false })) throw new HelperError("NOT_FOUND", "Source not found.");
    if (fs.lstatSync(newT, { throwIfNoEntry: false })) throw new HelperError("CONFLICT", "Destination already exists.");
    const oldR = fs.realpathSync(oldT);
    const normNew = path.normalize(newT);
    if (fs.statSync(oldT).isDirectory() && (normNew === oldR || normNew.startsWith(oldR + path.sep))) {
      throw new HelperError("BAD_REQUEST", "Cannot move directory into itself.");
    }
    fs.mkdirSync(path.dirname(newT), { recursive: true });
    if (!isInside(fs.realpathSync(path.dirname(newT)))) throw new HelperError("FORBIDDEN", "Destination escapes /workspace.");
    const t = fs.statSync(oldT).isDirectory() ? "dir" : "file";
    fs.renameSync(oldT, newT);
    return { ok: true, old_path: oldP.join("/"), new_path: newP.join("/"), type: t };
  }
  if (op === "delete") {
    const parts = validateRel(req.path, false);
    const target = checkAncestors(parts);
    const lst = fs.lstatSync(target, { throwIfNoEntry: false });
    if (!lst) throw new HelperError("NOT_FOUND", "Target not found.");
    if (lst.isSymbolicLink() || !lst.isDirectory()) fs.unlinkSync(target);
    else fs.rmSync(target, { recursive: true, force: false });
    return { ok: true, path: parts.join("/"), deleted: true };
  }
  if (op === "search") {
    const query = String(req.query || "");
    if (!query.trim()) throw new HelperError("BAD_REQUEST", "Query is required.");
    const maxRes = Math.max(1, Math.min(200, Number(req.max_results || 100)));
    const qLow = query.toLowerCase();
    const matches = [];
    let truncated = false;
    const filesToScan = [];
    function collect(dirAbs, relPrefix) {
      for (const ent of fs.readdirSync(dirAbs, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
        if (ent.isSymbolicLink()) continue;
        const rel = relPrefix ? `${relPrefix}/${ent.name}` : ent.name;
        const full = path.join(dirAbs, ent.name);
        if (ent.isDirectory()) {
          if (!SKIP_DIRS.has(ent.name)) collect(full, rel);
        } else if (!((!relPrefix && PROTECTED_ROOT.has(ent.name)) || ent.name.startsWith(".bb-edit-"))) {
          if (rel.toLowerCase().includes(qLow) && matches.length < maxRes) {
            matches.push({ path: rel, line_number: null, line_text: rel, match_type: "filename" });
          }
          filesToScan.push([rel, full]);
        }
      }
    }
    collect(WS_REAL, "");
    if (matches.length >= maxRes) return { ok: true, query, matches, truncated: true };
    const dec = new TextDecoder("utf-8", { fatal: true });
    for (const [rel, full] of filesToScan) {
      try {
        const st = fs.statSync(full);
        if (st.size > MAX_BYTES) continue;
        const buf = fs.readFileSync(full);
        if (buf.includes(0)) continue;
        const txt = dec.decode(buf);
        const lines = txt.split(/\r?\n/);
        for (let idx = 0; idx < lines.length; idx++) {
          if (lines[idx].toLowerCase().includes(qLow)) {
            matches.push({ path: rel, line_number: idx + 1, line_text: lines[idx].slice(0, 400), match_type: "content" });
            if (matches.length >= maxRes) { truncated = true; break; }
          }
        }
      } catch (_) {}
      if (truncated) break;
    }
    return { ok: true, query, matches, truncated };
  }
  if (op === "diff") {
    const parts = validateRel(req.path || null, true);
    const rel = parts.length ? parts.join("/") : null;
    if (rel) checkAncestors(parts);
    const hasGit = fs.existsSync(path.join(WS_REAL, ".git"));
    let orig = null, mod = null, isBin = false, diffTxt = "";
    if (rel && fs.existsSync(path.join(WS_REAL, ...parts)) && fs.statSync(path.join(WS_REAL, ...parts)).isFile()) {
      const b = fs.readFileSync(path.join(WS_REAL, ...parts));
      if (b.length <= MAX_BYTES) {
        if (b.includes(0)) isBin = true;
        else { try { mod = new TextDecoder("utf-8", { fatal: true }).decode(b); } catch (_) { isBin = true; } }
      }
    }
    if (!hasGit) return { ok: true, path: rel, is_git_repo: false, diff: "", original_content: null, modified_content: isBin ? null : mod, is_binary: isBin };
    let headOk = false;
    try { execFileSync("git", ["-C", WS_REAL, "rev-parse", "--verify", "HEAD"]); headOk = true; } catch (_) {}
    const dArgs = ["-C", WS_REAL, "diff", headOk ? "HEAD" : "--cached"];
    if (rel) dArgs.push("--", rel);
    try { diffTxt = execFileSync("git", dArgs, { encoding: "utf8" }); } catch (e) { diffTxt = e.stdout ? String(e.stdout) : ""; }
    if (rel && headOk) {
      try {
        const b = execFileSync("git", ["-C", WS_REAL, "show", `HEAD:${rel}`]);
        if (b.length <= MAX_BYTES) {
          if (b.includes(0)) isBin = true;
          else { try { orig = new TextDecoder("utf-8", { fatal: true }).decode(b); } catch (_) { isBin = true; } }
        }
      } catch (_) {}
    }
    if (isBin) { orig = null; mod = null; }
    return { ok: true, path: rel, is_git_repo: true, diff: diffTxt, original_content: orig, modified_content: mod, is_binary: isBin };
  }
  throw new HelperError("BAD_REQUEST", `Unknown op: ${op}`);
}

const _stdinChunks = [];
process.stdin.on("data", (c) => _stdinChunks.push(c));
process.stdin.on("end", () => {
  try {
    const raw = Buffer.concat(_stdinChunks).toString("utf8");
    const req = JSON.parse(raw || "{}");
    process.stdout.write(JSON.stringify(runOp(req)));
  } catch (err) {
    process.stdout.write(JSON.stringify({ ok: false, code: err.code || "INTERNAL", error: err.message || String(err) }));
  }
});
'''

_DISPATCH_SH = (
    'if command -v python3 >/dev/null 2>&1; then exec python3 -c "$1"; '
    'elif command -v node >/dev/null 2>&1; then exec node -e "$2"; '
    'else echo \'{"ok":false,"code":"RUNTIME_UNSUPPORTED","error":"Neither python3 nor node is available inside workspace container"}\'; fi'
)

_CODE_TO_HTTP = {
    "BAD_REQUEST": status.HTTP_400_BAD_REQUEST,
    "FORBIDDEN": status.HTTP_403_FORBIDDEN,
    "NOT_FOUND": status.HTTP_404_NOT_FOUND,
    "CONFLICT": status.HTTP_409_CONFLICT,
    "TOO_LARGE": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    "RUNTIME_UNSUPPORTED": status.HTTP_422_UNPROCESSABLE_ENTITY,
    "INTERNAL": status.HTTP_500_INTERNAL_SERVER_ERROR,
}


class WorkspaceFilesService:
    """Path-safe IDE file browsing, editing, search, and Git diff operations on running /workspace containers."""

    def __init__(
        self,
        *,
        project_service: ProjectService,
        orchestrator: SessionOrchestrator,
        sandbox_manager: SandboxManager,
    ) -> None:
        self.project_service = project_service
        self.orchestrator = orchestrator
        self.sandbox_manager = sandbox_manager

    async def _resolve_running_container(
        self,
        project_id: str,
        principal: AuthPrincipal,
    ) -> str:
        project, _ = await self.project_service._load_owned_project(project_id, principal)
        if project.workspace_status != "running" or not project.active_session_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Workspace is currently {project.workspace_status}; wake it before accessing files.",
            )
        session = await self.orchestrator.get_session(project.active_session_id)
        inst = session.instances[0] if session is not None and session.instances else None
        container_ref = inst.container_id if inst is not None and inst.container_id else None
        if not container_ref and inst is not None and inst.status == "running":
            container_ref = self.sandbox_manager.container_name(inst.instance_id)
        if not container_ref:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Workspace container is not currently active; wake the workspace to edit files.",
            )
        return container_ref

    async def _exec_helper(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        container_ref = await self._resolve_running_container(project_id, principal)
        await self.project_service.touch_project_activity(project_id)

        cmd = ["/bin/sh", "-c", _DISPATCH_SH, "sh", _PY_HELPER, _NODE_HELPER]
        stdin_json = json.dumps(payload, separators=(",", ":"))
        try:
            exit_code, stdout_txt, stderr_txt = await self.sandbox_manager.exec_container_with_stdin(
                container_ref,
                cmd,
                stdin_json,
                workdir=WORKSPACE_ROOT,
                timeout_seconds=30.0,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("Workspace file op '%s' failed for %s: %s", payload.get("op"), project_id, exc)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Workspace container is unreachable or restarting.",
            ) from exc

        try:
            parsed = json.loads(stdout_txt.strip() or "{}")
        except json.JSONDecodeError as exc:
            logger.warning(
                "Malformed JSON from workspace helper (exit=%s, stderr=%s): %s",
                exit_code,
                stderr_txt[:200],
                stdout_txt[:200],
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Workspace file operation returned an invalid response.",
            ) from exc

        if not isinstance(parsed, dict) or not parsed.get("ok"):
            err_code = str(parsed.get("code") or "BAD_REQUEST") if isinstance(parsed, dict) else "BAD_REQUEST"
            err_msg = (
                str(parsed.get("error") or stderr_txt.strip() or "Workspace file operation failed.")
                if isinstance(parsed, dict)
                else "Workspace file operation failed."
            )
            http_status = _CODE_TO_HTTP.get(err_code, status.HTTP_400_BAD_REQUEST)
            raise HTTPException(status_code=http_status, detail=err_msg)

        return parsed

    @staticmethod
    def _parse_entry(raw: dict[str, Any]) -> WorkspaceFileEntry:
        raw_children = raw.get("children")
        children = (
            [WorkspaceFilesService._parse_entry(ch) for ch in raw_children if isinstance(ch, dict)]
            if isinstance(raw_children, list)
            else None
        )
        return WorkspaceFileEntry(
            name=str(raw.get("name") or ""),
            path=str(raw.get("path") or ""),
            type="dir" if raw.get("type") == "dir" else "file",
            size=int(raw["size"]) if raw.get("size") is not None else None,
            mtime_ms=float(raw["mtime_ms"]) if raw.get("mtime_ms") is not None else None,
            git_status=str(raw["git_status"]) if raw.get("git_status") else None,
            has_children=bool(raw.get("has_children")),
            children=children,
        )

    async def list_tree(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        path: str = "",
        depth: int = 2,
    ) -> WorkspaceTreeResponse:
        clean_path = normalize_relative_workspace_path(path, allow_root=True)
        bounded_depth = max(1, min(5, int(depth)))
        res = await self._exec_helper(
            project_id=project_id,
            principal=principal,
            payload={"op": "tree", "path": clean_path, "depth": bounded_depth},
        )
        entries = [
            self._parse_entry(item)
            for item in (res.get("entries") or [])
            if isinstance(item, dict)
        ]
        return WorkspaceTreeResponse(
            project_id=project_id,
            root_path=str(res.get("root_path") or clean_path),
            entries=entries,
            truncated=bool(res.get("truncated")),
        )

    async def read_file(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        path: str,
    ) -> WorkspaceFileContentResponse:
        clean_path = normalize_relative_workspace_path(path, allow_root=False)
        res = await self._exec_helper(
            project_id=project_id,
            principal=principal,
            payload={"op": "read", "path": clean_path},
        )
        resolved_path = str(res.get("path") or clean_path)
        return WorkspaceFileContentResponse(
            project_id=project_id,
            path=resolved_path,
            content=res.get("content"),
            size=int(res.get("size") or 0),
            mtime_ms=float(res.get("mtime_ms") or 0.0),
            is_binary=bool(res.get("is_binary")),
            language_hint=detect_language_hint(resolved_path),
        )

    async def write_file(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        path: str,
        content: str,
        expected_mtime_ms: float | None = None,
    ) -> WorkspaceFileWriteResponse:
        clean_path = normalize_relative_workspace_path(path, allow_root=False)
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="File exceeds the 2 MB editor limit.",
            )
        res = await self._exec_helper(
            project_id=project_id,
            principal=principal,
            payload={
                "op": "write",
                "path": clean_path,
                "content": content,
                "expected_mtime_ms": expected_mtime_ms,
            },
        )
        resolved_path = str(res.get("path") or clean_path)
        return WorkspaceFileWriteResponse(
            project_id=project_id,
            path=resolved_path,
            size=int(res.get("size") or 0),
            mtime_ms=float(res.get("mtime_ms") or 0.0),
            language_hint=detect_language_hint(resolved_path),
        )

    async def create_entry(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        path: str,
        entry_type: str = "file",
        content: str = "",
        overwrite: bool = False,
    ) -> WorkspaceFileCreateResponse:
        clean_path = normalize_relative_workspace_path(path, allow_root=False)
        if entry_type not in {"file", "dir"}:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Type must be 'file' or 'dir'.")
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="File exceeds the 2 MB editor limit.",
            )
        res = await self._exec_helper(
            project_id=project_id,
            principal=principal,
            payload={
                "op": "create",
                "path": clean_path,
                "type": entry_type,
                "content": content,
                "overwrite": bool(overwrite),
            },
        )
        return WorkspaceFileCreateResponse(
            project_id=project_id,
            path=str(res.get("path") or clean_path),
            type="dir" if res.get("type") == "dir" else "file",
            size=int(res.get("size") or 0),
            mtime_ms=float(res["mtime_ms"]) if res.get("mtime_ms") is not None else None,
        )

    async def rename_entry(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        old_path: str,
        new_path: str,
    ) -> WorkspaceFileRenameResponse:
        clean_old = normalize_relative_workspace_path(old_path, allow_root=False)
        clean_new = normalize_relative_workspace_path(new_path, allow_root=False)
        res = await self._exec_helper(
            project_id=project_id,
            principal=principal,
            payload={"op": "rename", "old_path": clean_old, "new_path": clean_new},
        )
        return WorkspaceFileRenameResponse(
            project_id=project_id,
            old_path=str(res.get("old_path") or clean_old),
            new_path=str(res.get("new_path") or clean_new),
            type="dir" if res.get("type") == "dir" else "file",
        )

    async def delete_entry(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        path: str,
    ) -> WorkspaceFileDeleteResponse:
        clean_path = normalize_relative_workspace_path(path, allow_root=False)
        res = await self._exec_helper(
            project_id=project_id,
            principal=principal,
            payload={"op": "delete", "path": clean_path},
        )
        return WorkspaceFileDeleteResponse(
            project_id=project_id,
            path=str(res.get("path") or clean_path),
            deleted=bool(res.get("deleted", True)),
        )

    async def search_files(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        query: str,
        max_results: int = 100,
    ) -> WorkspaceSearchResponse:
        clean_q = (query or "").strip("\r\n\x00")
        if not clean_q.strip():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Search query cannot be empty.")
        if len(clean_q) > 256:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Search query is too long.")
        bounded_max = max(1, min(200, int(max_results)))
        res = await self._exec_helper(
            project_id=project_id,
            principal=principal,
            payload={"op": "search", "query": clean_q, "max_results": bounded_max},
        )
        matches = [
            WorkspaceSearchMatch(
                path=str(m.get("path") or ""),
                line_number=int(m["line_number"]) if m.get("line_number") is not None else None,
                line_text=str(m.get("line_text") or ""),
                match_type="filename" if m.get("match_type") == "filename" else "content",
            )
            for m in (res.get("matches") or [])
            if isinstance(m, dict)
        ]
        return WorkspaceSearchResponse(
            project_id=project_id,
            query=clean_q,
            matches=matches,
            truncated=bool(res.get("truncated")),
        )

    async def git_diff(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        path: str | None = None,
    ) -> WorkspaceDiffResponse:
        clean_path = normalize_relative_workspace_path(path, allow_root=True) if path is not None else None
        if clean_path == "":
            clean_path = None
        res = await self._exec_helper(
            project_id=project_id,
            principal=principal,
            payload={"op": "diff", "path": clean_path},
        )
        return WorkspaceDiffResponse(
            project_id=project_id,
            path=res.get("path") if res.get("path") is not None else clean_path,
            is_git_repo=bool(res.get("is_git_repo", True)),
            diff=str(res.get("diff") or ""),
            original_content=res.get("original_content"),
            modified_content=res.get("modified_content"),
            is_binary=bool(res.get("is_binary", False)),
        )
