from __future__ import annotations

import asyncio
import hmac
import hashlib
from contextvars import ContextVar
import json
import logging
import os
import re
import secrets
import shutil
import socket
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

from aiohttp import ClientSession, ClientTimeout, web

_SAFE_REGISTRY_RE = re.compile(r"^[a-zA-Z0-9._-]+(?::\d{1,5})?$")
_SAFE_CACHE_KEY_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")
_ALLOWED_EXPORT_COMPRESSIONS = frozenset({"uncompressed", "gzip", "estargz", "zstd"})
_ALLOWED_CACHE_MODES = frozenset({"min", "max"})
_logger = logging.getLogger("branchbox.build_worker")
_secret_values: ContextVar[tuple[str, ...]] = ContextVar("build_secret_values", default=())


def redact_build_line(line: str) -> str:
    for value in sorted(_secret_values.get(), key=len, reverse=True):
        if value:
            line = line.replace(value, "[REDACTED]")
    return line


def railpack_prepare_command(context: Path, plan_dir: Path, meta: dict, secret_names: list[str]) -> list[str]:
    cmd = ["railpack", "prepare", str(context), "--plan-out", str(plan_dir / "railpack-plan.json"),
           "--info-out", str(plan_dir / "railpack-info.json"), "--error-missing-start"]
    for name in sorted(secret_names):
        cmd.extend(["--env", name])
    for key, flag in (("nix_build_cmd", "--build-cmd"), ("nix_start_cmd", "--start-cmd")):
        if meta.get(key):
            cmd.extend([flag, str(meta[key])])
    return cmd


def mount_recipe_secrets(context: Path, secret_names: list[str], digest: str) -> None:
    """Only BranchBox templates are rewritten. User Dockerfiles opt into mounts themselves."""
    mounts = " ".join(f"--mount=type=secret,id={key},env={key}" for key in sorted(secret_names))
    for df in (context / ".branchbox").glob("Dockerfile*"):
        source = df.read_text()
        # ARG is scoped to each stage and invalidates RUN cache when credentials rotate.
        source = re.sub(r"^(FROM .+)$", r"\1\nARG BB_SECRETS_HASH", source, flags=re.M)
        source = re.sub(r"^RUN ", f"RUN {mounts} ", source, flags=re.M)
        df.write_text(source)



def _normalize_export_compression(raw: str | None) -> str:
    mode = (raw or "").strip().lower()
    if not mode:
        return "uncompressed"
    if mode not in _ALLOWED_EXPORT_COMPRESSIONS:
        _logger.warning(
            "Unsupported BUILDKIT_EXPORT_COMPRESSION=%r; falling back to 'uncompressed'.",
            raw,
        )
        return "uncompressed"
    return mode


def _normalize_cache_mode(raw: str | None) -> str:
    mode = (raw or "").strip().lower()
    if not mode:
        return "min"
    if mode not in _ALLOWED_CACHE_MODES:
        _logger.warning(
            "Unsupported BUILDKIT_EXPORT_CACHE_MODE=%r; falling back to 'min'.",
            raw,
        )
        return "min"
    return mode


BUILD_CACHE_REGISTRY = os.environ.get("BUILD_CACHE_REGISTRY", "").strip()
BUILDKIT_IMPORT_CACHE = os.environ.get("BUILDKIT_IMPORT_CACHE", "true").strip().lower() in {"1", "true", "yes"}
BUILDKIT_EXPORT_CACHE = os.environ.get("BUILDKIT_EXPORT_CACHE", "false").strip().lower() in {"1", "true", "yes"}
BUILDKIT_EXPORT_CACHE_MODE = _normalize_cache_mode(os.environ.get("BUILDKIT_EXPORT_CACHE_MODE"))
BUILDKIT_EXPORT_COMPRESSION = _normalize_export_compression(os.environ.get("BUILDKIT_EXPORT_COMPRESSION"))
DOCKER_PULL_REGISTRY = os.environ.get("DOCKER_PULL_REGISTRY", "").strip()

BUILDKIT_ADDR = os.environ.get("BUILDKIT_ADDR", "tcp://buildkitd:1234")
DOCKER_PROXY_URL = os.environ.get("DOCKER_PROXY_URL", "http://docker-proxy:2375")
BUILD_EGRESS_PROXY_URL = os.environ.get("BUILD_EGRESS_PROXY_URL", "http://build-egress-proxy:3128")
BUILD_WORKER_TOKEN = os.environ.get("BUILD_WORKER_TOKEN", "").strip()
BUILD_WORKER_HOST = os.environ.get("BUILD_WORKER_HOST", "0.0.0.0")
BUILD_WORKER_PORT = int(os.environ.get("BUILD_WORKER_PORT", "8090"))
_STATIC_ARTIFACTS_DIR = Path("/tmp/bb-static-artifacts")
_SAFE_ARTIFACT_ID_RE = re.compile(r"^[a-f0-9]{16,40}$")


def _cleanup_expired_static_artifacts(max_age_seconds: float = 300.0) -> None:
    if not _STATIC_ARTIFACTS_DIR.is_dir():
        return
    cutoff = time.time() - max_age_seconds
    for item in _STATIC_ARTIFACTS_DIR.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink(missing_ok=True)
        except OSError:
            pass

REQUIRED_IGNORE_ENTRIES = (
    ".git",
    ".git/**",
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "*.pem",
    "*.key",
)

SECRET_ONLY_IGNORE_ENTRIES = (
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "*.pem",
    "*.key",
)


def _resolve_egress_proxy_url(raw_url: str) -> str:
    """Resolve the proxy hostname to its cluster IP because BuildKit RUN steps strip 127.0.0.11."""
    try:
        parsed = urlparse(raw_url)
        host = parsed.hostname
        if not host:
            return raw_url
        ip = socket.gethostbyname(host)
        netloc = f"{ip}:{parsed.port}" if parsed.port else ip
        return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    except OSError:
        return raw_url


