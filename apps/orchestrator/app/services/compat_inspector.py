from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from redis.asyncio import Redis

from app.config import Settings
from app.schemas import (
    CompatibilityReport,
    CompatTier,
    MonorepoAppCandidate,
    PreviewMode,
    SessionOverrides,
)
from app.services.backing_services import detect_backing_requirements
from app.services.builder import BuildError, shallow_clone_repo
from app.services.detector import BranchboxConfigError, detect_stack
from app.services.detectors.capabilities import (
    _read_text_safe,
    _walk_repo_files,
)
from app.services.env_hydrator import (
    ENV_EXAMPLE_CANDIDATES,
    _is_placeholder,
    _strip_inline_comment,
    _strip_quotes,
    hydrate_env_file,
)
from app.services.github_service import (
    GitHubAPIError,
    ParsedGitHubRepo,
    check_repo_preflight,
    fetch_branches,
    validate_branch_name,
    verify_branches_exist,
)

DETECTOR_CACHE_VERSION = "v2"
logger = logging.getLogger("branchbox.compat_inspector")

_EXTERNAL_CREDENTIAL_KEY_RE = re.compile(
    r"(?:API_KEY|ACCESS_KEY|SECRET_KEY|CLIENT_ID|CLIENT_SECRET|OAUTH|WEBHOOK|SMTP|SENDGRID|STRIPE|OPENAI|ANTHROPIC|GEMINI|TWILIO|AWS_|GCP_|AZURE_|SENTRY_DSN)",
    re.IGNORECASE,
)

_UNSAFE_COMPOSE_KEYS = {
    "privileged",
    "cap_add",
    "devices",
    "pid",
    "ipc",
    "security_opt",
}


def _scan_monorepo_candidates(repo_dir: Path) -> list[MonorepoAppCandidate]:
    """Identify independent runnable app directories inside a monorepo."""
    candidates: list[MonorepoAppCandidate] = []
    seen_paths: set[str] = set()
    search_dirs: list[Path] = []

    for top_name in ("apps", "packages", "services"):
        base = repo_dir / top_name
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    search_dirs.append(child)

    for named in ("frontend", "backend", "api", "web", "server", "client", "ui", "app", "worker"):
        d = repo_dir / named
        if d.is_dir():
            search_dirs.append(d)

    # Also inspect direct subdirs that hold known project manifests
    manifest_markers = (
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "go.mod",
        "Cargo.toml",
        "Gemfile",
        "composer.json",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "mix.exs",
        "pubspec.yaml",
    )
    for child in sorted(repo_dir.iterdir()):
        if not child.is_dir() or child.name.startswith(".") or child.name in {"node_modules", "dist", "build", "venv", ".venv"}:
            continue
        if any((child / m).is_file() for m in manifest_markers) or any(child.glob("*.csproj")):
            if child not in search_dirs:
                search_dirs.append(child)

    for cand_dir in search_dirs[:24]:
        rel = cand_dir.relative_to(repo_dir).as_posix()
        if rel in seen_paths:
            continue
        seen_paths.add(rel)

        language = "unknown"
        framework: str | None = None
        port: int | None = None
        start_cmd: str | None = None

        pkg_json = cand_dir / "package.json"
        if pkg_json.is_file():
            language = "node"
            port = 3000
            try:
                data = json.loads(pkg_json.read_text(encoding="utf-8", errors="ignore"))
                deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
                scripts = data.get("scripts") or {}
                for fw in ("next", "vite", "astro", "nuxt", "express", "fastify", "nestjs"):
                    if fw in deps or f"@{fw}/core" in deps:
                        framework = fw
                        break
                if "start" in scripts:
                    start_cmd = "npm start"
                elif "dev" in scripts:
                    start_cmd = "npm run dev"
            except Exception as exc:
                logger.debug("Skipping unreadable %s: %s", pkg_json, exc)
        elif (cand_dir / "pyproject.toml").is_file() or (cand_dir / "requirements.txt").is_file():
            language = "python"
            port = 8000
        elif (cand_dir / "go.mod").is_file():
            language = "go"
            port = 3000
        elif (cand_dir / "Cargo.toml").is_file():
            language = "rust"
            port = 3000
        elif (cand_dir / "Gemfile").is_file():
            language = "ruby"
            port = 3000
        elif (cand_dir / "composer.json").is_file():
            language = "php"
            port = 8000
        elif (cand_dir / "pom.xml").is_file() or (cand_dir / "build.gradle").is_file() or (cand_dir / "build.gradle.kts").is_file():
            language = "java"
            port = 8080
        elif (cand_dir / "mix.exs").is_file():
            language = "elixir"
            port = 4000
        elif any(cand_dir.glob("*.csproj")):
            language = "dotnet"
            port = 8080
        elif (cand_dir / "pubspec.yaml").is_file():
            language = "dart"
            port = 8080
        else:
            continue

        candidates.append(
            MonorepoAppCandidate(
                path=rel,
                name=cand_dir.name,
                language=language,
                port=port,
                framework=framework,
                start_cmd=start_cmd,
            )
        )
    return candidates


