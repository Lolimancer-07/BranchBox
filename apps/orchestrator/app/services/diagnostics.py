from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass

from docker.errors import APIError

from app.schemas import DiagnosticDetail
from app.services.env_hydrator import mask_secrets
from app.services.error_classifier import classify_build_error

ERROR_CODES: tuple[str, ...] = (
    "repo_not_found",
    "repo_private",
    "repo_too_large",
    "unsupported_provider",
    "unsupported_stack",
    "unsupported_version",
    "ambiguous_app",
    "missing_env",
    "missing_backing_service",
    "unsupported_compose_feature",
    "typescript_error",
    "eslint_error",
    "lockfile_mismatch",
    "build_oom",
    "build_failed",
    "dependency_failed",
    "egress_blocked",
    "build_timeout",
    "python_circular_import",
    "python_runtime_error",
    "missing_binary_or_command",
    "startup_failed",
    "port_not_found",
    "health_timeout",
    "loopback_bind",
    "container_exited",
    "oom_killed",
    "restart_failed",
    "quota_exceeded",
    "capacity_exceeded",
    "cancelled",
    "invalid_config",
    "docker_error",
    "provision_failed",
)

RETRYABLE_WITH_OVERRIDES_CODES: frozenset[str] = frozenset(
    {
        "unsupported_stack",
        "unsupported_version",
        "ambiguous_app",
        "missing_env",
        "missing_backing_service",
        "typescript_error",
        "eslint_error",
        "lockfile_mismatch",
        "build_oom",
        "build_failed",
        "dependency_failed",
        "build_timeout",
        "startup_failed",
        "port_not_found",
        "health_timeout",
        "loopback_bind",
        "oom_killed",
        "invalid_config",
    }
)

_HOST_PATH_RE = re.compile(
    r"(?:/tmp/branchbox-[A-Za-z0-9_.-]+(?:/[^\s:\"']+)*|/home/[^\s:\"']+|/Users/[^\s:\"']+)"
)
_URI_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+:[^@\s]+@)")
_OOM_PATTERN = re.compile(
    r"\b(?:oom(?:[- _]?kill(?:ed)?)?|out of memory|exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*:?\s*137|sigkill)\b"
)
_EXIT_127_RE = re.compile(
    r"exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*[:=]?\s*127\b",
    re.IGNORECASE,
)
_APP_BIN_RE = re.compile(r"/app/bin/[^\s:'\"]+")
_PY_CIRCULAR_RE = re.compile(
    r"cannot import name\b[^\n]+\bfrom partially initialized module|most likely due to a circular import",
    re.IGNORECASE,
)
_PY_RUNTIME_RE = re.compile(
    r"ModuleNotFoundError:\s*No module named\b|ImportError:\s*(?:cannot import name|No module named)\b|"
    r"NameError:|AttributeError:|IndentationError:|"
    r'(?:File\s+"[^"]+\.py",\s*line\s+\d+[\s\S]{0,400}SyntaxError:)|'
    r"SyntaxError:\s*(?:invalid syntax|unterminated|unexpected EOF|cannot assign|positional argument|leading zeros|f-string|non-default argument)|"
    r"Traceback \(most recent call last\):[\s\S]{0,600}(?:TypeError:|ValueError:|KeyError:|RuntimeError:|ZeroDivisionError:)",
    re.IGNORECASE,
)
_BACKING_TARGET_RE = re.compile(
    r"(?:postgres(?:ql)?|psycopg|pgbouncer|mysql|pymysql|mariadb|redis|ioredis|mongo(?:db)?|pymongo|"
    r"database_url|redis_url|prismaclientinitializationerror|:5432\b|:6432\b|:6379\b|:3306\b|:27017\b)",
    re.IGNORECASE,
)
_BACKING_ERR_RE = re.compile(
    r"(?:econnrefused|connection refused|could not connect|connect etimedout|enotfound|eai_again|"
    r"name or service not known|could not translate host name|temporary failure in name resolution|"
    r"password authentication failed|authentication failed|noauth|wrongpass|connection reset|failed to connect|"
    r"server closed the connection unexpectedly|prismaclientinitializationerror)",
    re.IGNORECASE,
)
_PY_TB_FILE_RE = re.compile(r'File\s+"([^"]+\.py)",\s*line\s+(\d+)')


