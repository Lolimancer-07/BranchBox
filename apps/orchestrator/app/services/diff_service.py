import asyncio
import shutil
from pathlib import Path
from urllib.parse import quote

import httpx

from app.schemas import DiffFileContent, DiffFileSummary, DiffResponse, DiffStatus

MAX_FILE_BYTES = 1_000_000

BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".pdf",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z",
    ".h5", ".hdf5", ".pkl", ".pickle", ".joblib", ".onnx", ".pt", ".pth", ".safetensors",
    ".so", ".dll", ".dylib", ".exe", ".bin", ".o", ".a", ".woff", ".woff2", ".ttf", ".eot",
}

LANGUAGE_BY_EXT = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".json": "json",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".md": "markdown",
    ".css": "css",
    ".scss": "scss",
    ".html": "html",
    ".xml": "xml",
    ".svg": "xml",
    ".sh": "shell",
    ".bash": "shell",
    ".sql": "sql",
    ".toml": "ini",
    ".ini": "ini",
    ".conf": "ini",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".rb": "ruby",
    ".txt": "plaintext",
}

LANGUAGE_BY_NAME = {
    "Dockerfile": "dockerfile",
    "Makefile": "makefile",
    "Procfile": "ini",
}


class DiffError(RuntimeError):
    """Raised when static Git diff resolution fails."""


def detect_monaco_language(file_path: str) -> str:
    name = Path(file_path).name
    if name in LANGUAGE_BY_NAME or name.startswith("Dockerfile."):
        return LANGUAGE_BY_NAME.get(name, "dockerfile")
    ext = Path(file_path).suffix.lower()
    return LANGUAGE_BY_EXT.get(ext, "plaintext")


def _validate_relative_path(file_path: str) -> str:
    raw = (file_path or "").strip()
    if not raw or "\x00" in raw or "\\" in raw or raw.startswith("/"):
        raise DiffError("Invalid file path: must be a relative path within the repository.")
    parts = Path(raw).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise DiffError("Invalid file path traversal.")
    return "/".join(parts)