def _inspect_env_placeholders(
    repo_dir: Path,
    *,
    env_override_keys: set[str],
    backing_kinds: set[str],
) -> list[str]:
    """Return keys from .env.example whose sample values are placeholders needing attention."""
    missing: list[str] = []
    for fname in ENV_EXAMPLE_CANDIDATES:
        path = repo_dir / fname
        if not path.is_file():
            continue
        for raw_line in _read_text_safe(path).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                continue
            key, val_raw = line.split("=", 1)
            key = key.strip()
            if not key or key in env_override_keys:
                continue
            val = _strip_inline_comment(val_raw.strip())
            if not _is_placeholder(val):
                continue
            upper = key.upper()
            # Backing DB/Redis/Mongo keys or localhost PORT/SECRET are auto-synthesized cleanly
            if upper in {"PORT", "HOST", "HOSTNAME"}:
                continue
            if "REDIS" in upper and "redis" in backing_kinds:
                continue
            if "MONGO" in upper and "mongo" in backing_kinds:
                continue
            if "MYSQL" in upper and "mysql" in backing_kinds:
                continue
            if ("DATABASE" in upper or "POSTGRES" in upper or "PG" in upper) and backing_kinds:
                continue
            if _EXTERNAL_CREDENTIAL_KEY_RE.search(key) or _strip_quotes(val) == "":
                if key not in missing:
                    missing.append(key)
        break
    return missing


def _inspect_compose_unsupported(repo_dir: Path) -> list[str]:
    """Quick check for disallowed/unsupported docker-compose features during preflight."""
    import yaml

    reasons: list[str] = []
    for name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        path = repo_dir / name
        if not path.is_file():
            continue
        try:
            data = yaml.safe_load(_read_text_safe(path))
        except Exception as exc:
            logger.debug("Skipping unreadable compose %s: %s", path, exc)
            continue
        if not isinstance(data, dict):
            continue
        services = data.get("services")
        if not isinstance(services, dict):
            continue
        for svc_name, svc_cfg in services.items():
            if not isinstance(svc_cfg, dict):
                continue
            for bad in _UNSAFE_COMPOSE_KEYS:
                if svc_cfg.get(bad):
                    reasons.append(f"Compose service '{svc_name}' uses unsupported security-sensitive '{bad}'.")
            if str(svc_cfg.get("network_mode") or "").lower() == "host":
                reasons.append(f"Compose service '{svc_name}' requests disallowed 'network_mode: host'.")
            vols = svc_cfg.get("volumes")
            if isinstance(vols, list):
                for vol in vols:
                    if isinstance(vol, str) and ":" in vol:
                        host_part = vol.split(":", 1)[0].strip()
                        if host_part.startswith("/") or host_part.startswith("./") or host_part.startswith(".."):
                            if "/var/run/docker.sock" in vol:
                                reasons.append(f"Compose service '{svc_name}' mounts Docker socket, which is disallowed.")
                            else:
                                reasons.append(
                                    f"Compose service '{svc_name}' binds host path '{host_part}'; only tmpfs/named ephemeral volumes run inside sandboxes."
                                )
        break
    return reasons


async def _git_ls_remote_sha(clone_url: str, branch: str, *, token: str = "") -> str | None:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    cmd = ["git"]
    if token and clone_url.startswith("https://github.com/"):
        import base64

        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        cmd.extend(["-c", f"http.extraHeader=Authorization: Basic {basic}"])
    cmd.extend(["ls-remote", "--heads", "--tags", clone_url, branch])
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=12.0)
        if proc.returncode != 0:
            return None
        for line in stdout_b.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t", 1)
            if len(parts) == 2 and parts[0].strip():
                return parts[0].strip()
    except Exception:
        return None
    return None