def _extract_py_traceback_loc(text: str) -> tuple[str | None, int | None, int | None]:
    """Return (clean_file, line_number, scan_line_idx) from a Python traceback."""
    lines = (text or "").splitlines()
    candidates: list[tuple[str, int, int]] = []
    for idx, ln in enumerate(lines):
        m = _PY_TB_FILE_RE.search(ln)
        if m:
            candidates.append((m.group(1), int(m.group(2)), idx))
    if not candidates:
        return None, None, None
    app_locs = [c for c in candidates if "/site-packages/" not in c[0] and "/usr/lib/" not in c[0]]
    raw_path, raw_line, raw_idx = (app_locs[-1] if app_locs else candidates[-1])
    clean_path = re.sub(r"^(?:/app/|/workspace/|\./)", "", raw_path)
    return clean_path, raw_line, raw_idx


def _has_python_circular_import(text: str) -> bool:
    return bool(_PY_CIRCULAR_RE.search(text or ""))


def _has_python_runtime_error(text: str) -> bool:
    return bool(_PY_RUNTIME_RE.search(text or ""))


def _has_explicit_backing_service_failure(text: str) -> bool:
    hay = text or ""
    if "prismaclientinitializationerror" in hay.lower():
        return True
    for line in hay.splitlines():
        if _BACKING_TARGET_RE.search(line) and _BACKING_ERR_RE.search(line):
            return True
    return bool(
        _BACKING_TARGET_RE.search(hay)
        and _BACKING_ERR_RE.search(hay)
        and not _has_python_runtime_error(hay)
        and not _has_python_circular_import(hay)
    )


def _has_missing_binary_or_command(text: str) -> bool:
    lower = text.lower()
    has_app_bin = bool(_APP_BIN_RE.search(text))
    has_exit_127 = bool(_EXIT_127_RE.search(text))
    has_missing_file = (
        ("no such file or directory" in lower)
        or ("command not found" in lower)
        or (": not found" in lower)
    )
    return (
        (has_app_bin and (has_missing_file or has_exit_127 or "cannot execute" in lower))
        or has_exit_127
        or (
            has_missing_file
            and any(tok in lower for tok in ("/bin/sh", "/bin/bash", "supervisord", "exec ", "/app/bin/"))
        )
    )


_has_missing_compiled_binary = _has_missing_binary_or_command
_BUILDKIT_STEP_PREFIX_RE = re.compile(r"^#\d+\s+(?:\d+\.\d+\s+|DONE\s+|ERROR\s+)?")
_TS_CODE_RE = re.compile(r"\berror\s+TS\d+\s*:\s*.+", re.IGNORECASE)
_TS_FILE_LOC_RE = re.compile(
    r"(?P<file>(?:\./)?[A-Za-z0-9_@./-]+\.(?:tsx?|mts|cts))(?:\(\d+,\d+\)|:\d+:\d+)?"
)
_NEXT_TYPE_ERR_RE = re.compile(r"\bType error:\s*.+", re.IGNORECASE)
_ESLINT_RULE_LINE_RE = re.compile(
    r"^\s*\d+:\d+\s+Error:\s+.+?\s+[a-z0-9@_-]+(?:/[a-z0-9@._-]+)+\s*$"
)
_ESLINT_SUMMARY_RE = re.compile(r"[✖×]\s*\d+\s+problems?\s*\(\s*\d+\s+errors?", re.IGNORECASE)
_BUILDKIT_PROCESS_FAIL_RE = re.compile(
    r'process\s+"(?:/bin/)?(?:ba)?sh\s+-c\s+(?P<cmd>.+?)"\s+did not complete successfully',
    re.IGNORECASE,
)
_PKG_INSTALL_CMD_RE = re.compile(
    r"\b(?:npm\s+(?:ci|install|i)\b|pnpm\s+(?:install|i)\b|yarn\s+install\b|"
    r"(?:uv\s+)?pip\s+install\b|poetry\s+install\b|apt-get\s+install\b|"
    r"cargo\s+fetch\b|bundle\s+install\b|composer\s+install\b)",
    re.IGNORECASE,
)
_JS_BUILD_CMD_RE = re.compile(
    r"\b(?:pnpm\s+(?:run\s+)?build|npm\s+run\s+build|yarn\s+(?:run\s+)?build|next\s+build|vite\s+build)\b",
    re.IGNORECASE,
)
_INSTALL_ERROR_TOKENS: tuple[str, ...] = (
    "eresolve",
    "etarget",
    "enotfound",
    "err_pnpm_no_matching_version",
    "err_pnpm_fetch_",
    "err_pnpm_peer_",
    "err_pnpm_workspace_pkg_not_found",
    "no matching distribution",
    "resolutionimpossible",
    "could not find a version",
    "unable to locate package",
    "has no installation candidate",
    "could not resolve dependency",
    "could not satisfy dependencies",
    "failed building wheel for",
    "failed to download",
    "bb_pip_install.py",
)