def _safe_read_clone_file(clone_dir: Path, rel_path: str) -> bytes:
    """Safely read a regular non-symlink file strictly inside clone_dir."""
    root = clone_dir.resolve()
    cur = root
    for part in Path(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            raise DiffError("Refusing to follow symlink outside repository boundary.")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        raise DiffError("Resolved path escapes repository directory.")
    if not resolved.is_file():
        return b""
    return resolved.read_bytes()


def _normalize_diff_status(raw_status: str) -> DiffStatus:
    lowered = raw_status.lower()
    if lowered in {"added", "modified", "removed", "renamed"}:
        return lowered  # type: ignore[return-value]
    if lowered.startswith("a"):
        return "added"
    if lowered.startswith("d"):
        return "removed"
    if lowered.startswith("r"):
        return "renamed"
    return "modified"


def _github_headers(token: str | None = None, accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {
        "Accept": accept,
        "User-Agent": "BranchBox/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    clean = (token or "").strip()
    if clean:
        headers["Authorization"] = f"Bearer {clean}"
    return headers


def _decode_bytes_for_monaco(raw_bytes: bytes, file_path: str) -> tuple[str, bool, bool]:
    ext = Path(file_path).suffix.lower()
    if ext in BINARY_EXTENSIONS:
        return "", True, False
    if b"\x00" in raw_bytes[:8192]:
        return "", True, False

    truncated = False
    payload = raw_bytes
    if len(payload) > MAX_FILE_BYTES:
        payload = payload[:MAX_FILE_BYTES]
        truncated = True

    try:
        return payload.decode("utf-8"), False, truncated
    except UnicodeDecodeError:
        return "", True, False


async def _run_git_capture(args: list[str], cwd: Path | None = None) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    return proc.returncode or 0, stdout_b, stderr_b


async def _local_git_diff_summary(
    session_id: str,
    repo_url: str,
    base_branch: str,
    compare_branch: str,
    work_dir: Path,
) -> DiffResponse:
    """Compute diff summary via local git diff --numstat (for local fixtures or GitHub rate-limit fallback)."""
    temp_repo: Path | None = None
    try:
        if repo_url.startswith("file://"):
            repo_path = Path(repo_url.removeprefix("file://"))
            target_dir = repo_path
            base_ref = base_branch
            compare_ref = compare_branch
        else:
            temp_repo = work_dir / ".diff-repo"
            if temp_repo.exists():
                await asyncio.to_thread(shutil.rmtree, temp_repo, True)
            temp_repo.mkdir(parents=True, exist_ok=True)
            rc, _, err = await _run_git_capture(["init", "--bare", str(temp_repo)])
            if rc != 0:
                raise DiffError(err.decode("utf-8", errors="replace").strip() or "git init failed")
            rc, _, err = await _run_git_capture(
                [
                    "-C",
                    str(temp_repo),
                    "fetch",
                    "--depth",
                    "25",
                    repo_url,
                    f"refs/heads/{base_branch}:refs/remotes/origin/{base_branch}",
                    f"refs/heads/{compare_branch}:refs/remotes/origin/{compare_branch}",
                ]
            )
            if rc != 0:
                raise DiffError(err.decode("utf-8", errors="replace").strip() or "git fetch failed")
            target_dir = temp_repo
            base_ref = f"refs/remotes/origin/{base_branch}"
            compare_ref = f"refs/remotes/origin/{compare_branch}"

        rc_ns, out_ns, _ = await _run_git_capture(
            ["-C", str(target_dir), "diff", "--numstat", "-M", f"{base_ref}...{compare_ref}"]
        )
        rc_st, out_st, _ = await _run_git_capture(
            ["-C", str(target_dir), "diff", "--name-status", "-M", f"{base_ref}...{compare_ref}"]
        )
        if rc_ns != 0 or rc_st != 0:
            rc_ns, out_ns, _ = await _run_git_capture(
                ["-C", str(target_dir), "diff", "--numstat", "-M", f"{base_ref}..{compare_ref}"]
            )
            rc_st, out_st, _ = await _run_git_capture(
                ["-C", str(target_dir), "diff", "--name-status", "-M", f"{base_ref}..{compare_ref}"]
            )
        if rc_ns != 0 or rc_st != 0:
            raise DiffError("git diff failed during fallback.")

        status_map: dict[str, tuple[DiffStatus, str | None]] = {}
        for line in out_st.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            code = parts[0]
            if code.startswith("R") and len(parts) >= 3:
                status_map[parts[2]] = ("renamed", parts[1])
            else:
                status_map[parts[1]] = (_normalize_diff_status(code), None)

        files: list[DiffFileSummary] = []
        for line in out_ns.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            add_s, del_s = parts[0], parts[1]
            path = parts[-1]
            additions = int(add_s) if add_s.isdigit() else 0
            deletions = int(del_s) if del_s.isdigit() else 0
            st, prev = status_map.get(path, ("modified", None))
            files.append(
                DiffFileSummary(
                    path=path,
                    status=st,
                    additions=additions,
                    deletions=deletions,
                    previous_path=prev,
                    language=detect_monaco_language(path),
                )
            )

        return DiffResponse(
            session_id=session_id,
            base_branch=base_branch,
            compare_branch=compare_branch,
            source="git_fallback",
            files=files,
        )
    finally:
        if temp_repo and temp_repo.exists():
            await asyncio.to_thread(shutil.rmtree, temp_repo, True)


async def get_branch_diff_summary(
    *,
    session_id: str,
    owner: str,
    repo: str,
    repo_url: str,
    base_branch: str,
    compare_branch: str,
    work_dir: Path,
    token: str | None = None,
) -> DiffResponse:
    if base_branch == compare_branch:
        return DiffResponse(
            session_id=session_id,
            base_branch=base_branch,
            compare_branch=compare_branch,
            source="identical",
            files=[],
        )

    if repo_url.startswith("file://") or owner == "local":
        return await _local_git_diff_summary(
            session_id=session_id,
            repo_url=repo_url,
            base_branch=base_branch,
            compare_branch=compare_branch,
            work_dir=work_dir,
        )

    base_q = quote(base_branch, safe="")
    cmp_q = quote(compare_branch, safe="")
    url = f"https://api.github.com/repos/{owner}/{repo}/compare/{base_q}...{cmp_q}"

    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=_github_headers(token))
        if resp.status_code == 200:
            data = resp.json()
            raw_files = data.get("files") or []
            if len(raw_files) < 300:
                files = [
                    DiffFileSummary(
                        path=str(item["filename"]),
                        status=_normalize_diff_status(str(item.get("status", "modified"))),
                        additions=int(item.get("additions", 0)),
                        deletions=int(item.get("deletions", 0)),
                        previous_path=item.get("previous_filename"),
                        language=detect_monaco_language(str(item["filename"])),
                    )
                    for item in raw_files
                ]
                return DiffResponse(
                    session_id=session_id,
                    base_branch=base_branch,
                    compare_branch=compare_branch,
                    source="github_api",
                    ahead_by=int(data.get("ahead_by", 0)),
                    behind_by=int(data.get("behind_by", 0)),
                    total_commits=int(data.get("total_commits", 0)),
                    files=files,
                )
    except httpx.HTTPError:
        pass

    # Fall back to local git diff --numstat on rate-limit, API outage, or >=300-file truncation
    return await _local_git_diff_summary(
        session_id=session_id,
        repo_url=repo_url,
        base_branch=base_branch,
        compare_branch=compare_branch,
        work_dir=work_dir,
    )


async def _fetch_github_file_bytes(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    ref: str,
    file_path: str,
    token: str | None = None,
) -> bytes:
    clean_token = (token or "").strip()
    ref_q = quote(ref, safe="")
    path_q = quote(file_path, safe="/")

    if clean_token:
        api_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path_q}?ref={ref_q}"
        resp = await client.get(
            api_url,
            headers=_github_headers(clean_token, accept="application/vnd.github.raw+json"),
        )
        if resp.status_code == 404:
            return b""
        if resp.status_code == 200:
            return resp.content

    raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref_q}/{path_q}"
    resp = await client.get(raw_url, headers={"User-Agent": "BranchBox/1.0"})
    if resp.status_code == 404:
        return b""
    if resp.status_code != 200:
        raise DiffError(f"Failed to fetch '{file_path}' at ref '{ref}' (HTTP {resp.status_code}).")
    return resp.content