_SYNTHETIC_DOCKERIGNORE_MARKER = "# branchbox-synthetic-dockerignore"
_AUGMENTED_DOCKERIGNORE_MARKER = "# branchbox-augmented-dockerignore"


def enforce_context_dockerignore(context_dir: Path, *, include_vcs: bool = False) -> None:
    """Guarantee .env and local secret files are excluded from BuildKit context."""
    dockerignore = context_dir / ".dockerignore"
    had_file = dockerignore.is_file()
    lines = dockerignore.read_text(encoding="utf-8", errors="replace").splitlines() if had_file else []
    existing = {ln.strip() for ln in lines}
    has_marker = (
        _SYNTHETIC_DOCKERIGNORE_MARKER in existing
        or _AUGMENTED_DOCKERIGNORE_MARKER in existing
    )
    required = SECRET_ONLY_IGNORE_ENTRIES if include_vcs else REQUIRED_IGNORE_ENTRIES
    additions = [entry for entry in required if entry not in existing]
    if "!.branchbox" not in existing:
        additions.append("!.branchbox")
    if "!.branchbox/**" not in existing:
        additions.append("!.branchbox/**")
    if not had_file:
        synthetic_entries = [".dockerignore", *additions]
        dockerignore.write_text(
            "\n".join([_SYNTHETIC_DOCKERIGNORE_MARKER, *synthetic_entries]) + "\n",
            encoding="utf-8",
        )
    elif additions:
        body = "\n".join(lines).rstrip("\n")
        extra = additions if has_marker else [_AUGMENTED_DOCKERIGNORE_MARKER, *additions]
        dockerignore.write_text((body + "\n" if body else "") + "\n".join(extra) + "\n", encoding="utf-8")


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    root = dest_dir.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            target = (root / member.name).resolve()
            if not target.is_relative_to(root) and target != root:
                raise ValueError(f"Tar entry escapes build context: {member.name}")
            if member.issym() or member.islnk():
                continue
        tf.extractall(root, filter="data")


def _is_authorized(request: web.Request) -> bool:
    if not BUILD_WORKER_TOKEN:
        return True
    auth = (request.headers.get("Authorization") or "").strip()
    if not auth.lower().startswith("bearer "):
        return False
    provided = auth[7:].strip()
    return hmac.compare_digest(provided, BUILD_WORKER_TOKEN)


async def _probe_registry(registry_host: str) -> bool:
    if not registry_host or not _SAFE_REGISTRY_RE.match(registry_host):
        return False
    try:
        async with ClientSession(timeout=ClientTimeout(total=1.5)) as session:
            async with session.get(f"http://{registry_host}/v2/") as resp:
                return resp.status in {200, 401}
    except Exception:
        return False


async def _registry_has_manifest(registry_host: str, image_path: str, tag: str = "latest") -> bool:
    try:
        async with ClientSession(timeout=ClientTimeout(total=1.5)) as session:
            async with session.head(
                f"http://{registry_host}/v2/{image_path}/manifests/{tag}",
                headers={"Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.v2+json"},
            ) as resp:
                return resp.status == 200
    except Exception:
        return False


def _build_registry_output_spec(
    ref: str,
    *,
    compression: str | None = None,
    registry_insecure: bool = True,
) -> str:
    """Build `buildctl --output` spec for local registry pushes.

    Omit `force-compression=true` with `uncompressed` so BuildKit keeps cached
    base layer digests intact while exporting new layers uncompressed.
    """
    comp = _normalize_export_compression(BUILDKIT_EXPORT_COMPRESSION if compression is None else compression)
    parts = [f"type=image,name={ref},push=true"]
    if registry_insecure:
        parts.append("registry.insecure=true")
    parts.append(f"compression={comp}")
    if comp == "zstd":
        parts.append("compression-level=1")
    return ",".join(parts)


def _build_registry_cache_import_spec(
    cache_ref: str,
    *,
    registry_insecure: bool = True,
) -> str:
    """Build `buildctl --import-cache` spec for local registry cache reuse."""
    parts = [f"type=registry,ref={cache_ref}"]
    if registry_insecure:
        parts.append("registry.insecure=true")
    return ",".join(parts)


def _build_registry_cache_export_spec(
    cache_ref: str,
    *,
    mode: str | None = None,
    registry_insecure: bool = True,
) -> str:
    """Build best-effort `buildctl --export-cache` spec compatible with `registry:2`."""
    effective_mode = _normalize_cache_mode(BUILDKIT_EXPORT_CACHE_MODE if mode is None else mode)
    parts = [f"type=registry,ref={cache_ref}", f"mode={effective_mode}"]
    if registry_insecure:
        parts.append("registry.insecure=true")
    parts.append("ignore-error=true")
    return ",".join(parts)


def _strip_export_cache_args(cmd: list[str]) -> list[str]:
    """Return a copy of a buildctl command without `--export-cache` flags."""
    cleaned: list[str] = []
    skip_next = False
    for tok in cmd:
        if skip_next:
            skip_next = False
            continue
        if tok == "--export-cache":
            skip_next = True
            continue
        if tok.startswith("--export-cache="):
            continue
        cleaned.append(tok)
    return cleaned


def _is_cache_export_error(err_lines: list[str], tail_lines: list[str]) -> bool:
    combined = "\n".join([*err_lines, *tail_lines]).lower()
    if any(tok in combined for tok in ("error ts", "modulenotfounderror", "syntaxerror", "did not complete successfully")):
        return False
    return any(
        tok in combined
        for tok in (
            "export-cache",
            "export cache",
            "cache export",
            "error writing layer blob",
            "manifest invalid",
            "400 bad request",
            "405 method not allowed",
        )
    )


