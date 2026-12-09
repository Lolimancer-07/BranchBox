from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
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


async def _run_cmd_stream(
    cmd: list[str],
    *,
    env: dict[str, str],
    resp: web.StreamResponse,
    timeout_seconds: int,
    error_lines_out: list[str] | None = None,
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
            line = line_b.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                if error_lines_out is not None:
                    low = line.lower()
                    if (
                        "error:" in low
                        or "failed to solve:" in low
                        or "did not complete successfully" in low
                        or "failed to resolve source metadata" in low
                    ):
                        error_lines_out.append(line.strip())
                        if len(error_lines_out) > 8:
                            del error_lines_out[: len(error_lines_out) - 8]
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

        if mode == "nixpacks":
            raw_heap_mb = meta.get("node_max_old_space_mb")
            heap_mb = int(raw_heap_mb) if isinstance(raw_heap_mb, (int, float)) else None
            relaxed_node_install = bool(meta.get("relaxed_node_install"))
            nix_cmd = [
                "nixpacks",
                "build",
                str(context_dir),
                "--out",
                str(context_dir),
                "--env",
                "PORT=3000",
                "--env",
                "PYTHONDONTWRITEBYTECODE=1",
                "--env",
                "NIXPACKS_NODE_VERSION=22",
            ]
            if heap_mb is not None:
                nix_cmd.extend(
                    [
                        "--env",
                        f"NODE_OPTIONS=--max-old-space-size={heap_mb}",
                        "--env",
                        "NEXT_TELEMETRY_DISABLED=1",
                    ]
                )
            if meta.get("nix_build_cmd"):
                nix_cmd.extend(["--build-cmd", str(meta["nix_build_cmd"])])
            if meta.get("nix_start_cmd"):
                nix_cmd.extend(["--start-cmd", str(meta["nix_start_cmd"])])
            for pkg in meta.get("nix_pkgs") or []:  # type: ignore[attr-defined]
                nix_cmd.extend(["--pkgs", str(pkg)])
            rc = await _run_cmd_stream(nix_cmd, env=env, resp=resp, timeout_seconds=120)
            if rc != 0:
                await resp.write((json.dumps({"type": "done", "ok": False, "error": f"nixpacks plan generation failed ({rc})"}) + "\n").encode("utf-8"))
                await resp.write_eof()
                return resp
            dockerfile_dir = context_dir / ".nixpacks"
            dockerfile_name = "Dockerfile"
            await asyncio.to_thread(
                _optimize_nixpacks_dockerfile,
                dockerfile_dir / dockerfile_name,
                relaxed_node_install=relaxed_node_install,
                node_max_old_space_mb=heap_mb,
            )
        else:
            df_full = (context_dir / dockerfile_rel).resolve()
            if not df_full.is_relative_to(context_dir.resolve()) or not df_full.is_file():
                await resp.write((json.dumps({"type": "done", "ok": False, "error": f"Dockerfile not found: {dockerfile_rel}"}) + "\n").encode("utf-8"))
                await resp.write_eof()
                return resp
            dockerfile_dir = df_full.parent
            dockerfile_name = df_full.name

        secret_files: list[Path] = []
        proxy_url = _resolve_egress_proxy_url(BUILD_EGRESS_PROXY_URL)
        base_buildctl_cmd = [
            "buildctl",
            "--addr",
            BUILDKIT_ADDR,
            "build",
            "--progress=plain",
            "--frontend=dockerfile.v0",
            "--local",
            f"context={context_dir}",
            "--local",
            f"dockerfile={dockerfile_dir}",
            "--opt",
            f"filename={dockerfile_name}",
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
            base_buildctl_cmd.extend(["--opt", f"build-arg:{k}={v}"])

        for sec_id, sec_val in sorted(secrets_map.items()):
            sec_path = tmp_dir / f"secret_{sec_id}"
            sec_path.write_text(str(sec_val), encoding="utf-8")
            os.chmod(sec_path, 0o600)
            secret_files.append(sec_path)
            base_buildctl_cmd.extend(["--secret", f"id={sec_id},src={sec_path}"])

        registry_cache_used = False
        export_cache = BUILDKIT_EXPORT_CACHE or bool(meta.get("export_cache"))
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
                        _build_registry_cache_export_spec(cache_ref, registry_insecure=True),
                    ]
                )
                registry_cache_used = True

        has_registry_base = False
        if mode != "nixpacks":
            try:
                df_preview = df_full.read_text(encoding="utf-8", errors="replace")
                has_registry_base = bool(cache_registry and f"{cache_registry}/branchbox/" in df_preview)
            except OSError:
                has_registry_base = False

        loaded_via_registry = False
        image_bytes = 0
        image_load_ms = 0.0
        deploy_tag_match = re.match(
            r"^(?:branchbox-registry|registry|127\.0\.0\.1):5000/(deploy-[a-z0-9][a-z0-9_.-]*):([A-Za-z0-9_.-]+)$",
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
            rc = await _run_cmd_stream(
                push_cmd,
                env=env,
                resp=resp,
                timeout_seconds=timeout_seconds,
                error_lines_out=err_lines,
            )
            if rc != 0:
                detail = err_lines[-1][:240] if err_lines else ""
                err_msg = f"buildctl failed with exit code {rc}: {detail}" if detail else f"buildctl failed with exit code {rc}"
                await resp.write((json.dumps({"type": "done", "ok": False, "error": err_msg}) + "\n").encode("utf-8"))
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
            rc = await _run_cmd_stream(
                tar_cmd,
                env=env,
                resp=resp,
                timeout_seconds=timeout_seconds,
                error_lines_out=tar_err_lines,
            )
            if rc != 0 or not out_tar.is_file():
                detail = tar_err_lines[-1][:240] if tar_err_lines else ""
                err_msg = f"buildctl failed with exit code {rc}: {detail}" if detail else f"buildctl failed with exit code {rc}"
                await resp.write((json.dumps({"type": "done", "ok": False, "error": err_msg}) + "\n").encode("utf-8"))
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


def create_app() -> web.Application:
    app = web.Application(client_max_size=256 * 1024 * 1024)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/builds", handle_build)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host=BUILD_WORKER_HOST, port=BUILD_WORKER_PORT)