def scrub_diagnostic_text(text: str, *, secret_values: Sequence[str] = ()) -> str:
    """Remove secret values, embedded credentials, and internal host paths from diagnostics."""
    cleaned = mask_secrets(text, secret_values)
    cleaned = _URI_CREDS_RE.sub(r"\1<redacted>@", cleaned)
    cleaned = _HOST_PATH_RE.sub("<workspace>", cleaned)
    return cleaned.strip()


_SUGGESTIONS: dict[str, tuple[str, str]] = {
    "repo_not_found": (
        "repo_config",
        "Verify the repository URL and branch name exist and are spelled correctly.",
    ),
    "repo_private": (
        "user_actionable",
        "Provide a read-only Personal Access Token or enable private repo access for this session.",
    ),
    "repo_too_large": (
        "user_actionable",
        "Select a smaller repository or sub-directory, or increase MAX_REPO_SIZE_MB on this host.",
    ),
    "unsupported_provider": (
        "repo_config",
        "Only supported HTTPS GitHub/GitLab/Bitbucket/Gitea URLs (without local or private IPs) are accepted.",
    ),
    "unsupported_stack": (
        "user_actionable",
        "Retry with overrides (set start_cmd, build_cmd, root_subdir, or port) or add a .branchbox.yml.",
    ),
    "unsupported_version": (
        "user_actionable",
        "Override language runtime version or Dockerfile base image via Session Overrides or .branchbox.yml.",
    ),
    "ambiguous_app": (
        "user_actionable",
        "Multiple runnable apps were found in this repository. Pick target subdir(s) or app profile and relaunch.",
    ),
    "missing_env": (
        "user_actionable",
        "Supply the missing environment key(s) in Session Overrides (or update .env.example defaults) and retry.",
    ),
    "missing_backing_service": (
        "user_actionable",
        "Enable the required backing service (postgres/mysql/redis/mongo) in Session Overrides and retry.",
    ),
    "unsupported_compose_feature": (
        "repo_config",
        "Remove privileged/host-network/host-bind mounts from docker-compose.yml or configure .branchbox.yml.",
    ),
    "typescript_error": (
        "repo_config",
        "Fix the TypeScript compilation error or retry in fast preview mode / override build_cmd.",
    ),
    "eslint_error": (
        "repo_config",
        "Fix the ESLint error reported during build or retry in fast preview mode / override build_cmd.",
    ),
    "lockfile_mismatch": (
        "repo_config",
        "Update the outdated lockfile (pnpm-lock.yaml / package-lock.json) or retry with relaxed install flags.",
    ),
    "build_oom": (
        "capacity",
        "Build exceeded available memory (OOM). Retry with resource_profile='large' or 'polyglot_ml'.",
    ),
    "build_failed": (
        "repo_config",
        "Check build logs below. You can retry with custom build_cmd, apt_pkgs, or Dockerfile target overrides.",
    ),
    "dependency_failed": (
        "repo_config",
        "Package installation failed. Check lockfiles/version pins or retry with custom build_cmd/apt_pkgs.",
    ),
    "egress_blocked": (
        "platform",
        "Dependency download hit an unallowlisted host in build-egress-proxy. Retry or add host to egress allowlist.",
    ),
    "build_timeout": (
        "capacity",
        "Image build exceeded the build timeout. Use a lighter subdir/service override or increase build timeout.",
    ),
    "startup_failed": (
        "repo_config",
        "Container exited during startup. Check logs and verify start_cmd, port, and required environment variables.",
    ),
    "python_circular_import": (
        "repo_config",
        "Python circular import detected. Move one import inside a function or break the shared module cycle.",
    ),
    "python_runtime_error": (
        "repo_config",
        "Python import or runtime error occurred during startup. Install missing dependencies or fix the failing file and line.",
    ),
    "missing_binary_or_command": (
        "repo_config",
        "Required executable or startup command is missing (exit status 127). Verify compilation and configure build_cmd/start_cmd overrides.",
    ),
    "port_not_found": (
        "user_actionable",
        "No listening HTTP port matched. Retry with an explicit port, start_cmd, or healthcheck override.",
    ),
    "health_timeout": (
        "user_actionable",
        "Service did not respond on its health check before timeout. Override healthcheck path/status or startup timeout.",
    ),
    "loopback_bind": (
        "user_actionable",
        "App bound only to 127.0.0.1 instead of 0.0.0.0. Retry with '--host 0.0.0.0' or enable loopback forwarder.",
    ),
    "container_exited": (
        "repo_config",
        "Running process exited unexpectedly. Inspect runtime logs and restart or retry with overrides.",
    ),
    "oom_killed": (
        "capacity",
        "Sandbox exceeded its memory budget (OOM). Retry with resource_profile='large' or 'polyglot_ml'.",
    ),
    "restart_failed": (
        "platform",
        "Branch restart did not recover cleanly. Relaunch the session to build a fresh container.",
    ),
    "quota_exceeded": (
        "capacity",
        "Session hourly rate limit reached. Wait until the reset window or delete unused sessions.",
    ),
    "capacity_exceeded": (
        "capacity",
        "Host sandbox capacity is full. Wait briefly or delete idle sessions before retrying.",
    ),
    "cancelled": (
        "cancelled",
        "Provisioning was cancelled while the orchestrator restarted or stopped. Relaunch to retry.",
    ),
    "invalid_config": (
        "user_actionable",
        "Fix invalid fields in .branchbox.yml or session overrides and try again.",
    ),
    "docker_error": (
        "platform",
        "Docker daemon or policy proxy returned an error. Retry shortly; contact admin if persistent.",
    ),
    "provision_failed": (
        "platform",
        "Unexpected provisioning error. Copy diagnostics below and retry or inspect orchestrator logs.",
    ),
}