def _is_registry_push_error(err_lines: list[str], tail_lines: list[str]) -> bool:
    combined = "\n".join([*err_lines, *tail_lines]).lower()
    if any(
        tok in combined
        for tok in (
            "did not complete successfully",
            "modulenotfounderror",
            "err_pnpm_",
            "npm error",
            "no matching distribution",
            "could not find a version",
            "syntaxerror",
        )
    ):
        return False
    return any(
        tok in combined
        for tok in (
            "failed to copy",
            "failed to push",
            "unexpected status from put request",
            "connection refused",
            "manifest invalid",
            "500 internal server error",
            "502 bad gateway",
            "503 service unavailable",
        )
    )


async def _run_buildctl_resilient(
    cmd: list[str],
    *,
    env: dict[str, str],
    resp: web.StreamResponse,
    timeout_seconds: int,
    error_lines_out: list[str],
    tail_lines_out: list[str],
) -> int:
    rc = await _run_cmd_stream(
        cmd,
        env=env,
        resp=resp,
        timeout_seconds=timeout_seconds,
        error_lines_out=error_lines_out,
        tail_lines_out=tail_lines_out,
        max_tail_lines=40,
    )
    if rc != 0 and "--export-cache" in cmd and _is_cache_export_error(error_lines_out, tail_lines_out):
        await resp.write(
            (
                json.dumps(
                    {
                        "type": "log",
                        "line": "[build-worker] Registry cache export rejected; retrying build without --export-cache.",
                    }
                )
                + "\n"
            ).encode()
        )
        error_lines_out.clear()
        tail_lines_out.clear()
        rc = await _run_cmd_stream(
            _strip_export_cache_args(cmd),
            env=env,
            resp=resp,
            timeout_seconds=timeout_seconds,
            error_lines_out=error_lines_out,
            tail_lines_out=tail_lines_out,
            max_tail_lines=40,
        )
    return rc


async def _delete_ephemeral_registry_manifest(registry_host: str, image_path: str, tag: str) -> None:
    try:
        accept = (
            "application/vnd.oci.image.index.v1+json, "
            "application/vnd.oci.image.manifest.v1+json, "
            "application/vnd.docker.distribution.manifest.v2+json, "
            "application/vnd.docker.distribution.manifest.list.v2+json"
        )
        async with ClientSession(timeout=ClientTimeout(total=3.0)) as session:
            async with session.head(
                f"http://{registry_host}/v2/{image_path}/manifests/{tag}",
                headers={"Accept": accept},
            ) as head_resp:
                digest = (head_resp.headers.get("Docker-Content-Digest") or "").strip()
                if digest:
                    async with session.delete(
                        f"http://{registry_host}/v2/{image_path}/manifests/{digest}"
                    ):
                        pass
    except Exception as exc:
        _logger.debug("Manifest cleanup skipped: %s", exc)


async def _pull_and_retag_from_registry(
    *,
    pull_registry: str,
    pull_tag: str,
    image_name: str,
    pull_repo_subpath: str = "branchbox/builds",
    delete_pulled_alias: bool = True,
) -> tuple[bool, str]:
    repo, tag = image_name.rsplit(":", 1) if ":" in image_name else (image_name, "latest")
    pull_repo = f"{pull_registry.rstrip('/')}/{pull_repo_subpath.strip('/')}"
    pull_ref = f"{pull_repo}:{pull_tag}"
    proxy_base = DOCKER_PROXY_URL.rstrip("/")
    try:
        async with ClientSession(timeout=ClientTimeout(total=180)) as session:
            async with session.post(
                f"{proxy_base}/images/create",
                params={"fromImage": pull_repo, "tag": pull_tag},
            ) as pull_resp:
                pull_body = await pull_resp.text()
                if pull_resp.status >= 400 or '"error"' in pull_body.lower():
                    return False, f"Image pull failed ({pull_resp.status}): {pull_body[:240]}"

            if pull_ref != image_name:
                encoded_src = quote(pull_ref, safe=":/")
                async with session.post(
                    f"{proxy_base}/images/{encoded_src}/tag",
                    params={"repo": repo, "tag": tag},
                ) as tag_resp:
                    tag_body = await tag_resp.text()
                    if tag_resp.status >= 400:
                        return False, f"Image retag failed ({tag_resp.status}): {tag_body[:240]}"

                if delete_pulled_alias:
                    async with session.delete(f"{proxy_base}/images/{encoded_src}"):
                        pass
        return True, ""
    except Exception as exc:
        return False, str(exc)
async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "buildkit_addr": BUILDKIT_ADDR})


_NIXPACKS_CACHE_ID_RE = re.compile(r"(--mount=type=cache,)id=[^,\s]+,")
_NIXPACKS_NIX_GC_RE = re.compile(r"\s*&&\s*nix-collect-garbage(?:\s+-d)?")
_NIXPACKS_NIX_ENV_RE = re.compile(r"^RUN\s+(nix-env\s+-if\s+.*)$", re.MULTILINE)
_NIXPACKS_APT_RE = re.compile(r"^RUN\s+((?:sudo\s+)?apt-get\s+update\b.*)$", re.MULTILINE)
_NIX_NPM_CI_RE = re.compile(r"\bnpm\s+ci\b")
_NIX_PNPM_FROZEN_RE = re.compile(r"\bpnpm\s+(?:install|i)\s+--frozen-lockfile\b")
_NIX_YARN_FROZEN_RE = re.compile(r"\byarn\s+install\s+--frozen-lockfile\b")