def analyze_cloned_repo(
    repo_dir: Path,
    *,
    parsed: ParsedGitHubRepo,
    branch: str,
    commit_sha: str | None = None,
    provider: str = "github",
    overrides: SessionOverrides | None = None,
    default_preview_mode: PreviewMode = "fast",
) -> CompatibilityReport:
    """Analyze a cloned repo tree on disk and produce a C0 CompatibilityReport."""
    hydration = hydrate_env_file(repo_dir, write_file=False)
    backing_reqs = detect_backing_requirements(repo_dir, hydration.hydrated_vars)
    backing_kinds = set(backing_reqs.requested_kinds)
    monorepo_apps = _scan_monorepo_candidates(repo_dir)
    compose_reasons = _inspect_compose_unsupported(repo_dir)
    has_branchbox_yml = (repo_dir / ".branchbox.yml").is_file() or (repo_dir / ".branchbox.yaml").is_file()
    has_dockerfile = (repo_dir / "Dockerfile").is_file() or (repo_dir / "dockerfile").is_file()
    has_compose = any((repo_dir / n).is_file() for n in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"))

    unsupported_reasons: list[str] = []
    warnings: list[str] = []
    suggested_overrides: dict[str, Any] = {}
    error_code: str | None = None

    try:
        stack = detect_stack(repo_dir, overrides=overrides, default_preview_mode=default_preview_mode)
    except BranchboxConfigError as exc:
        unsupported_reasons.append(str(exc))
        return CompatibilityReport(
            repo_url=parsed.canonical_url,
            provider=provider,
            owner=parsed.owner,
            repo_name=parsed.repo,
            branch=branch,
            commit_sha=commit_sha,
            tier="C",
            confidence=0.2,
            monorepo_apps=monorepo_apps,
            backing_services=sorted(backing_kinds),
            hydrated_env_keys=sorted(hydration.hydrated_vars.keys()),
            has_branchbox_yml=has_branchbox_yml,
            has_dockerfile=has_dockerfile,
            has_compose_file=has_compose,
            unsupported_reasons=unsupported_reasons,
            warnings=warnings,
            error_code="invalid_config",
        )

    for b in stack.declared_backing_services:
        backing_kinds.add(b.kind)

    override_env_keys = set(overrides.env_overrides.keys()) if overrides else set()
    missing_env = _inspect_env_placeholders(
        repo_dir,
        env_override_keys=override_env_keys,
        backing_kinds=backing_kinds,
    )

    files = _walk_repo_files(repo_dir, max_depth=3, max_files=300)
    has_any_code = bool(stack.languages) or bool(files)
    suggested_ports: list[int] = []
    for svc in stack.services:
        if svc.port and svc.port not in suggested_ports:
            suggested_ports.append(svc.port)
        for p in svc.secondary_ports:
            if p not in suggested_ports:
                suggested_ports.append(p)
    if not suggested_ports and stack.primary_web_port:
        suggested_ports.append(stack.primary_web_port)

    if compose_reasons and not has_branchbox_yml and not (overrides and (overrides.services or overrides.start_cmd)):
        warnings.extend(compose_reasons[:4])

    if backing_kinds:
        warnings.append(
            f"Auto-detected backing service requirement(s): {', '.join(sorted(backing_kinds))}."
        )

    if missing_env:
        warnings.append(
            f"Sample env file defines placeholder value(s) for: {', '.join(missing_env[:6])}."
        )
        suggested_overrides["env_overrides"] = {k: "" for k in missing_env[:8]}

    if len(monorepo_apps) >= 2 and not (overrides and (overrides.root_subdir or overrides.selected_apps)):
        warnings.append(
            f"Multiple app directories detected ({', '.join(a.path for a in monorepo_apps[:4])}); select target app(s) if needed."
        )
        suggested_overrides["selected_apps"] = [monorepo_apps[0].path]

    # Classify compatibility tier A / B / C
    tier: CompatTier = "A"
    confidence = 0.92
    if not has_any_code or (not stack.services and stack.mode != "native_dockerfile" and stack.mode != "static_html"):
        tier = "C"
        confidence = 0.25
        error_code = "unsupported_stack"
        unsupported_reasons.append("No recognized language manifest, Dockerfile, Procfile, or static index.html found.")
        suggested_overrides.setdefault("start_cmd", "")
        suggested_overrides.setdefault("port", 3000)
    elif unsupported_reasons or (compose_reasons and stack.mode == "native_dockerfile" and len(compose_reasons) >= 2):
        tier = "C"
        confidence = 0.35
        error_code = error_code or "unsupported_compose_feature"
    elif len(monorepo_apps) >= 3 and not stack.services:
        tier = "C"
        confidence = 0.4
        error_code = "ambiguous_app"
        unsupported_reasons.append("Monorepo contains multiple services without a clear root entrypoint.")
    elif missing_env or compose_reasons or (len(monorepo_apps) >= 2 and not overrides):
        tier = "B"
        confidence = 0.72
    elif backing_kinds:
        tier = "B"
        confidence = 0.82
    elif has_branchbox_yml:
        tier = "A"
        confidence = 0.96

    # Build time estimate bands
    if stack.resource_profile in {"polyglot_ml", "ml"} or stack.has_ml:
        cold_band = (60, 180)
        warm_band = (15, 45)
    elif stack.mode == "static_html":
        cold_band = (5, 15)
        warm_band = (2, 8)
    elif stack.preview_mode == "fast" and stack.has_node and not stack.has_rust:
        cold_band = (10, 30)
        warm_band = (3, 10)
    elif stack.has_rust or stack.mode == "native_dockerfile":
        cold_band = (35, 120)
        warm_band = (8, 25)
    else:
        cold_band = (15, 50)
        warm_band = (4, 15)

    return CompatibilityReport(
        repo_url=parsed.canonical_url,
        provider=provider,
        owner=parsed.owner,
        repo_name=parsed.repo,
        branch=branch,
        commit_sha=commit_sha,
        tier=tier,
        confidence=round(confidence, 2),
        detected_mode=stack.mode,
        languages=stack.languages,
        runtime_versions=stack.runtime_versions,
        services=stack.services,
        monorepo_apps=monorepo_apps,
        suggested_ports=suggested_ports,
        backing_services=sorted(backing_kinds),
        hydrated_env_keys=sorted(hydration.hydrated_vars.keys()),
        missing_env_keys=missing_env,
        has_branchbox_yml=has_branchbox_yml,
        has_dockerfile=has_dockerfile,
        has_compose_file=has_compose,
        unsupported_reasons=unsupported_reasons,
        warnings=warnings,
        suggested_overrides=suggested_overrides,
        estimated_cold_build_seconds=cold_band,
        estimated_warm_build_seconds=warm_band,
        cached=False,
        error_code=error_code,
    )


async def inspect_repository(
    repo_url: str,
    *,
    settings: Settings,
    branch: str | None = None,
    overrides: SessionOverrides | None = None,
    token: str | None = None,
    redis_client: Redis | None = None,
) -> CompatibilityReport:
    """Fast preflight repo inspection (cached per commit for public repos)."""
    parsed = await check_repo_preflight(
        repo_url,
        sandbox_base_dir=settings.sandbox_base_dir,
        token=token or settings.github_token,
        max_repo_size_mb=settings.max_repo_size_mb,
        allow_local_fixtures=settings.allow_local_fixtures,
        redis_client=redis_client,
    )

    target_branch = validate_branch_name(branch) if branch else ""
    if not target_branch:
        if parsed.canonical_url.startswith("file://"):
            target_branch = "main"
        else:
            try:
                branches_resp = await fetch_branches(
                    repo_url,
                    token=token or settings.github_token,
                    max_repo_size_mb=settings.max_repo_size_mb,
                    redis_client=redis_client,
                )
                target_branch = branches_resp.default_branch or (
                    branches_resp.branches[0].name if branches_resp.branches else "main"
                )
            except Exception:
                target_branch = "main"
    else:
        await verify_branches_exist(
            parsed,
            [target_branch],
            token=token or settings.github_token,
            redis_client=redis_client,
        )

    eff_token = token or ""
    commit_sha = await _git_ls_remote_sha(parsed.canonical_url, target_branch, token=eff_token)

    # Cache ONLY public, non-override, non-fixture repo reports keyed cleanly by commit SHA
    cache_eligible = (
        redis_client is not None
        and not eff_token
        and overrides is None
        and not parsed.canonical_url.startswith("file://")
        and bool(commit_sha)
    )
    cache_key = ""
    if cache_eligible and commit_sha:
        cache_key = (
            f"branchbox:inspect:{parsed.owner.lower()}:{parsed.repo.lower()}:"
            f"{target_branch}:{commit_sha[:16]}:{DETECTOR_CACHE_VERSION}"
        )
        try:
            cached_raw = await redis_client.get(cache_key)  # type: ignore[union-attr]
            if cached_raw:
                report = CompatibilityReport.model_validate_json(cached_raw)
                return report.model_copy(update={"cached": True})
        except Exception as exc:
            logger.debug("Preflight inspect cache read skipped: %s", exc)

    scratch_dir = Path(tempfile.mkdtemp(prefix="bb-inspect-"))
    try:
        async def _noop_log(_line: str) -> None:
            return

        clone_target = scratch_dir / "repo"
        try:
            checked_sha = await shallow_clone_repo(
                parsed.canonical_url,
                target_branch,
                clone_target,
                _noop_log,
                timeout_seconds=min(30, settings.clone_timeout_seconds),
            )
        except BuildError as exc:
            raise GitHubAPIError(str(exc), status_code=422) from exc

        report = await asyncio.to_thread(
            analyze_cloned_repo,
            clone_target,
            parsed=parsed,
            branch=target_branch,
            commit_sha=checked_sha,
            overrides=overrides,
            default_preview_mode=settings.js_preview_mode,
        )
        if cache_eligible and cache_key and redis_client is not None:
            try:
                await redis_client.set(
                    cache_key,
                    report.model_dump_json(),
                    ex=settings.preflight_cache_ttl_seconds,
                )
            except Exception as exc:
                logger.debug("Preflight inspect cache write skipped: %s", exc)
        return report
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)
