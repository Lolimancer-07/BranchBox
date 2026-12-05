from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence

from docker.errors import APIError

from app.schemas import DiagnosticDetail
from app.services.env_hydrator import mask_secrets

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
    "build_failed",
    "dependency_failed",
    "egress_blocked",
    "build_timeout",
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


def classify_failure(
    exc: BaseException,
    *,
    failing_stage: str = "provision",
    logs: Sequence[str] = (),
    secret_values: Sequence[str] = (),
    explicit_code: str | None = None,
) -> DiagnosticDetail:
    """Classify a failure exception and log tail into a safe C8 DiagnosticDetail."""
    raw_msg = str(exc) or exc.__class__.__name__
    safe_msg = scrub_diagnostic_text(raw_msg, secret_values=secret_values)
    safe_tail = [
        scrub_diagnostic_text(line, secret_values=secret_values)
        for line in list(logs)[-15:]
        if line and line.strip()
    ]
    haystack = f"{safe_msg}\n" + "\n".join(safe_tail)
    lower = haystack.lower()

    code = explicit_code or getattr(exc, "error_code", None)
    stage = getattr(exc, "failing_stage", None) or failing_stage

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
            if any(k in lower for k in ("econnrefused", "could not connect", "connection refused", "database")):
                code = "missing_backing_service"
            else:
                code = "startup_failed"
            stage = "migrate"
        elif "BuildError" in exc_name:
            stage = "build"
            if any(k in lower for k in ("timed out", "timeout", "deadline exceeded")):
                code = "build_timeout"
            elif any(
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
                code = "egress_blocked"
            elif any(k in lower for k in ("unsupported engine", "unsupported python", "unsupported node", "does not match runtime")):
                code = "unsupported_version"
            elif any(
                k in lower
                for k in (
                    "pip install",
                    "npm err!",
                    "eresolve",
                    "no matching distribution",
                    "resolutionimpossible",
                    "could not find a version",
                    "failed to solve",
                    "npm ci",
                    "pnpm install",
                    "yarn install",
                    "cargo build",
                    "go: ",
                    "bundle install",
                    "composer install",
                    "mvn ",
                )
            ):
                code = "dependency_failed"
            else:
                code = "build_failed"
        elif "PolyglotStartupError" in exc_name or "SandboxStartupError" in exc_name:
            stage = "health_probe"
            if "crashed repeatedly" in safe_msg.lower() or "entered fatal state" in safe_msg.lower():
                code = "startup_failed"
            elif any(k in lower for k in ("only listening on 127.0.0.1", "must listen on 0.0.0.0", "bound to localhost")):
                code = "loopback_bind"
            elif _OOM_PATTERN.search(lower):
                code = "oom_killed"
            elif any(k in lower for k in ("no listening tcp port", "port_not_found", "no web port")):
                code = "port_not_found"
            elif any(k in lower for k in ("timed out", "health", "not become ready")):
                code = "health_timeout"
            elif any(k in lower for k in ("econnrefused", "database", "postgres", "redis", "mysql", "mongo")):
                code = "missing_backing_service"
            elif any(k in lower for k in ("missing env", "environment variable", "secret", "key must be set")):
                code = "missing_env"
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
    return DiagnosticDetail(
        error_code=code,
        failing_stage=stage,
        category=category,  # type: ignore[arg-type]
        summary=safe_msg[:500],
        suggested_action=hint,
        retryable_with_overrides=code in RETRYABLE_WITH_OVERRIDES_CODES,
        log_tail=safe_tail,
    )