@dataclass(frozen=True)
class BuildFailureAnalysis:
    detail: DiagnosticDetail
    offending_file: str | None = None
    offending_line: str | None = None


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BUILDKIT_PROGRESS_CHROME_RE = re.compile(
    r"^(?:#\d+\s+(?:\d+\.\d+\s+(?:DONE|CACHED|sha256:[0-9a-f]+)|\[[^\]]+\]\s*(?:DONE\s+[\d.]+s)?|DONE\s+[\d.]+s|transferring\s+|loading\s+)|-+$|Dockerfile:$)",
    re.IGNORECASE,
)


def _strip_buildkit_prefix(line: str) -> str:
    no_ansi = _ANSI_ESCAPE_RE.sub("", line)
    return _BUILDKIT_STEP_PREFIX_RE.sub("", no_ansi).strip()


def extract_buildctl_error_tail(
    lines: Sequence[str],
    *,
    limit: int = 40,
    secret_values: Sequence[str] = (),
) -> list[str]:
    """Keep up to `limit` meaningful scrubbed build/compiler lines, stripping BuildKit progress noise."""
    cleaned: list[str] = []
    for raw in lines:
        if not raw:
            continue
        stripped_ansi = _ANSI_ESCAPE_RE.sub("", raw).strip()
        if not stripped_ansi or _BUILDKIT_PROGRESS_CHROME_RE.match(stripped_ansi):
            continue
        line = _strip_buildkit_prefix(stripped_ansi)
        if not line or _BUILDKIT_PROGRESS_CHROME_RE.match(line):
            continue
        safe = scrub_diagnostic_text(line, secret_values=secret_values)
        if safe:
            cleaned.append(safe)
    return cleaned[-limit:]