def _optimize_nixpacks_dockerfile(
    dockerfile_path: Path,
    *,
    relaxed_node_install: bool = False,
    node_max_old_space_mb: int | None = None,
) -> None:
    """Share BuildKit cache mounts across temp dirs and cache Nix/apt fetches."""
    try:
        raw = dockerfile_path.read_text(encoding="utf-8")
    except OSError:
        return
    updated = _NIXPACKS_CACHE_ID_RE.sub(r"\1", raw)
    updated = _NIXPACKS_NIX_GC_RE.sub("", updated)
    if "target=/root/.cache/nix" not in updated:
        updated = _NIXPACKS_NIX_ENV_RE.sub(
            r"RUN --mount=type=cache,target=/root/.cache/nix \1",
            updated,
            count=1,
        )
    if "target=/var/cache/apt" not in updated:
        updated = _NIXPACKS_APT_RE.sub(
            r"RUN --mount=type=cache,id=bb-apt-cache,target=/var/cache/apt,sharing=locked "
            r"--mount=type=cache,id=bb-apt-lib,target=/var/lib/apt,sharing=locked "
            r"(sudo rm -f /etc/apt/apt.conf.d/docker-clean || rm -f /etc/apt/apt.conf.d/docker-clean || true) && \1",
            updated,
        )
    if relaxed_node_install:
        updated = _NIX_PNPM_FROZEN_RE.sub("pnpm install --no-frozen-lockfile", updated)
        updated = _NIX_NPM_CI_RE.sub("npm install --legacy-peer-deps", updated)
        updated = _NIX_YARN_FROZEN_RE.sub("yarn install", updated)
    if node_max_old_space_mb is not None and "NODE_OPTIONS=" not in updated:
        env_line = (
            f'ENV NODE_OPTIONS="--max-old-space-size={int(node_max_old_space_mb)}" '
            f'NEXT_TELEMETRY_DISABLED=1\n'
        )
        run_idx = updated.find("\nRUN ")
        if run_idx != -1:
            updated = updated[: run_idx + 1] + env_line + updated[run_idx + 1 :]
        else:
            updated = updated + ("\n" if not updated.endswith("\n") else "") + env_line
    if updated != raw:
        dockerfile_path.write_text(updated, encoding="utf-8")


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BK_STAGE_HEADER_RE = re.compile(r"^#\d+\s+\[[^\]]+\]\s*(?:DONE\s+[\d.]+s)?\s*$")
_BK_PURE_PROGRESS_RE = re.compile(
    r"^#\d+\s+(?:\d+\.\d+\s+(?:DONE|CACHED|sha256:[0-9a-f]+|sending tarball)|DONE\s+[\d.]+s|transferring\s+|loading\s+)",
    re.IGNORECASE,
)
_BK_LOG_TS_RE = re.compile(r"^#\d+\s+\d+\.\d+\s+")
_BK_STEP_NUM_RE = re.compile(r"^#\d+\s+")


def _clean_buildctl_line(raw_line: str) -> str:
    """Strip ANSI codes and pure BuildKit progress chrome, keeping real error/compiler lines."""
    clean = _ANSI_ESCAPE_RE.sub("", raw_line).strip()
    if not clean or clean in {"------", "Dockerfile:", "--------------------"}:
        return ""
    if _BK_PURE_PROGRESS_RE.match(clean) or _BK_STAGE_HEADER_RE.match(clean):
        return ""
    clean = _BK_LOG_TS_RE.sub("", clean)
    clean = _BK_STEP_NUM_RE.sub("", clean)
    return clean.strip()


def _pick_concise_error_detail(err_lines: list[str], tail_lines: list[str]) -> str:
    """Prefer the actual compiler/runtime error over generic BuildKit wrapper failure text."""
    for candidate in reversed(tail_lines):
        low = candidate.lower()
        if "did not complete successfully" in low or low.startswith("failed to solve:"):
            continue
        if any(
            tok in low
            for tok in (
                "error ts",
                "type error:",
                "failed to compile",
                "module not found",
                "erofs:",
                "syntaxerror",
                "prisma",
                "err_",
                "error:",
            )
        ):
            return candidate[:240]
    for candidate in reversed(err_lines):
        if "did not complete successfully" not in candidate.lower():
            return candidate[:240]
    if err_lines:
        return err_lines[-1][:240]
    if tail_lines:
        return tail_lines[-1][:240]
    return ""


async def _run_cmd_stream(
    cmd: list[str],
    *,
    env: dict[str, str],
    resp: web.StreamResponse,
    timeout_seconds: int,
    error_lines_out: list[str] | None = None,
    tail_lines_out: list[str] | None = None,
    max_tail_lines: int = 40,
) -> int:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )

    async def _pump() -> int:
        assert proc.stdout is not None
        while True:
            line_b = await proc.stdout.readline()
            if not line_b:
                break
            line = redact_build_line(line_b.decode("utf-8", errors="replace").rstrip("\r\n"))
            if line:
                if tail_lines_out is not None:
                    cleaned_tail = _clean_buildctl_line(line)
                    if cleaned_tail:
                        tail_lines_out.append(cleaned_tail)
                        if len(tail_lines_out) > max_tail_lines:
                            del tail_lines_out[: len(tail_lines_out) - max_tail_lines]
                if error_lines_out is not None:
                    low = line.lower()
                    if (
                        "error:" in low
                        or "error ts" in low
                        or "type error:" in low
                        or "failed to compile" in low
                        or "failed to solve:" in low
                        or "did not complete successfully" in low
                        or "failed to resolve source metadata" in low
                        or "module not found" in low
                        or "erofs:" in low
                    ):
                        cleaned_err = _clean_buildctl_line(line) or line.strip()
                        error_lines_out.append(cleaned_err)
                        if len(error_lines_out) > 12:
                            del error_lines_out[: len(error_lines_out) - 12]
                await resp.write((json.dumps({"type": "log", "line": line}) + "\n").encode("utf-8"))
        return await proc.wait()

    try:
        return await asyncio.wait_for(_pump(), timeout=timeout_seconds)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise


async def handle_build(request: web.Request) -> web.StreamResponse:
    if not _is_authorized(request):
        return web.json_response({"detail": "Unauthorized build-worker request"}, status=401)

    reader = await request.multipart()
    tmp_dir = Path(tempfile.mkdtemp(prefix="bb-build-"))
    context_dir = tmp_dir / "context"
    context_dir.mkdir(parents=True, exist_ok=True)
    context_tar = tmp_dir / "context.tar.gz"
    out_tar = tmp_dir / "image.tar"

    meta: dict[str, object] = {}
    secrets_map: dict[str, str] = {}

    try:
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "meta":
                meta = json.loads((await part.read()).decode("utf-8"))
            elif part.name == "secrets":
                secrets_map = json.loads((await part.read()).decode("utf-8"))
            elif part.name == "context":
                with context_tar.open("wb") as f:
                    while True:
                        chunk = await part.read_chunk(65536)
                        if not chunk:
                            break
                        f.write(chunk)

        if not context_tar.is_file():
            return web.json_response({"detail": "Missing context tarball"}, status=400)

        await asyncio.to_thread(_safe_extract_tar, context_tar, context_dir)
        await asyncio.to_thread(
            enforce_context_dockerignore,
            context_dir,
            include_vcs=bool(meta.get("include_vcs", False)),
        )

        # Scrub any stray .env files in extracted context before invoking BuildKit
        for env_file in context_dir.rglob(".env*"):
            if env_file.is_file() and env_file.name in {".env", ".env.local", ".env.prod", ".env.production"}:
                env_file.unlink(missing_ok=True)

        image_name = str(meta.get("image_name") or "").strip()
        if not image_name:
            return web.json_response({"detail": "Missing image_name"}, status=400)

        mode = str(meta.get("mode") or "dockerfile")
        dockerfile_rel = str(meta.get("dockerfile_rel") or "Dockerfile")
        timeout_seconds = int(meta.get("timeout_seconds") or 600)
        build_args = dict(meta.get("build_args") or {})  # type: ignore[arg-type]
        cache_registry = str(meta.get("cache_registry") or BUILD_CACHE_REGISTRY).strip()
        cache_key = str(meta.get("cache_key") or "").strip()
        prewarmed_tag = str(meta.get("prewarmed_tag") or "").strip()
        deps_tag = str(meta.get("deps_tag") or "").strip()
        deps_dockerfile_rel = str(meta.get("deps_dockerfile_rel") or "").strip()
        app_dockerfile_rel = str(meta.get("app_dockerfile_rel") or "").strip()
        raw_cache_mode = str(meta.get("export_cache_mode") or "").strip()
        export_cache_mode = raw_cache_mode or None

        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "application/x-ndjson"},
        )
        await resp.prepare(request)

        registry_ok = False
        registry_fail_open = False
        if cache_registry and _SAFE_REGISTRY_RE.match(cache_registry):
            registry_ok = await _probe_registry(cache_registry)
            if not registry_ok:
                registry_fail_open = True
                await resp.write(
                    (
                        json.dumps(
                            {
                                "type": "log",
                                "line": f"[registry] Cache registry '{cache_registry}' unreachable; failing open to cold build.",
                            }
                        )
                        + "\n"
                    ).encode()
                )
            elif prewarmed_tag and _SAFE_CACHE_KEY_RE.match(prewarmed_tag.replace(":", "_")):
                repo_slug = prewarmed_tag.split(":", 1)[0].replace(":", "/")
                has_base = await _registry_has_manifest(cache_registry, f"branchbox/{repo_slug}", "latest")
                base_msg = (
                    f"[registry] Resolved cached base image {cache_registry}/branchbox/{repo_slug}:latest"
                    if has_base
                    else f"[registry] Pre-warmed base image {cache_registry}/branchbox/{repo_slug}:latest not yet in registry; cold fallback may apply."
                )
                await resp.write((json.dumps({"type": "log", "line": base_msg}) + "\n").encode())

        env = os.environ.copy()
        env["BUILDKIT_HOST"] = BUILDKIT_ADDR

        dockerfile_dir = context_dir
        dockerfile_name = dockerfile_rel

        is_railpack = mode in {"railpack", "nixpacks"}
        if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) for key in secrets_map):
            raise ValueError("Invalid build secret name")
        _secret_values.set(tuple(str(v) for v in secrets_map.values() if v))
        secret_digest = hashlib.sha256(json.dumps(secrets_map, sort_keys=True).encode()).hexdigest()
        if is_railpack:
            dockerfile_dir = tmp_dir / "plan"
            dockerfile_dir.mkdir()
            dockerfile_name = "railpack-plan.json"
            # Secret values are in child environment, never argv or the source tree.
            prepare_env = {**env, **secrets_map}
            prepare_env.setdefault("PORT", "3000")
            cmd = railpack_prepare_command(context_dir, dockerfile_dir, meta, [*secrets_map, "PORT"])
            prep_err: list[str] = []
            prep_tail: list[str] = []
            rc = await _run_cmd_stream(
                cmd,
                env=prepare_env,
                resp=resp,
                timeout_seconds=120,
                error_lines_out=prep_err,
                tail_lines_out=prep_tail,
                max_tail_lines=40,
            )
            if rc == 75:
                prep_err.clear()
                prep_tail.clear()
                rc = await _run_cmd_stream(
                    cmd,
                    env=prepare_env,
                    resp=resp,
                    timeout_seconds=120,
                    error_lines_out=prep_err,
                    tail_lines_out=prep_tail,
                    max_tail_lines=40,
                )
            if rc != 0:
                detail = _pick_concise_error_detail(prep_err, prep_tail)
                err_msg = (
                    f"Railpack prepare failed ({rc}): {detail}"
                    if detail
                    else f"Railpack prepare failed ({rc})"
                )
                await resp.write(
                    (
                        json.dumps({"type": "done", "ok": False, "error": err_msg, "error_tail": prep_tail})
                        + "\n"
                    ).encode("utf-8")
                )
                await resp.write_eof()
                return resp
        else:
            df_full = (context_dir / dockerfile_rel).resolve()
            if not df_full.is_relative_to(context_dir.resolve()) or not df_full.is_file():
                await resp.write((json.dumps({"type": "done", "ok": False, "error": f"Dockerfile not found: {dockerfile_rel}"}) + "\n").encode("utf-8"))
                await resp.write_eof()
                return resp
            dockerfile_dir = df_full.parent
            dockerfile_name = df_full.name

        if secrets_map and not is_railpack:
            mount_recipe_secrets(context_dir, list(secrets_map), secret_digest)
            build_args["BB_SECRETS_HASH"] = secret_digest

        proxy_url = _resolve_egress_proxy_url(BUILD_EGRESS_PROXY_URL)
        common_buildctl_flags: list[str] = [
            "--opt",
            f"build-arg:HTTP_PROXY={proxy_url}",
            "--opt",
            f"build-arg:HTTPS_PROXY={proxy_url}",
            "--opt",
            f"build-arg:http_proxy={proxy_url}",
            "--opt",
            f"build-arg:https_proxy={proxy_url}",
            "--opt",
            "build-arg:NO_PROXY=localhost,127.0.0.1",
        ]
        for k, v in sorted(build_args.items()):
            common_buildctl_flags.extend(["--opt", f"build-arg:{k}={v}"])

        for sec_id, sec_val in sorted(secrets_map.items()):
            # Namespaced source variables prevent user PATH/HOME from altering the buildctl process.
            source_var = f"BB_BUILD_SECRET_{sec_id}"
            env[source_var] = str(sec_val)
            common_buildctl_flags.extend(["--secret", f"id={sec_id},env={source_var}"])
        if is_railpack:
            env["BB_BUILD_SECRET_PORT"] = str(secrets_map.get("PORT", "3000"))
            if "PORT" not in secrets_map:
                common_buildctl_flags.extend(["--secret", "id=PORT,env=BB_BUILD_SECRET_PORT"])
            common_buildctl_flags.extend([
                "--opt", "source=ghcr.io/railwayapp/railpack-frontend:latest",
                "--opt", f"build-arg:cache-key={cache_key}",
                "--opt", f"build-arg:secrets-hash={secret_digest}",
            ])

        export_static = bool(meta.get("export_static"))
        registry_cache_used = False
        export_cache = BUILDKIT_EXPORT_CACHE or bool(meta.get("export_cache"))

        if export_static:
            static_out_dir = tmp_dir / "static_out"
            static_out_dir.mkdir(parents=True, exist_ok=True)
            local_cmd = [
                *base_buildctl_cmd,
                "--output",
                f"type=local,dest={static_out_dir}",
            ]
            err_lines = []
            tail_lines = []
            rc = await _run_buildctl_resilient(
                local_cmd,
                env=env,
                resp=resp,
                timeout_seconds=timeout_seconds,
                error_lines_out=err_lines,
                tail_lines_out=tail_lines,
            )
            if rc != 0:
                detail = _pick_concise_error_detail(err_lines, tail_lines)
                err_msg = f"buildctl failed with exit code {rc}: {detail}" if detail else f"buildctl failed with exit code {rc}"
                await resp.write(
                    (
                        json.dumps({"type": "done", "ok": False, "error": err_msg, "error_tail": tail_lines})
                        + "\n"
                    ).encode("utf-8")
                )
                await resp.write_eof()
                return resp

            def _pack_static_dir() -> tuple[str, int]:
                _cleanup_expired_static_artifacts()
                _STATIC_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
                art_id = secrets.token_hex(12)
                dest_tar = _STATIC_ARTIFACTS_DIR / f"{art_id}.tar.gz"
                with tarfile.open(dest_tar, "w:gz") as tf:
                    for item in sorted(static_out_dir.rglob("*")):
                        if item.is_symlink():
                            continue
                        rel_name = item.relative_to(static_out_dir).as_posix()
                        if item.is_file() or item.is_dir():
                            tf.add(item, arcname=rel_name, recursive=False)
                return art_id, dest_tar.stat().st_size

            artifact_id, artifact_bytes = await asyncio.to_thread(_pack_static_dir)
            await resp.write(
                (
                    json.dumps(
                        {
                            "type": "done",
                            "ok": True,
                            "artifact_id": artifact_id,
                            "image_bytes": artifact_bytes,
                            "image_load_ms": 0.0,
                            "registry_cache_used": registry_cache_used,
                            "registry_fail_open": registry_fail_open,
                        }
                    )
                    + "\n"
                ).encode()
            )
            await resp.write_eof()
            return resp

        if (
            not is_railpack
            and registry_ok
            and deps_tag
            and _SAFE_CACHE_KEY_RE.match(deps_tag)
            and deps_dockerfile_rel
            and app_dockerfile_rel
        ):
            deps_df_full = (context_dir / deps_dockerfile_rel).resolve()
            app_df_full = (context_dir / app_dockerfile_rel).resolve()
            ctx_root = context_dir.resolve()
            if (
                deps_df_full.is_relative_to(ctx_root)
                and deps_df_full.is_file()
                and app_df_full.is_relative_to(ctx_root)
                and app_df_full.is_file()
            ):
                deps_cache_ref = f"{cache_registry}/branchbox/deps:{deps_tag}"
                if await _registry_has_manifest(cache_registry, "branchbox/deps", deps_tag):
                    await resp.write(
                        (
                            json.dumps(
                                {
                                    "type": "log",
                                    "line": f"[build-worker] Reusing shared deps layer 'branchbox/deps:{deps_tag}'",
                                }
                            )
                            + "\n"
                        ).encode()
                    )
                    df_full = app_df_full
                    dockerfile_dir = df_full.parent
                    dockerfile_name = df_full.name
                    registry_cache_used = True
                else:
                    await resp.write(
                        (
                            json.dumps(
                                {
                                    "type": "log",
                                    "line": f"[build-worker] Building & caching shared deps layer 'branchbox/deps:{deps_tag}'...",
                                }
                            )
                            + "\n"
                        ).encode()
                    )
                    deps_cmd = [
                        "buildctl",
                        "--addr",
                        BUILDKIT_ADDR,
                        "build",
                        "--progress=plain",
                        "--frontend=dockerfile.v0",
                        "--local",
                        f"context={context_dir}",
                        "--local",
                        f"dockerfile={deps_df_full.parent}",
                        "--opt",
                        f"filename={deps_df_full.name}",
                        *common_buildctl_flags,
                        "--output",
                        _build_registry_output_spec(deps_cache_ref, registry_insecure=True),
                    ]
                    deps_err_lines: list[str] = []
                    deps_tail_lines: list[str] = []
                    deps_rc = await _run_cmd_stream(
                        deps_cmd,
                        env=env,
                        resp=resp,
                        timeout_seconds=timeout_seconds,
                        error_lines_out=deps_err_lines,
                        tail_lines_out=deps_tail_lines,
                        max_tail_lines=40,
                    )
                    if deps_rc == 0:
                        await resp.write(
                            (
                                json.dumps(
                                    {
                                        "type": "log",
                                        "line": f"[build-worker] Cached shared deps layer 'branchbox/deps:{deps_tag}'",
                                    }
                                )
                                + "\n"
                            ).encode()
                        )
                        df_full = app_df_full
                        dockerfile_dir = df_full.parent
                        dockerfile_name = df_full.name
                        registry_cache_used = True
                    elif _is_registry_push_error(deps_err_lines, deps_tail_lines):
                        registry_fail_open = True
                        await resp.write(
                            (
                                json.dumps(
                                    {
                                        "type": "log",
                                        "line": "[build-worker] Shared deps layer push unavailable; falling back to single-stage build.",
                                    }
                                )
                                + "\n"
                            ).encode()
                        )
                    else:
                        detail = _pick_concise_error_detail(deps_err_lines, deps_tail_lines)
                        err_msg = (
                            f"buildctl failed with exit code {deps_rc}: {detail}"
                            if detail
                            else f"buildctl failed with exit code {deps_rc}"
                        )
                        await resp.write(
                            (
                                json.dumps(
                                    {
                                        "type": "done",
                                        "ok": False,
                                        "error": err_msg,
                                        "error_tail": deps_tail_lines,
                                    }
                                )
                                + "\n"
                            ).encode("utf-8")
                        )
                        await resp.write_eof()
                        return resp

        base_buildctl_cmd = [
            "buildctl",
            "--addr",
            BUILDKIT_ADDR,
            "build",
            "--progress=plain",
            "--frontend=gateway.v0" if is_railpack else "--frontend=dockerfile.v0",
            "--local",
            f"context={context_dir}",
            "--local",
            f"dockerfile={dockerfile_dir}",
            "--opt",
            f"filename={dockerfile_name}",
            *common_buildctl_flags,
        ]
        if registry_ok and cache_key and _SAFE_CACHE_KEY_RE.match(cache_key):
            cache_ref = f"{cache_registry}/branchbox/cache:{cache_key}"
            if BUILDKIT_IMPORT_CACHE and await _registry_has_manifest(cache_registry, "branchbox/cache", cache_key):
                base_buildctl_cmd.extend(
                    [
                        "--import-cache",
                        _build_registry_cache_import_spec(cache_ref, registry_insecure=True),
                    ]
                )
                registry_cache_used = True
            if export_cache:
                base_buildctl_cmd.extend(
                    [
                        "--export-cache",
                        _build_registry_cache_export_spec(
                            cache_ref,
                            mode=export_cache_mode,
                            registry_insecure=True,
                        ),
                    ]
                )
                registry_cache_used = True

        has_registry_base = False
        if not is_railpack:
            try:
                df_preview = df_full.read_text(encoding="utf-8", errors="replace")
                has_registry_base = bool(cache_registry and f"{cache_registry}/branchbox/" in df_preview)
            except OSError:
                has_registry_base = False

        loaded_via_registry = False
        image_bytes = 0
        image_load_ms = 0.0
        deploy_tag_match = re.match(
            r"^(?:branchbox-registry|registry|127\.0\.0\.1):5000/(branchbox/prod|deploy-[a-z0-9][a-z0-9_.-]*):([A-Za-z0-9_.-]+)$",
            image_name,
        )
        use_registry_delivery = bool(
            (has_registry_base or deploy_tag_match is not None)
            and registry_ok
            and DOCKER_PULL_REGISTRY
            and _SAFE_REGISTRY_RE.match(DOCKER_PULL_REGISTRY)
        )
        if use_registry_delivery:
            if deploy_tag_match is not None:
                pull_subpath = deploy_tag_match.group(1)
                raw_pull_tag = deploy_tag_match.group(2)
                is_ephemeral_pull = False
            else:
                pull_subpath = "branchbox/builds"
                raw_pull_tag = re.sub(r"[^A-Za-z0-9_.-]", "-", image_name.split(":", 1)[0])[:64].strip("-") or "build"
                is_ephemeral_pull = True
            reg_push_ref = f"{cache_registry}/{pull_subpath}:{raw_pull_tag}"
            push_cmd = [
                *base_buildctl_cmd,
                "--output",
                _build_registry_output_spec(reg_push_ref, registry_insecure=True),
            ]
            err_lines: list[str] = []
            tail_lines: list[str] = []
            rc = await _run_buildctl_resilient(
                push_cmd,
                env=env,
                resp=resp,
                timeout_seconds=timeout_seconds,
                error_lines_out=err_lines,
                tail_lines_out=tail_lines,
            )
            if rc != 0:
                detail = _pick_concise_error_detail(err_lines, tail_lines)
                err_msg = f"buildctl failed with exit code {rc}: {detail}" if detail else f"buildctl failed with exit code {rc}"
                await resp.write(
                    (
                        json.dumps({"type": "done", "ok": False, "error": err_msg, "error_tail": tail_lines})
                        + "\n"
                    ).encode("utf-8")
                )
                await resp.write_eof()
                return resp

            await resp.write(
                (
                    json.dumps(
                        {
                            "type": "log",
                            "line": f"[build-worker] Pulling '{image_name}' delta layers via local registry ({DOCKER_PULL_REGISTRY})...",
                        }
                    )
                    + "\n"
                ).encode()
            )
            load_started = time.monotonic()
            loaded_via_registry, pull_err = await _pull_and_retag_from_registry(
                pull_registry=DOCKER_PULL_REGISTRY,
                pull_tag=raw_pull_tag,
                image_name=image_name,
                pull_repo_subpath=pull_subpath,
                delete_pulled_alias=is_ephemeral_pull,
            )
            if is_ephemeral_pull:
                asyncio.create_task(_delete_ephemeral_registry_manifest(cache_registry, "branchbox/builds", raw_pull_tag))
            if loaded_via_registry:
                image_load_ms = round((time.monotonic() - load_started) * 1000.0, 2)
            else:
                await resp.write(
                    (
                        json.dumps(
                            {
                                "type": "log",
                                "line": f"[build-worker] Registry delta pull unavailable ({pull_err}); falling back to tarball stream...",
                            }
                        )
                        + "\n"
                    ).encode()
                )

        if not loaded_via_registry:
            tar_cmd = [
                *base_buildctl_cmd,
                "--output",
                f"type=docker,name={image_name},dest={out_tar}",
            ]
            tar_err_lines: list[str] = []
            tar_tail_lines: list[str] = []
            rc = await _run_buildctl_resilient(
                tar_cmd,
                env=env,
                resp=resp,
                timeout_seconds=timeout_seconds,
                error_lines_out=tar_err_lines,
                tail_lines_out=tar_tail_lines,
            )
            if rc != 0 or not out_tar.is_file():
                detail = _pick_concise_error_detail(tar_err_lines, tar_tail_lines)
                err_msg = f"buildctl failed with exit code {rc}: {detail}" if detail else f"buildctl failed with exit code {rc}"
                await resp.write(
                    (
                        json.dumps({"type": "done", "ok": False, "error": err_msg, "error_tail": tar_tail_lines})
                        + "\n"
                    ).encode("utf-8")
                )
                await resp.write_eof()
                return resp

            image_bytes = out_tar.stat().st_size
            await resp.write(
                (
                    json.dumps(
                        {
                            "type": "log",
                            "line": f"[build-worker] Streaming '{image_name}' ({image_bytes / (1024 * 1024):.1f} MB) into Docker runtime via policy proxy...",
                        }
                    )
                    + "\n"
                ).encode()
            )

            load_started = time.monotonic()

            async def _tar_chunks():
                with out_tar.open("rb") as f:
                    while True:
                        chunk = await asyncio.to_thread(f.read, 1024 * 1024)
                        if not chunk:
                            break
                        yield chunk

            async with ClientSession(timeout=ClientTimeout(total=180)) as session:
                async with session.post(
                    f"{DOCKER_PROXY_URL.rstrip('/')}/images/load",
                    data=_tar_chunks(),
                    headers={"Content-Type": "application/x-tar"},
                ) as load_resp:
                    load_body = await load_resp.text()
                    if load_resp.status >= 400 or '"error"' in load_body.lower():
                        await resp.write((json.dumps({"type": "done", "ok": False, "error": f"Image load failed ({load_resp.status}): {load_body[:300]}"}) + "\n").encode("utf-8"))
                        await resp.write_eof()
                        return resp

            image_load_ms = round((time.monotonic() - load_started) * 1000.0, 2)

        await resp.write(
            (
                json.dumps(
                    {
                        "type": "done",
                        "ok": True,
                        "image_load_ms": image_load_ms,
                        "image_bytes": image_bytes,
                        "registry_cache_used": registry_cache_used,
                        "registry_fail_open": registry_fail_open,
                    }
                )
                + "\n"
            ).encode()
        )
        await resp.write_eof()
        return resp
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def handle_download_artifact(request: web.Request) -> web.StreamResponse:
    if not _is_authorized(request):
        return web.json_response({"detail": "Unauthorized build-worker request"}, status=401)
    artifact_id = str(request.match_info.get("artifact_id") or "").strip()
    if not _SAFE_ARTIFACT_ID_RE.match(artifact_id):
        return web.json_response({"detail": "Invalid artifact id"}, status=400)
    art_path = (_STATIC_ARTIFACTS_DIR / f"{artifact_id}.tar.gz").resolve()
    if not art_path.is_relative_to(_STATIC_ARTIFACTS_DIR.resolve()) or not art_path.is_file():
        return web.json_response({"detail": "Static artifact not found"}, status=404)

    resp = web.StreamResponse(
        status=200,
        headers={"Content-Type": "application/gzip"},
    )
    await resp.prepare(request)
    try:
        with art_path.open("rb") as fh:
            while True:
                chunk = await asyncio.to_thread(fh.read, 1024 * 1024)
                if not chunk:
                    break
                await resp.write(chunk)
        await resp.write_eof()
    finally:
        art_path.unlink(missing_ok=True)
    return resp


def create_app() -> web.Application:
    app = web.Application(client_max_size=256 * 1024 * 1024)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/builds", handle_build)
    app.router.add_get("/artifacts/{artifact_id}", handle_download_artifact)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host=BUILD_WORKER_HOST, port=BUILD_WORKER_PORT)