async def _fetch_local_git_file_bytes(repo_dir: Path, ref: str, file_path: str) -> bytes:
    rc_mode, out_mode, _ = await _run_git_capture(["-C", str(repo_dir), "ls-tree", ref, "--", file_path])
    if rc_mode == 0:
        line = out_mode.decode("utf-8", errors="replace").strip()
        if line.startswith("120000 "):
            raise DiffError("Refusing to read symbolic link target via diff API.")
    rc, out, _ = await _run_git_capture(["-C", str(repo_dir), "show", f"{ref}:{file_path}"])
    if rc != 0:
        return b""
    return out


async def get_file_diff_contents(
    *,
    owner: str,
    repo: str,
    repo_url: str,
    base_ref: str,
    compare_ref: str,
    file_path: str,
    previous_path: str | None = None,
    token: str | None = None,
    base_clone_dir: Path | None = None,
    compare_clone_dir: Path | None = None,
) -> DiffFileContent:
    clean_path = _validate_relative_path(file_path)
    clean_prev_path = _validate_relative_path(previous_path) if previous_path else clean_path
    language = detect_monaco_language(clean_path)

    if repo_url.startswith("file://") or owner == "local":
        local_repo = Path(repo_url.removeprefix("file://"))
        orig_bytes, mod_bytes = await asyncio.gather(
            _fetch_local_git_file_bytes(local_repo, base_ref, clean_prev_path),
            _fetch_local_git_file_bytes(local_repo, compare_ref, clean_path),
        )
    else:
        # Check if local shallow clones already exist on disk for fast read fallback
        async def _read_github_or_clone(ref: str, target_p: str, clone_dir: Path | None) -> bytes:
            try:
                async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                    return await _fetch_github_file_bytes(client, owner, repo, ref, target_p, token)
            except Exception:
                if clone_dir and (clone_dir / ".git").exists():
                    git_bytes = await _fetch_local_git_file_bytes(clone_dir, "HEAD", target_p)
                    if git_bytes:
                        return git_bytes
                if clone_dir:
                    return await asyncio.to_thread(_safe_read_clone_file, clone_dir, target_p)
                return b""

        orig_bytes, mod_bytes = await asyncio.gather(
            _read_github_or_clone(base_ref, clean_prev_path, base_clone_dir),
            _read_github_or_clone(compare_ref, clean_path, compare_clone_dir),
        )

    orig_text, orig_bin, orig_trunc = _decode_bytes_for_monaco(orig_bytes, clean_path)
    mod_text, mod_bin, mod_trunc = _decode_bytes_for_monaco(mod_bytes, clean_path)

    if orig_bin or mod_bin:
        return DiffFileContent(
            path=clean_path,
            base_ref=base_ref,
            compare_ref=compare_ref,
            language=language,
            original_content="",
            modified_content="",
            is_binary=True,
            truncated=False,
        )

    return DiffFileContent(
        path=clean_path,
        base_ref=base_ref,
        compare_ref=compare_ref,
        language=language,
        original_content=orig_text,
        modified_content=mod_text,
        is_binary=False,
        truncated=orig_trunc or mod_trunc,
    )