def _clean_file_ref(raw_path: str) -> str:
    cleaned = raw_path.strip()
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _extract_typescript_context(lines: Sequence[str]) -> tuple[str | None, str | None, int | None]:
    """Return (offending_file, snippet, line_idx) if a TypeScript compile error is found."""
    for idx in range(len(lines) - 1, -1, -1):
        clean = _strip_buildkit_prefix(lines[idx])
        if _TS_CODE_RE.search(clean):
            file_match = _TS_FILE_LOC_RE.search(clean)
            if not file_match:
                for back in range(1, min(4, idx + 1)):
                    prev_clean = _strip_buildkit_prefix(lines[idx - back])
                    file_match = _TS_FILE_LOC_RE.search(prev_clean)
                    if file_match:
                        break
            offending_file = _clean_file_ref(file_match.group("file")) if file_match else None
            return offending_file, clean, idx

    has_failed_compile = any("failed to compile" in _strip_buildkit_prefix(ln).lower() for ln in lines)
    for idx in range(len(lines) - 1, -1, -1):
        clean = _strip_buildkit_prefix(lines[idx])
        if _NEXT_TYPE_ERR_RE.search(clean):
            file_match = None
            file_line = ""
            for back in range(1, min(5, idx + 1)):
                prev_clean = _strip_buildkit_prefix(lines[idx - back])
                candidate = _TS_FILE_LOC_RE.search(prev_clean)
                if candidate:
                    file_match = candidate
                    file_line = prev_clean
                    break
            if has_failed_compile or file_match is not None:
                offending_file = _clean_file_ref(file_match.group("file")) if file_match else None
                snippet = f"{file_line} — {clean}" if file_line else clean
                return offending_file, snippet, idx
    return None, None, None


def _extract_eslint_context(lines: Sequence[str]) -> tuple[str | None, str | None, int | None]:
    """Return (offending_file, snippet, line_idx) if an ESLint build/lint failure is found."""
    has_failed_compile = any("failed to compile" in _strip_buildkit_prefix(ln).lower() for ln in lines)
    for idx in range(len(lines) - 1, -1, -1):
        clean = _strip_buildkit_prefix(lines[idx])
        if _ESLINT_RULE_LINE_RE.match(clean):
            offending_file: str | None = None
            for back in range(1, min(4, idx + 1)):
                prev = _strip_buildkit_prefix(lines[idx - back])
                if prev and ("/" in prev or prev.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs"))):
                    offending_file = _clean_file_ref(prev.split(":", 1)[0])
                    break
            return offending_file, clean, idx
        low = clean.lower()
        if "eslint" in low and "ignoreduringbuilds" not in low:
            if (
                has_failed_compile
                or "parsing error" in low
                or "eslint error" in low
                or "need to disable some eslint rules" in low
            ):
                return None, clean, idx
        if _ESLINT_SUMMARY_RE.search(clean):
            return None, clean, idx
    return None, None, None


def _extract_lockfile_context(lines: Sequence[str]) -> tuple[str | None, int | None]:
    for idx in range(len(lines) - 1, -1, -1):
        clean = _strip_buildkit_prefix(lines[idx])
        low = clean.lower()
        if "err_pnpm_outdated_lockfile" in low:
            return clean, idx
        if "can only install packages when your package.json and package-lock.json" in low:
            return clean, idx
        if "your lockfile needs to be updated" in low:
            return clean, idx
        if "eusage" in low and any(tok in low for tok in ("npm ci", "lock", "sync")):
            return clean, idx
        if "frozen-lockfile" in low and any(tok in low for tok in ("outdated", "lockfile", "err_pnpm", "needs to be updated")):
            return clean, idx
    return None, None


def _extract_build_oom_context(lines: Sequence[str]) -> tuple[str | None, int | None]:
    for idx in range(len(lines) - 1, -1, -1):
        clean = _strip_buildkit_prefix(lines[idx])
        low = clean.lower()
        if "javascript heap out of memory" in low:
            return clean, idx
        if "allocation failed" in low and "fatal error" in low:
            return clean, idx
        if re.search(r"(?:^|[:\s])Killed(?:\s|$|!)", clean) or _OOM_PATTERN.search(low):
            return clean, idx
    return None, None


def _is_install_step_failure(lines: Sequence[str], lower: str) -> tuple[bool, str | None, int | None]:
    """Return True only when an actual package manager install step failed."""
    for idx in range(len(lines) - 1, -1, -1):
        clean = _strip_buildkit_prefix(lines[idx])
        low = clean.lower()
        if any(tok in low for tok in _INSTALL_ERROR_TOKENS):
            return True, clean, idx
        proc_match = _BUILDKIT_PROCESS_FAIL_RE.search(clean)
        if proc_match:
            failed_cmd = proc_match.group("cmd")
            if _PKG_INSTALL_CMD_RE.search(failed_cmd) and not _JS_BUILD_CMD_RE.search(failed_cmd):
                return True, clean, idx
        if "npm err!" in low or "npm error " in low:
            # Exclude lifecycle failures from JS build scripts (e.g. `pnpm/npm run build`).
            if (
                "lifecycle script" not in low
                and "run build" not in low
                and any(tok in lower for tok in ("npm ci", "npm install", "eresolve", "etarget", "enotfound", "404 not found"))
            ):
                return True, clean, idx
        if ("pnpm install" in low or "yarn install" in low) and (
            "err_pnpm" in lower or "error" in low or "failed" in low
        ):
            if not _JS_BUILD_CMD_RE.search(clean):
                return True, clean, idx
    if any(tok in lower for tok in _INSTALL_ERROR_TOKENS):
        return True, None, None
    return False, None, None


def _slice_relevant_tail(safe_lines: Sequence[str], focus_idx: int | None, *, limit: int = 40) -> list[str]:
    if not safe_lines:
        return []
    if focus_idx is None or focus_idx < 0 or focus_idx >= len(safe_lines):
        return list(safe_lines[-limit:])
    start = max(0, focus_idx - 12)
    end = min(len(safe_lines), focus_idx + (limit - 12))
    if end - start < limit and start > 0:
        start = max(0, end - limit)
    return list(safe_lines[start:end])


def _classify_build_failure(
    safe_msg: str,
    scan_lines: Sequence[str],
) -> tuple[str, str, str | None, str | None, int | None]:
    """Return (code, summary, offending_file, offending_line, focus_idx) for a BuildError."""
    haystack = f"{safe_msg}\n" + "\n".join(scan_lines)
    lower = haystack.lower()
    all_lines = [*scan_lines, safe_msg] if safe_msg else list(scan_lines)

    if any(k in lower for k in ("timed out", "timeout", "deadline exceeded")):
        return "build_timeout", safe_msg, None, None, None
    if _has_explicit_backing_service_failure(haystack):
        return "missing_backing_service", safe_msg, None, None, None
    if any(
        k in lower
        for k in (
            "403 forbidden",
            "proxy blocked",
            "egress",
            "tunnel connection failed",
            "could not resolve host",
            "temporary failure in name resolution",
        )
    ):
        return "egress_blocked", safe_msg, None, None, None

    oom_line, oom_idx = _extract_build_oom_context(all_lines)
    if oom_line is not None:
        summary = f"Build out of memory (OOM): {oom_line}"
        return "build_oom", summary, None, oom_line, oom_idx

    if _has_python_circular_import(haystack):
        py_file, py_line, py_idx = _extract_py_traceback_loc("\n".join(all_lines))
        loc_desc = f" in {py_file}:{py_line}" if py_file and py_line else (f" in {py_file}" if py_file else "")
        return "python_circular_import", f"Python circular import detected{loc_desc}", py_file, None, py_idx

    if _has_python_runtime_error(haystack):
        py_file, py_line, py_idx = _extract_py_traceback_loc("\n".join(all_lines))
        mod_match = re.search(r"No module named\s+['\"]([^'\"]+)['\"]", haystack)
        if mod_match:
            summary = f"Missing Python module '{mod_match.group(1)}'" + (f" ({py_file}:{py_line})" if py_file and py_line else "")
        elif py_file and py_line:
            summary = f"Python error in {py_file}:{py_line}"
        else:
            summary = safe_msg
        return "python_runtime_error", summary, py_file, None, py_idx

    ts_file, ts_snippet, ts_idx = _extract_typescript_context(all_lines)
    if ts_snippet is not None:
        summary = (
            f"TypeScript error in {ts_file}: {ts_snippet}"
            if ts_file
            else f"TypeScript error: {ts_snippet}"
        )
        return "typescript_error", summary, ts_file, ts_snippet, ts_idx

    eslint_file, eslint_snippet, eslint_idx = _extract_eslint_context(all_lines)
    if eslint_snippet is not None:
        summary = (
            f"ESLint error in {eslint_file}: {eslint_snippet}"
            if eslint_file
            else f"ESLint error: {eslint_snippet}"
        )
        return "eslint_error", summary, eslint_file, eslint_snippet, eslint_idx

    if _has_missing_binary_or_command(haystack):
        return "missing_binary_or_command", safe_msg, None, None, None

    lock_line, lock_idx = _extract_lockfile_context(all_lines)
    if lock_line is not None:
        return "lockfile_mismatch", f"Lockfile mismatch: {lock_line}", None, lock_line, lock_idx

    if any(
        k in lower
        for k in (
            "unsupported engine",
            "unsupported python",
            "unsupported node",
            "does not match runtime",
            "err_pnpm_unsupported_engine",
        )
    ):
        return "unsupported_version", safe_msg, None, None, None

    is_dep_fail, dep_line, dep_idx = _is_install_step_failure(all_lines, lower)
    if is_dep_fail:
        summary = f"Package installation failed: {dep_line}" if dep_line else safe_msg
        return "dependency_failed", summary, None, dep_line, dep_idx

    return "build_failed", safe_msg, None, None, None


def analyze_failure(
    exc: BaseException,
    *,
    failing_stage: str = "provision",
    logs: Sequence[str] = (),
    secret_values: Sequence[str] = (),
    explicit_code: str | None = None,
) -> BuildFailureAnalysis:
    """Classify a failure exception and logs into a DiagnosticDetail plus offending file/line context."""
    raw_msg = str(exc) or exc.__class__.__name__
    safe_msg = scrub_diagnostic_text(raw_msg, secret_values=secret_values)
    exc_tail = tuple(getattr(exc, "error_tail", ()) or ())
    merged_logs = [*logs, *exc_tail] if exc_tail and not logs else list(logs)
    safe_scan = extract_buildctl_error_tail(merged_logs[-160:], limit=80, secret_values=secret_values)
    if not safe_scan:
        safe_scan = [
            scrub_diagnostic_text(line, secret_values=secret_values)
            for line in merged_logs[-80:]
            if line and line.strip()
        ]
    safe_tail = list(safe_scan[-40:])
    haystack = f"{safe_msg}\n" + "\n".join(safe_scan)
    lower = haystack.lower()

    code = explicit_code or getattr(exc, "error_code", None)
    stage = getattr(exc, "failing_stage", None) or failing_stage
    summary = safe_msg
    offending_file: str | None = None
    offending_line: str | None = None

    if not code:
        exc_name = exc.__class__.__name__
        if isinstance(exc, asyncio.CancelledError):
            code = "cancelled"
        elif "BranchboxConfigError" in exc_name:
            code = "invalid_config"
            stage = "detect"
        elif "ComposeTranslationError" in exc_name:
            code = "unsupported_compose_feature"
            stage = "detect"
        elif "GitProviderError" in exc_name:
            if any(k in lower for k in ("404", "not found", "does not exist")):
                code = "repo_not_found"
            elif any(k in lower for k in ("401", "403", "private", "authentication", "token")):
                code = "repo_private"
            elif any(k in lower for k in ("too large", "max_repo_size", "size limit")):
                code = "repo_too_large"
            elif any(k in lower for k in ("unsupported provider", "host is not allowed", "scheme")):
                code = "unsupported_provider"
            else:
                code = "repo_not_found"
            stage = "clone"
        elif "MigrationError" in exc_name:
            if _has_explicit_backing_service_failure(haystack):
                code = "missing_backing_service"
            elif _has_python_circular_import(haystack):
                code = "python_circular_import"
            elif _has_python_runtime_error(haystack):
                code = "python_runtime_error"
            else:
                code = "startup_failed"
            stage = "migrate"
        elif "BuildError" in exc_name:
            stage = "build"
            if any(
                tok in lower
                for tok in (
                    "c/c++ library or cli repo detected",
                    "c/c++ library or cli repository detected",
                    "no runnable web server found",
                )
            ):
                code = "unsupported_stack"
            else:
                code, summary, offending_file, offending_line, focus_idx = _classify_build_failure(
                    safe_msg, safe_scan
                )
                if focus_idx is not None and focus_idx < len(safe_scan):
                    safe_tail = _slice_relevant_tail(safe_scan, focus_idx)
        elif "PolyglotStartupError" in exc_name or "SandboxStartupError" in exc_name or "DeployStartupError" in exc_name:
            stage = "health_probe"
            if _has_python_circular_import(haystack):
                code = "python_circular_import"
                py_file, py_line, _ = _extract_py_traceback_loc(haystack)
                if py_file:
                    offending_file = py_file
                    summary = f"Python circular import detected in {py_file}" + (f":{py_line}" if py_line else "")
            elif _has_python_runtime_error(haystack):
                code = "python_runtime_error"
                py_file, py_line, _ = _extract_py_traceback_loc(haystack)
                if py_file:
                    offending_file = py_file
                mod_match = re.search(r"No module named\s+['\"]([^'\"]+)['\"]", haystack)
                if mod_match:
                    summary = f"Missing Python module '{mod_match.group(1)}'" + (f" ({py_file}:{py_line})" if py_file and py_line else "")
                elif py_file and py_line:
                    summary = f"Python runtime error in {py_file}:{py_line}"
            elif _has_missing_binary_or_command(haystack):
                code = "missing_binary_or_command"
            elif any(k in lower for k in ("only listening on 127.0.0.1", "must listen on 0.0.0.0", "bound to localhost")):
                code = "loopback_bind"
            elif _OOM_PATTERN.search(lower):
                code = "oom_killed"
            elif any(k in lower for k in ("no listening tcp port", "port_not_found", "no web port")):
                code = "port_not_found"
            elif _has_explicit_backing_service_failure(haystack):
                code = "missing_backing_service"
            elif any(k in lower for k in ("missing env", "environment variable", "secret", "key must be set")):
                code = "missing_env"
            elif any(k in lower for k in ("timed out", "health", "not become ready")):
                code = "health_timeout"
            elif "crashed repeatedly" in safe_msg.lower() or "entered fatal state" in safe_msg.lower():
                code = "startup_failed"
            else:
                code = "startup_failed"
        elif isinstance(exc, APIError):
            code = "docker_error"
            stage = "start"
        else:
            code = "provision_failed"

    category, hint = _SUGGESTIONS.get(
        code,
        ("platform", "Inspect logs and retry or adjust configuration overrides."),
    )
    detail = DiagnosticDetail(
        error_code=code,
        failing_stage=stage,
        category=category,  # type: ignore[arg-type]
        summary=summary[:500],
        suggested_action=hint,
        retryable_with_overrides=code in RETRYABLE_WITH_OVERRIDES_CODES,
        log_tail=safe_tail,
        **classify_build_error(haystack),
    )
    return BuildFailureAnalysis(
        detail=detail,
        offending_file=offending_file,
        offending_line=offending_line,
    )


def classify_failure(
    exc: BaseException,
    *,
    failing_stage: str = "provision",
    logs: Sequence[str] = (),
    secret_values: Sequence[str] = (),
    explicit_code: str | None = None,
) -> DiagnosticDetail:
    """Classify a failure exception and log tail into a safe C8 DiagnosticDetail."""
    return analyze_failure(
        exc,
        failing_stage=failing_stage,
        logs=logs,
        secret_values=secret_values,
        explicit_code=explicit_code,
    ).detail
