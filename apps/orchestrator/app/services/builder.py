import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import docker
import httpx
from docker.errors import DockerException, ImageNotFound
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.schemas import DetectedStack
from app.services.git_provider import git_auth_header_args
from app.services.preflight_scanner import strip_dockerfile_amd64_platform
from app.services.security_policy import kill_process_group

PREWARMED_BASE_POLYGLOT = "branchbox-base-polyglot:latest"
PREWARMED_BASE_PYTHON_ML = "branchbox-base-python-ml:latest"
PREWARMED_BASE_NODE20 = "branchbox-base-node20:latest"
PREWARMED_IMAGE_CANDIDATES = (
    PREWARMED_BASE_NODE20,
    PREWARMED_BASE_PYTHON_ML,
    PREWARMED_BASE_POLYGLOT,
)

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
SLUG_INVALID_RE = re.compile(r"[^a-z0-9-]+")
MULTI_HYPHEN_RE = re.compile(r"-{2,}")
BRANCHBOX_FAST_PREVIEW_MARKER = "// branchbox:fast-preview-wrapper"
_NEXT_CONFIG_CANDIDATES = (
    "next.config.ts",
    "next.config.mts",
    "next.config.mjs",
    "next.config.js",
    "next.config.cjs",
)
_TSC_BUILD_PREFIX_RE = re.compile(
    r"^\s*(?:npx\s+)?(?:vue-)?tsc\b(?:\s+[^&|;]+)?\s*&&\s*(.+)$"
)
_NIX_NPM_CI_RE = re.compile(r"\bnpm\s+ci\b")
_NIX_PNPM_FROZEN_RE = re.compile(r"\bpnpm\s+(?:install|i)\s+--frozen-lockfile\b")
_NIX_YARN_FROZEN_RE = re.compile(r"\byarn\s+install\s+--frozen-lockfile\b")
logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_JINJA_ENV = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(enabled_extensions=()),
    trim_blocks=True,
    lstrip_blocks=True,
)


class BuildError(RuntimeError):
    """Raised when git clone, Railpack, or recipe Docker build fails."""

    def __init__(
        self,
        message: str,
        *,
        error_tail: Sequence[str] = (),
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_tail = tuple(str(line) for line in error_tail if str(line).strip())
        self.error_code = error_code


C_LIBRARY_UNSUPPORTED_ERROR = "C/C++ library or CLI repository detected\u2014no runnable web server found"
_AUTOTOOLS_CMAKE_MARKERS = ("configure.ac", "configure.in", "CMakeLists.txt", "Makefile.am", "meson.build")
_COMPOSE_MARKERS = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
_C_CPP_SUFFIXES = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp"}


def _has_c_or_cpp_sources(repo_dir: Path, max_depth: int = 2) -> bool:
    base_parts = len(repo_dir.parts)
    for root, dirs, filenames in os.walk(repo_dir):
        rel_depth = len(Path(root).parts) - base_parts
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in {"node_modules", "dist", "build"}]
        if rel_depth > max_depth:
            dirs[:] = []
            continue
        for fname in filenames:
            if Path(fname).suffix.lower() in _C_CPP_SUFFIXES:
                return True
    return False


def _has_autotools_or_cmake_marker(repo_dir: Path, max_depth: int = 2) -> bool:
    base_parts = len(repo_dir.parts)
    for root, dirs, filenames in os.walk(repo_dir):
        rel_depth = len(Path(root).parts) - base_parts
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in {"node_modules", "dist", "build"}]
        if rel_depth > max_depth:
            dirs[:] = []
            continue
        if any(marker in filenames for marker in _AUTOTOOLS_CMAKE_MARKERS):
            return True
    return False


def is_unrunnable_c_library_repo(clone_dir: Path, stack: DetectedStack) -> bool:
    """Return True for Autotools/CMake C/C++ libraries lacking any web server, Dockerfile, or compose file."""
    if stack.source in {"branchbox_yml", "compose", "dockerfile", "static_html"} or stack.has_compose_file:
        return False
    if any((clone_dir / f).is_file() for f in ("Dockerfile", "dockerfile", ".branchbox.yml", ".branchbox.yaml")):
        return False
    if any((clone_dir / f).is_file() for f in _COMPOSE_MARKERS):
        return False
    if (
        stack.has_node
        or stack.has_python
        or stack.has_go
        or stack.has_rust
        or stack.has_mosquitto
    ):
        return False
    if any(
        lang.strip().lower() in {"node", "node.js", "python", "go", "rust", "ruby", "php", "java", "c#", "elixir", "deno", "bun", "scala", "dart"}
        for lang in stack.languages
    ):
        return False
    if any(
        s.kind != "c_binary" or (s.port is not None and s.is_primary_web)
        for s in stack.services
    ):
        return False
    if not _has_autotools_or_cmake_marker(clone_dir):
        return False
    return bool(stack.has_c or _has_c_or_cpp_sources(clone_dir))


def validate_polyglot_runnable_target(clone_dir: Path, stack: DetectedStack) -> None:
    """Fail fast during build stage for non-web C/C++ libraries instead of booting an empty /app/bin container."""
    if is_unrunnable_c_library_repo(clone_dir, stack):
        raise BuildError(C_LIBRARY_UNSUPPORTED_ERROR, error_code="unsupported_stack")


@dataclass
class BuildHealOptions:
    """Per-build auto-heal flags applied across Docker/Nixpacks retries."""

    relaxed_node_install: bool = False
    node_max_old_space_mb: int | None = None
    ts_eslint_bypassed: bool = False
    allow_next_ts_fallback: bool = False


def compute_capped_node_heap_mb(mem_limit: str, *, requested_mb: int = 2048) -> int:
    """Cap NODE_OPTIONS --max-old-space-size cleanly within container RAM bounds."""
    raw = (mem_limit or "").strip().lower()
    total_mb = 512
    match = re.match(r"^(\d+)\s*([kmg]?)$", raw)
    if match:
        val = int(match.group(1))
        unit = match.group(2)
        if unit == "g":
            total_mb = val * 1024
        elif unit == "m":
            total_mb = val
        elif unit == "k":
            total_mb = max(1, val // 1024)
        else:
            total_mb = max(1, val // (1024 * 1024))
    if total_mb >= requested_mb:
        return requested_mb
    return max(256, int(total_mb * 0.85))


def strip_tsc_build_prefix(script: str) -> tuple[str, bool]:
    """Strip leading `tsc &&` / `tsc -b &&` / `vue-tsc &&` prefix when followed by a bundler command."""
    current = (script or "").strip()
    changed = False
    while current:
        match = _TSC_BUILD_PREFIX_RE.match(current)
        if not match:
            break
        remainder = match.group(1).strip()
        if not remainder:
            break
        current = remainder
        changed = True
    return current, changed


def _is_nextjs_dir(node_dir: Path) -> bool:
    if any((node_dir / name).is_file() for name in _NEXT_CONFIG_CANDIDATES):
        return True
    pkg_path = node_dir / "package.json"
    if not pkg_path.is_file():
        return False
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return False
    if not isinstance(pkg, dict):
        return False
    deps = pkg.get("dependencies") if isinstance(pkg.get("dependencies"), dict) else {}
    dev_deps = pkg.get("devDependencies") if isinstance(pkg.get("devDependencies"), dict) else {}
    return "next" in deps or "next" in dev_deps


def _build_nextjs_wrapper_source(
    *,
    ext: str,
    backup_name: str,
    pkg_is_esm: bool,
    orig_text: str,
) -> str:
    patch_expr = (
        "{ ...(cfg || {}), "
        "typescript: { ...((cfg && cfg.typescript) || {}), ignoreBuildErrors: true }, "
        "eslint: { ...((cfg && cfg.eslint) || {}), ignoreDuringBuilds: true } }"
    )
    if ext in {".ts", ".mts"}:
        import_base = "./" + backup_name[: -len(ext)]
        return "\n".join(
            [
                BRANCHBOX_FAST_PREVIEW_MARKER,
                "// @ts-nocheck",
                f'import orig from "{import_base}";',
                f"const wrap = (cfg: any) => ({patch_expr});",
                "const resolved = (orig as any)?.default ?? orig;",
                'export default typeof resolved === "function" ? async (...args: any[]) => wrap(await resolved(...args)) : wrap(resolved);',
                "",
            ]
        )

    looks_esm = ext == ".mjs" or (
        ext == ".js"
        and (
            pkg_is_esm
            or bool(re.search(r"^\s*(?:export\s+default\b|import\s+)", orig_text, re.MULTILINE))
        )
    )
    if looks_esm:
        return "\n".join(
            [
                BRANCHBOX_FAST_PREVIEW_MARKER,
                f'import * as origMod from "./{backup_name}";',
                "const orig = origMod && origMod.default !== undefined ? origMod.default : origMod;",
                f"const wrap = (cfg) => ({patch_expr});",
                'export default typeof orig === "function" ? async (...args) => wrap(await orig(...args)) : wrap(orig);',
                "",
            ]
        )

    return "\n".join(
        [
            BRANCHBOX_FAST_PREVIEW_MARKER,
            f'const orig = require("./{backup_name}");',
            "const resolved = orig && orig.__esModule ? orig.default : orig;",
            f"const wrap = (cfg) => ({patch_expr});",
            'module.exports = typeof resolved === "function" ? async (...args) => wrap(await resolved(...args)) : wrap(resolved);',
            "",
        ]
    )


def inject_nextjs_fast_preview_guard(node_dir: Path) -> str | None:
    """Safely wrap or create next.config.* in workspace to skip TS & ESLint checks."""
    if not _is_nextjs_dir(node_dir):
        return None

    existing = next((name for name in _NEXT_CONFIG_CANDIDATES if (node_dir / name).is_file()), None)
    pkg_is_esm = False
    pkg_path = node_dir / "package.json"
    if pkg_path.is_file():
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
            pkg_is_esm = isinstance(pkg, dict) and pkg.get("type") == "module"
        except Exception:
            pkg_is_esm = False

    if existing is not None:
        orig_path = node_dir / existing
        orig_text = orig_path.read_text(encoding="utf-8", errors="replace")
        if BRANCHBOX_FAST_PREVIEW_MARKER in orig_text:
            return None
        ext = orig_path.suffix
        backup_name = f"next.config.branchbox_orig{ext}"
        backup_path = node_dir / backup_name
        if backup_path.exists():
            return None
        wrapper = _build_nextjs_wrapper_source(
            ext=ext,
            backup_name=backup_name,
            pkg_is_esm=pkg_is_esm,
            orig_text=orig_text,
        )
        orig_path.rename(backup_path)
        try:
            orig_path.write_text(wrapper, encoding="utf-8")
        except Exception:
            if not orig_path.exists() and backup_path.exists():
                backup_path.rename(orig_path)
            raise
        return f"Wrapped {existing} with typescript.ignoreBuildErrors and eslint.ignoreDuringBuilds"

    mjs_path = node_dir / "next.config.mjs"
    mjs_path.write_text(
        "\n".join(
            [
                BRANCHBOX_FAST_PREVIEW_MARKER,
                "export default {",
                "  typescript: { ignoreBuildErrors: true },",
                "  eslint: { ignoreDuringBuilds: true },",
                "};",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return "Created next.config.mjs with typescript.ignoreBuildErrors and eslint.ignoreDuringBuilds"


def apply_fast_preview_node_guards(
    clone_dir: Path,
    stack: DetectedStack | None = None,
    *,
    target_dir: Path | None = None,
    has_custom_build_cmd: bool = False,
    force: bool = False,
) -> list[str]:
    """Apply non-destructive Next.js config wrapper & Vite `tsc &&` strip in temp workspace.

    Never applies in ``production`` build mode or when a custom build_cmd was provided,
    unless explicitly requested for fast-preview recovery.
    """
    if has_custom_build_cmd and not force:
        return []
    if stack is not None:
        if stack.mode == "native_dockerfile":
            return []
        if stack.preview_mode != "fast":
            return []
        if not force and not stack.has_node:
            return []

    candidates: list[Path] = []
    if target_dir is not None:
        candidates.append(target_dir)
    if stack is not None:
        for rel in (stack.node_workdir, stack.node_install_dir, "."):
            p = clone_dir / rel if rel and rel != "." else clone_dir
            candidates.append(p)
    else:
        candidates.append(clone_dir)

    seen: set[Path] = set()
    actions: list[str] = []
    for raw_dir in candidates:
        if not raw_dir.is_dir():
            continue
        resolved = raw_dir.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)

        next_action = inject_nextjs_fast_preview_guard(raw_dir)
        if next_action:
            actions.append(next_action)

        pkg_path = raw_dir / "package.json"
        if pkg_path.is_file():
            try:
                pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                pkg = None
            if isinstance(pkg, dict) and isinstance(pkg.get("scripts"), dict):
                raw_build = pkg["scripts"].get("build")
                if isinstance(raw_build, str):
                    stripped, changed = strip_tsc_build_prefix(raw_build)
                    if changed and stripped:
                        pkg["scripts"]["build"] = stripped
                        pkg_path.write_text(json.dumps(pkg, indent=2) + "\n", encoding="utf-8")
                        actions.append(
                            f"Bypassed tsc prefix in package.json build script ('{raw_build}' -> '{stripped}')"
                        )
    return actions


def patch_nixpacks_dockerfile_for_heal(
    dockerfile_path: Path,
    *,
    relaxed_node_install: bool = False,
    node_max_old_space_mb: int | None = None,
) -> None:
    """Apply Auto-Heal install/memory adjustments to a generated Nixpacks Dockerfile."""
    try:
        raw = dockerfile_path.read_text(encoding="utf-8")
    except OSError:
        return
    updated = raw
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


def _sanitize_dns_part(value: str, fallback: str) -> str:
    cleaned = value.lower()
    cleaned = SLUG_INVALID_RE.sub("-", cleaned)
    cleaned = MULTI_HYPHEN_RE.sub("-", cleaned)
    cleaned = cleaned.strip("-")
    return cleaned or fallback


def build_sandbox_slug(branch: str, repo: str, session_id: str, max_len: int = 63) -> str:
    """Build an RFC-1123 compliant hostname label: <branch>--<repo>-<session_id> (max 63 chars)."""
    clean_session = re.sub(r"[^a-z0-9]", "", session_id.lower())
    if not clean_session:
        raise ValueError("session_id must contain alphanumeric characters.")

    branch_part = _sanitize_dns_part(branch, "branch")
    repo_part = _sanitize_dns_part(repo, "repo")

    suffix = f"-{clean_session}"
    max_prefix_len = max_len - len(suffix)
    max_parts_len = max_prefix_len - 2

    if len(branch_part) + len(repo_part) > max_parts_len:
        half = max_parts_len // 2
        if len(branch_part) <= half:
            repo_budget = max_parts_len - len(branch_part)
            repo_part = repo_part[:repo_budget].rstrip("-") or "r"
        elif len(repo_part) <= half:
            branch_budget = max_parts_len - len(repo_part)
            branch_part = branch_part[:branch_budget].rstrip("-") or "b"
        else:
            branch_budget = half
            repo_budget = max_parts_len - branch_budget
            branch_part = branch_part[:branch_budget].rstrip("-") or "b"
            repo_part = repo_part[:repo_budget].rstrip("-") or "r"

    slug = f"{branch_part}--{repo_part}{suffix}"
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug


def build_subroute_host(prefix: str, slug: str, domain: str) -> str:
    """Build RFC-1123 compliant <prefix>--<slug>.<domain> keeping label <= 63 chars."""
    clean_prefix = _sanitize_dns_part(prefix, "svc")
    max_slug_len = 63 - len(clean_prefix) - 2  # reserve '<prefix>--'
    if len(slug) <= max_slug_len:
        label = f"{clean_prefix}--{slug}"
    else:
        # Preserve trailing -<8char session id> if present
        if "-" in slug:
            head, sid = slug.rsplit("-", 1)
            allowed_head = max(1, max_slug_len - len(sid) - 1)
            trimmed = head[:allowed_head].rstrip("-") or "app"
            label = f"{clean_prefix}--{trimmed}-{sid}"
        else:
            label = f"{clean_prefix}--{slug[:max_slug_len].rstrip('-')}"
    return f"{label}.{domain}"


async def _read_stream(
    stream: asyncio.StreamReader | None,
    log_cb: Callable[[str], Awaitable[None]],
) -> None:
    if stream is None:
        return

    buffer = ""
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        text = chunk.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        buffer += text
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            cleaned = ANSI_ESCAPE_RE.sub("", line).rstrip()
            if cleaned:
                await log_cb(cleaned)

    if buffer:
        cleaned = ANSI_ESCAPE_RE.sub("", buffer).rstrip()
        if cleaned:
            await log_cb(cleaned)


async def _run_streaming_command(
    cmd: list[str],
    env: dict[str, str],
    log_cb: Callable[[str], Awaitable[None]],
    *,
    timeout_seconds: int | None = None,
    step_label: str = "command",
) -> int:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        limit=1024 * 1024,
        start_new_session=True,
    )

    async def _run_and_wait() -> int:
        await asyncio.gather(
            _read_stream(proc.stdout, log_cb),
            _read_stream(proc.stderr, log_cb),
        )
        return await proc.wait()

    try:
        if timeout_seconds is not None and timeout_seconds > 0:
            return await asyncio.wait_for(_run_and_wait(), timeout=timeout_seconds)
        return await _run_and_wait()
    except TimeoutError as exc:
        await log_cb(
            f"[timeout] {step_label} exceeded {timeout_seconds}s limit; terminating process group..."
        )
        await kill_process_group(proc)
        raise BuildError(
            f"{step_label} timed out after {timeout_seconds}s and its process group was killed."
        ) from exc
    except asyncio.CancelledError:
        await kill_process_group(proc)
        raise


async def shallow_clone_repo(
    clone_url: str,
    branch: str,
    dest_dir: Path,
    log_cb: Callable[[str], Awaitable[None]],
    *,
    timeout_seconds: int = 60,
    token: str = "",
    allow_submodules: bool = False,
) -> str:
    if dest_dir.exists():
        await asyncio.to_thread(shutil.rmtree, dest_dir, True)
    await asyncio.to_thread(dest_dir.parent.mkdir, parents=True, exist_ok=True)

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"

    await log_cb(f"[git] Cloning {clone_url} (branch: {branch}) into {dest_dir}")
    cmd = ["git", *git_auth_header_args(clone_url, token)]
    cmd.extend(
        [
            "clone",
            "--progress",
            "--depth",
            "1",
            "--single-branch",
            "--no-tags",
            *(["--recurse-submodules", "--shallow-submodules"] if allow_submodules else []),
            "--branch",
            branch,
            "--",
            clone_url,
            str(dest_dir),
        ]
    )
    rc = await _run_streaming_command(
        cmd,
        env=env,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"git clone ({branch})",
    )
    if rc != 0:
        raise BuildError(f"git clone failed with exit code {rc} for branch '{branch}'.")

    rev_proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(dest_dir),
        "rev-parse",
        "HEAD",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout_bytes, stderr_bytes = await rev_proc.communicate()
    if rev_proc.returncode != 0:
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise BuildError(f"Failed to resolve commit SHA: {err}")

    commit_sha = stdout_bytes.decode("utf-8", errors="replace").strip()
    await log_cb(f"[git] Checked out commit {commit_sha[:12]}")
    return commit_sha


async def inspect_nixpacks_plan(clone_dir: Path) -> dict:
    # Legacy API retained for stored preview plans; planning now runs in the worker.
    return {}


async def build_with_railpack(
    clone_dir: Path,
    image_name: str,
    docker_buildkit: bool,
    log_cb: Callable[[str], Awaitable[None]],
    start_cmd: str | None = None,
    build_cmd: str | None = None,
    pkgs: list[str] | None = None,
    *,
    timeout_seconds: int = 300,
    build_worker_url: str = "",
    build_worker_token: str = "",
    require_build_worker: bool = False,
    build_secrets: dict[str, str] | None = None,
    cache_registry: str = "",
    cache_key: str = "",
    telemetry_out: dict[str, Any] | None = None,
    relaxed_node_install: bool = False,
    node_max_old_space_mb: int | None = None,
    exclude_vcs_context: bool = True,
    root_subdir: str = ".",
) -> None:
    """Plan and build through the isolated Railpack worker; secrets never become build args."""
    if not build_worker_url.strip():
        raise BuildError("Railpack requires BUILD_WORKER_URL; configure the isolated build worker.")
    effective_dir = clone_dir
    clean_subdir = (root_subdir or ".").strip().strip("/")
    if clean_subdir and clean_subdir != ".":
        base_resolved = clone_dir.resolve()
        candidate_dir = (base_resolved / clean_subdir).resolve()
        if not candidate_dir.is_relative_to(base_resolved) or not candidate_dir.is_dir():
            raise BuildError(f"Invalid monorepo root directory '{root_subdir}' for Railpack build.")
        effective_dir = candidate_dir
    if not exclude_vcs_context:
        await asyncio.to_thread(scrub_git_config_credentials, effective_dir)
    state = await asyncio.to_thread(_snapshot_dockerignore_state, effective_dir)
    await asyncio.to_thread(_ensure_fast_dockerignore, effective_dir, exclude_vcs=exclude_vcs_context)
    await asyncio.to_thread(_scrub_env_files, effective_dir)
    try:
        await log_cb("[railpack] Preparing build plan in isolated worker")
        await _build_via_worker(
            clone_dir=effective_dir, dockerfile_path=effective_dir / "railpack-plan.json",
            image_name=image_name, mode="railpack", build_worker_url=build_worker_url,
            build_worker_token=build_worker_token, log_cb=log_cb,
            timeout_seconds=timeout_seconds, nix_start_cmd=start_cmd,
            nix_build_cmd=build_cmd, nix_pkgs=pkgs, build_secrets=build_secrets,
            cache_registry=cache_registry, cache_key=cache_key,
            telemetry_out=telemetry_out, include_vcs=not exclude_vcs_context,
            export_cache=True, export_cache_mode="max", project_cache_id=cache_key,
        )
    finally:
        await asyncio.to_thread(_restore_dockerignore_state, effective_dir, state)


# Compatibility for saved preview modes and integrations; no Nixpacks binary is used.
build_with_nixpacks = build_with_railpack


def can_use_fast_standard(clone_dir: Path, stack: DetectedStack) -> bool:
    """Return True when a single-service Python or Node app can build via cached slim base images."""
    if stack.mode not in {"standard", "nixpacks"}:
        return False
    if stack.has_go or (clone_dir / "go.mod").is_file():
        return False
    if (stack.has_python and stack.has_node) or (not stack.has_python and not stack.has_node):
        return False
    if not stack.services:
        return False
    for cfg in ("nixpacks.toml", "nixpacks.json", "railway.toml", "railway.json"):
        if (clone_dir / cfg).is_file():
            return False
    if stack.has_python and not stack.python_requirements_files:
        has_pyproject = (clone_dir / "pyproject.toml").is_file()
        for alt in ("Pipfile", "poetry.lock", "setup.py"):
            if (clone_dir / alt).is_file() and (alt != "setup.py" or not has_pyproject):
                return False
    return True


def list_available_prewarmed_images(
    docker_client: docker.DockerClient | None = None,
) -> list[str]:
    """Return pre-warmed BranchBox base image tags present in the local Docker daemon."""
    close_client = False
    client = docker_client
    if client is None:
        try:
            client = docker.from_env()
            close_client = True
        except DockerException:
            return []
    found: list[str] = []
    try:
        for candidate in PREWARMED_IMAGE_CANDIDATES:
            try:
                client.images.get(candidate)
                found.append(candidate)
            except (ImageNotFound, DockerException):
                continue
    finally:
        if close_client and client is not None:
            client.close()
    return found


def _get_image_python_minor(image_obj: object) -> str | None:
    try:
        labels = getattr(image_obj, "labels", None) or {}
        if isinstance(labels, dict) and labels.get("branchbox.python"):
            return str(labels["branchbox.python"]).strip()
        attrs = getattr(image_obj, "attrs", None) or {}
        env_list = ((attrs.get("Config") or {}).get("Env") or []) if isinstance(attrs, dict) else []
        for entry in env_list:
            if isinstance(entry, str) and entry.startswith("PYTHON_VERSION="):
                val = entry.split("=", 1)[1].strip()
                parts = val.split(".")
                if len(parts) >= 2:
                    return f"{parts[0]}.{parts[1]}"
    except Exception as exc:
        logger.debug("Could not inspect Python version on image: %s", exc)
    return None


def _get_image_node_major(image_obj: object) -> int | None:
    try:
        labels = getattr(image_obj, "labels", None) or {}
        if isinstance(labels, dict) and labels.get("branchbox.node"):
            raw = str(labels["branchbox.node"]).strip().split(".", 1)[0]
            if raw.isdigit():
                return int(raw)
        attrs = getattr(image_obj, "attrs", None) or {}
        env_list = ((attrs.get("Config") or {}).get("Env") or []) if isinstance(attrs, dict) else []
        for entry in env_list:
            if isinstance(entry, str) and entry.startswith("NODE_VERSION="):
                raw = entry.split("=", 1)[1].strip().split(".", 1)[0]
                if raw.isdigit():
                    return int(raw)
    except Exception as exc:
        logger.debug("Could not inspect Node version on image: %s", exc)
    return None


def select_prewarmed_base_image(
    stack: DetectedStack,
    docker_client: docker.DockerClient | None = None,
    *,
    force_cold: bool = False,
) -> str | None:
    """Choose the best locally cached pre-warmed base image compatible with the detected stack."""
    if force_cold:
        return None

    if stack.has_node and (stack.has_python or stack.has_c or stack.has_mosquitto or stack.has_ml):
        candidates = [PREWARMED_BASE_POLYGLOT]
    elif stack.has_python or stack.has_c or stack.has_mosquitto or stack.has_ml:
        candidates = [PREWARMED_BASE_PYTHON_ML, PREWARMED_BASE_POLYGLOT]
    elif stack.has_node:
        candidates = [PREWARMED_BASE_NODE20, PREWARMED_BASE_POLYGLOT]
    else:
        candidates = []

    if not candidates:
        return None

    close_client = False
    client = docker_client
    if client is None:
        try:
            client = docker.from_env()
            close_client = True
        except DockerException:
            return None

    desired_py = stack.python_version_hint or "3.12"
    try:
        for candidate in candidates:
            try:
                img_obj = client.images.get(candidate)
                if stack.has_python:
                    img_py = _get_image_python_minor(img_obj)
                    if img_py and img_py != desired_py:
                        # Skip e.g. stale Python 3.11 base when repo needs 3.12, or 3.12 base when repo pins <3.12
                        continue
                if stack.has_node:
                    img_node = _get_image_node_major(img_obj)
                    if img_node is not None and img_node < 22 and candidate in (PREWARMED_BASE_NODE20, PREWARMED_BASE_POLYGLOT):
                        # Avoid stale Node 20 base images for modern Node 22+ packages unless no cold fallback
                        continue
                return candidate
            except (ImageNotFound, DockerException):
                continue
    finally:
        if close_client and client is not None:
            client.close()
    return None


def _write_entrypoint_script(meta_dir: Path) -> Path:
    meta_dir.mkdir(parents=True, exist_ok=True)
    entry_tmpl = _JINJA_ENV.get_template("branchbox-entry.sh.j2")
    entry_path = meta_dir / "branchbox-entry.sh"
    entry_path.write_text(entry_tmpl.render(), encoding="utf-8")
    os.chmod(entry_path, 0o755)  # noqa: S103 - executable by non-root sandbox UIDs
    pip_src = TEMPLATES_DIR / "bb_pip_install.py"
    if pip_src.is_file():
        pip_dst = meta_dir / "bb_pip_install.py"
        pip_dst.write_text(pip_src.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(pip_dst, 0o644)
    node_build_src = TEMPLATES_DIR / "bb_node_build.mjs"
    if node_build_src.is_file():
        node_build_dst = meta_dir / "bb_node_build.mjs"
        node_build_dst.write_text(node_build_src.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(node_build_dst, 0o644)
    cred_src = TEMPLATES_DIR / "git-credential-branchbox"
    if cred_src.is_file():
        cred_dst = meta_dir / "git-credential-branchbox"
        cred_dst.write_text(cred_src.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(cred_dst, 0o755)  # noqa: S103 - executable by non-root sandbox UIDs
    prune_src = TEMPLATES_DIR / "bb_prune_supervisor.py"
    if prune_src.is_file():
        prune_dst = meta_dir / "bb_prune_supervisor.py"
        prune_dst.write_text(prune_src.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(prune_dst, 0o644)
    return entry_path


SECRET_IGNORE_RULES = [
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "*.pem",
    "*.key",
]


def _scrub_env_files(clone_dir: Path) -> None:
    """Remove local .env secret files from clone_dir prior to packaging or building an image."""
    for candidate in clone_dir.rglob(".env*"):
        if candidate.is_file() and candidate.name in {".env", ".env.local", ".env.prod", ".env.production"}:
            try:
                candidate.unlink()
            except OSError:
                pass


def scrub_git_config_credentials(clone_dir: Path) -> None:
    """Strip any embedded credentials/extraheaders from .git/config and normalize GitHub remotes."""
    git_cfg = clone_dir / ".git" / "config"
    if not git_cfg.is_file():
        return
    try:
        raw_lines = git_cfg.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return

    cleaned_lines: list[str] = []
    changed = False
    for line in raw_lines:
        stripped = line.strip()
        if re.match(r"^extraheader\s*=", stripped, re.IGNORECASE):
            changed = True
            continue
        url_match = re.match(r"^(\s*url\s*=\s*)(.+)$", line)
        if url_match:
            prefix, raw_url = url_match.group(1), url_match.group(2).strip()
            new_url = raw_url
            if new_url.startswith("git@github.com:"):
                new_url = "https://github.com/" + new_url[len("git@github.com:") :]
            elif new_url.startswith("ssh://git@github.com/"):
                new_url = "https://github.com/" + new_url[len("ssh://git@github.com/") :]
            else:
                new_url = re.sub(r"^(https?://)[^/@\s]+@([^/\s]+)", r"\1\2", new_url)
            if new_url != raw_url:
                line = f"{prefix}{new_url}"
                changed = True
        cleaned_lines.append(line)

    if changed:
        try:
            git_cfg.write_text("\n".join(cleaned_lines) + "\n", encoding="utf-8")
        except OSError:
            pass


def _repair_contained_symlinks(clone_dir: Path) -> int:
    """Repoint dangling absolute host symlinks (e.g. /home/user/repo/dir) to matching in-repo targets."""
    root = clone_dir.resolve()
    repaired = 0
    for candidate in clone_dir.rglob("*"):
        if ".git" in candidate.parts or "node_modules" in candidate.parts:
            continue
        if not candidate.is_symlink() or candidate.exists():
            continue
        try:
            raw_target = os.readlink(candidate)
        except OSError:
            continue
        target_path = Path(raw_target)
        if not target_path.is_absolute():
            continue
        target_name = target_path.name
        if not target_name:
            continue
        for fallback in (candidate.parent / target_name, root / target_name):
            if not fallback.exists():
                continue
            try:
                resolved_fallback = fallback.resolve()
            except OSError:
                continue
            if not resolved_fallback.is_relative_to(root):
                continue
            rel_link = os.path.relpath(resolved_fallback, candidate.parent)
            candidate.unlink()
            candidate.symlink_to(rel_link)
            repaired += 1
            break
    return repaired


_REGISTRY_BASE_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}
_REGISTRY_BASE_DIGEST_CACHE: dict[tuple[str, str], tuple[float, str]] = {}


def _sanitize_project_cache_id(project_cache_id: str | None) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]", "-", (project_cache_id or "").strip()).strip(".-")
    return cleaned[:48]


def _format_worker_registry_ref(cache_registry: str, subpath: str, tag: str) -> str:
    clean_reg = cache_registry.strip().rstrip("/").removeprefix("http://").removeprefix("https://")
    return f"{clean_reg}/{subpath.strip('/')}:{tag}"


def _worker_base_candidate(stack: DetectedStack, *, mode: str) -> str | None:
    """Pick a prewarmed base variant cached in the local worker registry when compatible."""
    desired_py = stack.python_version_hint or "3.12"
    if stack.has_node and (stack.has_python or stack.has_c or stack.has_mosquitto or stack.has_ml):
        if stack.has_python and desired_py != "3.12":
            return None
        return PREWARMED_BASE_POLYGLOT
    if not stack.has_go and not stack.has_rust and (
        stack.has_ml
        or stack.has_c
        or stack.has_mosquitto
        or (stack.has_python and not stack.has_node and desired_py == "3.12")
    ):
        if stack.has_python and desired_py != "3.12":
            return None
        return PREWARMED_BASE_PYTHON_ML
    if mode in {"standard", "fast_standard"} and stack.has_node:
        return PREWARMED_BASE_NODE20
    return None


def is_prewarmed_base_error(exc: BaseException) -> bool:
    """Return True when a BuildError indicates missing/unreachable pre-warmed base metadata."""
    err_lower = str(exc).lower()
    if any(
        tok in err_lower
        for tok in (
            "failed to resolve source metadata",
            "manifest",
            "pull access denied",
            "connection refused",
        )
    ):
        return True
    return (
        ("not found" in err_lower or "registry" in err_lower)
        and "did not complete successfully" not in err_lower
        and "exit code: 127" not in err_lower
    )


async def _registry_get_base_info(cache_registry: str, base_tag: str) -> tuple[bool, str]:
    clean_reg = cache_registry.strip().rstrip("/")
    if not clean_reg or not base_tag:
        return False, ""
    repo_name = base_tag.split(":", 1)[0]
    tag = base_tag.split(":", 1)[1] if ":" in base_tag else "latest"
    cache_k = (clean_reg, base_tag)
    now = time.monotonic()
    cached = _REGISTRY_BASE_CACHE.get(cache_k)
    if cached is not None and (now - cached[0]) < (60.0 if cached[1] else 15.0):
        digest_cached = _REGISTRY_BASE_DIGEST_CACHE.get(cache_k)
        digest = digest_cached[1] if digest_cached and cached[1] else ""
        return cached[1], digest
    scheme = "http"
    reg_host = clean_reg
    if "://" in clean_reg:
        scheme, reg_host = clean_reg.split("://", 1)
    url = f"{scheme}://{reg_host}/v2/branchbox/{repo_name}/manifests/{tag}"
    headers = {
        "Accept": (
            "application/vnd.docker.distribution.manifest.v2+json, "
            "application/vnd.oci.image.manifest.v1+json, "
            "application/vnd.oci.image.index.v1+json, "
            "application/vnd.docker.distribution.manifest.list.v2+json"
        )
    }
    ok = False
    digest = ""
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            resp = await client.head(url, headers=headers)
            if resp.status_code == 405:
                resp = await client.get(url, headers=headers)
            ok = resp.status_code == 200
            if ok:
                digest = str(resp.headers.get("Docker-Content-Digest") or "").strip()
    except Exception:
        ok = False
        digest = ""
    _REGISTRY_BASE_CACHE[cache_k] = (now, ok)
    _REGISTRY_BASE_DIGEST_CACHE[cache_k] = (now, digest)
    return ok, digest


async def _registry_has_prewarmed_base(cache_registry: str, base_tag: str) -> bool:
    ok, _ = await _registry_get_base_info(cache_registry, base_tag)
    return ok


_DEPS_EXTRA_MANIFEST_NAMES = frozenset(
    {
        "Cargo.toml",
        "Cargo.lock",
        "go.mod",
        "go.sum",
        "CMakeLists.txt",
        "Makefile",
        "meson.build",
        "apt.txt",
        "Aptfile",
    }
)


def compute_deps_layer_hash(
    clone_dir: Path,
    stack: DetectedStack,
    *,
    mode: str,
    prewarmed_base: str | None = None,
    base_digest: str = "",
    relaxed_node_install: bool = False,
) -> str:
    """Compute a deterministic hash covering OS/language dependency installation inputs."""
    hasher = hashlib.sha256()
    req_files = set(stack.python_requirements_files or [])
    relpaths = _walk_manifest_relpaths(clone_dir)
    manifest_hashes: list[list[str]] = []
    for rel in relpaths:
        name = Path(rel).name
        is_req = rel in req_files or (name.startswith("requirements") and name.endswith(".txt"))
        if not (
            name in _NODE_MANIFEST_NAMES
            or name in _PYTHON_MANIFEST_NAMES
            or name in _DEPS_EXTRA_MANIFEST_NAMES
            or is_req
        ):
            continue
        file_path = clone_dir / rel
        if not file_path.is_file():
            continue
        try:
            data = file_path.read_bytes()
        except OSError:
            continue
        manifest_hashes.append([rel, hashlib.sha256(data).hexdigest()])

    payload = {
        "v": "deps-v2",
        "install_cmd": stack.install_cmd,
        "mode": mode,
        "prewarmed_base": prewarmed_base or "",
        "base_digest": base_digest,
        "relaxed_node_install": bool(relaxed_node_install),
        "has_python": bool(stack.has_python),
        "python_version_hint": stack.python_version_hint,
        "python_tool": stack.python_tool,
        "python_requirements_files": sorted(req_files),
        "inferred_python_packages": sorted(stack.inferred_python_packages or []),
        "apt_pkgs": sorted(stack.apt_pkgs or []),
        "has_node": bool(stack.has_node),
        "node_package_manager": stack.node_package_manager,
        "node_workdir": stack.node_workdir,
        "node_install_dir": stack.node_install_dir,
        "install_cmd": stack.install_cmd or "",
        "has_go": bool(stack.has_go),
        "has_rust": bool(stack.has_rust),
        "has_c": bool(stack.has_c),
        "has_mosquitto": bool(stack.has_mosquitto),
        "manifests": manifest_hashes,
    }
    hasher.update(json.dumps(payload, sort_keys=True).encode("utf-8"))
    return hasher.hexdigest()[:24]


def _rewrite_dockerfile_worker_base(dockerfile_path: Path, base_tag: str, cache_registry: str) -> None:
    clean_reg = cache_registry.strip().rstrip("/").removeprefix("http://").removeprefix("https://")
    if not clean_reg or not base_tag:
        return
    try:
        text = dockerfile_path.read_text(encoding="utf-8")
    except OSError:
        return
    updated = text.replace(f"FROM {base_tag}", f"FROM {clean_reg}/branchbox/{base_tag}", 1)
    if updated != text:
        dockerfile_path.write_text(updated, encoding="utf-8")


async def _resolve_worker_prewarmed_base(
    *,
    stack: DetectedStack,
    mode: str,
    build_worker_url: str,
    cache_registry: str,
    force_cold: bool,
    docker_client: docker.DockerClient | None,
) -> str | None:
    if force_cold:
        return None
    if not build_worker_url.strip():
        return await asyncio.to_thread(select_prewarmed_base_image, stack, docker_client, force_cold=False)
    clean_reg = cache_registry.strip().rstrip("/")
    if not clean_reg:
        return None
    candidate = _worker_base_candidate(stack, mode=mode)
    if candidate is None:
        return None
    cached = _REGISTRY_BASE_CACHE.get((clean_reg, candidate))
    if cached is not None and not cached[1] and (time.monotonic() - cached[0]) < 15.0:
        return None
    # Note: orchestrator sits on branchbox-build-ctrl (isolated from registry:5000 on branchbox-build-sandbox),
    # so only mark negative if local registry probe specifically succeeded/failed or worker build fails.
    return candidate


def mark_worker_prewarmed_unavailable(cache_registry: str, base_tag: str) -> None:
    clean_reg = cache_registry.strip().rstrip("/")
    if clean_reg and base_tag:
        _REGISTRY_BASE_CACHE[(clean_reg, base_tag)] = (time.monotonic(), False)


_DOCKERIGNORE_TRANSIENT_CACHES = (
    "**/__pycache__",
    "**/*.pyc",
    "**/*.pyo",
    ".pytest_cache",
    "**/.pytest_cache",
    ".mypy_cache",
    "**/.mypy_cache",
    ".ruff_cache",
    "**/.ruff_cache",
    ".agents",
    ".claude",
    ".cursor",
    ".gemini",
    ".codex",
    ".windsurf",
    ".gradle",
    "**/.gradle",
    ".next/cache",
    "**/.next/cache",
    ".nuxt",
    "**/.nuxt",
    ".svelte-kit",
    "**/.svelte-kit",
    ".turbo",
    "**/.turbo",
    ".parcel-cache",
    "**/.parcel-cache",
    "node_modules",
    "**/node_modules",
    ".venv",
    "**/.venv",
    "venv",
    "**/venv",
    "coverage",
    "**/coverage",
)


_SYNTHETIC_DOCKERIGNORE_MARKER = "# branchbox-synthetic-dockerignore"
_AUGMENTED_DOCKERIGNORE_MARKER = "# branchbox-augmented-dockerignore"


def _ensure_fast_dockerignore(clone_dir: Path, *, exclude_vcs: bool = True) -> None:
    """Exclude .env secrets (always) and .git/transient caches from Docker build contexts while preserving .branchbox."""
    dockerignore_path = clone_dir / ".dockerignore"
    required_unignore = ["!.branchbox", "!.branchbox/**"]
    default_ignores = [
        ".dockerignore",
        *((".git", ".git/**") if exclude_vcs else ()),
        *_DOCKERIGNORE_TRANSIENT_CACHES,
        *SECRET_IGNORE_RULES,
    ]
    if not dockerignore_path.is_file():
        lines = [_SYNTHETIC_DOCKERIGNORE_MARKER, *default_ignores, *required_unignore]
        dockerignore_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return

    existing_lines = dockerignore_path.read_text(encoding="utf-8", errors="replace").splitlines()
    raw_stripped = {ln.strip() for ln in existing_lines if ln.strip() and not ln.strip().startswith("#")}
    norm_stripped = {ln.rstrip("/") for ln in raw_stripped}
    has_marker = any(
        ln.strip() in {_SYNTHETIC_DOCKERIGNORE_MARKER, _AUGMENTED_DOCKERIGNORE_MARKER}
        for ln in existing_lines
    )
    additions: list[str] = []
    if exclude_vcs and ".git" not in norm_stripped and "**/.git" not in norm_stripped:
        additions.extend([".git", ".git/**"])
    for cache_rule in _DOCKERIGNORE_TRANSIENT_CACHES:
        base_rule = cache_rule.removeprefix("**/").rstrip("/")
        if (
            cache_rule not in raw_stripped
            and cache_rule.rstrip("/") not in norm_stripped
            and base_rule not in norm_stripped
            and f"!{cache_rule}" not in raw_stripped
            and f"!{base_rule}" not in raw_stripped
        ):
            additions.append(cache_rule)
    for sec_rule in SECRET_IGNORE_RULES:
        if sec_rule not in raw_stripped:
            additions.append(sec_rule)
    for entry in required_unignore:
        if entry not in raw_stripped:
            additions.append(entry)
    if additions:
        body = "\n".join(existing_lines).rstrip("\n")
        extra_lines = additions if has_marker else [_AUGMENTED_DOCKERIGNORE_MARKER, *additions]
        dockerignore_path.write_text(
            (body + "\n" if body else "") + "\n".join(extra_lines) + "\n",
            encoding="utf-8",
        )


def _snapshot_dockerignore_state(clone_dir: Path) -> tuple[bool, bytes]:
    dockerignore_path = clone_dir / ".dockerignore"
    if dockerignore_path.is_file():
        return True, dockerignore_path.read_bytes()
    return False, b""


def _restore_dockerignore_state(clone_dir: Path, state: tuple[bool, bytes]) -> None:
    dockerignore_path = clone_dir / ".dockerignore"
    existed, content = state
    try:
        if existed:
            dockerignore_path.write_bytes(content)
        else:
            dockerignore_path.unlink(missing_ok=True)
    except OSError:
        pass


_MANIFEST_SCAN_SKIP_DIRS = {
    ".git",
    ".branchbox",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    ".parcel-cache",
    "dist",
    "build",
    "target",
    "Pods",
    "DerivedData",
}

_NODE_MANIFEST_NAMES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        "yarn.lock",
        ".yarnrc",
        ".yarnrc.yml",
        "bun.lockb",
        "bun.lock",
        ".npmrc",
        ".nvmrc",
        ".node-version",
    }
)

_PYTHON_MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        "poetry.lock",
        "poetry.toml",
        "Pipfile",
        "Pipfile.lock",
        "setup.py",
        "setup.cfg",
    }
)


def _walk_manifest_relpaths(clone_dir: Path, *, max_depth: int = 4) -> list[str]:
    """Return sorted repo-relative POSIX paths within clone_dir, pruning heavy/VCS directories."""
    root = clone_dir.resolve()
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirpath_p = Path(dirpath)
        rel_dir = dirpath_p.relative_to(root)
        depth = 0 if rel_dir == Path(".") else len(rel_dir.parts)
        kept_dirs: list[str] = []
        if depth < max_depth:
            for d in sorted(dirnames):
                if d in _MANIFEST_SCAN_SKIP_DIRS:
                    continue
                full_d = dirpath_p / d
                if full_d.is_symlink():
                    continue
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            full_f = dirpath_p / fname
            if full_f.is_symlink():
                try:
                    if not full_f.resolve().is_relative_to(root):
                        continue
                except OSError:
                    continue
            rel = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
            found.append(rel)
    return found


def _build_copy_lines(relpaths: list[str], *, dest_root: str = "/app") -> list[str]:
    """Group repo-relative files by parent directory into valid Docker COPY lines."""
    grouped: dict[str, list[str]] = {}
    for rel in sorted(set(relpaths)):
        if "\n" in rel or "\r" in rel:
            continue
        parent = Path(rel).parent.as_posix()
        grouped.setdefault(parent, []).append(rel)

    root_norm = dest_root.rstrip("/") or "/"
    lines: list[str] = []
    for parent in sorted(grouped):
        files = grouped[parent]
        if parent == ".":
            dest_dir = "./" if root_norm == "." else f"{root_norm}/"
        else:
            dest_dir = f"{parent}/" if root_norm == "." else f"{root_norm}/{parent}/"
        if any(any(ch.isspace() or ch in {'"', "[", "]"} for ch in p) for p in [*files, dest_dir]):
            lines.append("COPY " + json.dumps([*files, dest_dir]))
        else:
            lines.append(f"COPY {' '.join(files)} {dest_dir}")
    return lines


def _collect_node_manifest_copy_lines(relpaths: list[str], *, dest_root: str = "/app") -> list[str]:
    selected: list[str] = []
    for rel in relpaths:
        p = Path(rel)
        name = p.name
        parts = p.parts
        if name in _NODE_MANIFEST_NAMES:
            selected.append(rel)
        elif "prisma" in parts[:-1] and p.suffix == ".prisma":
            selected.append(rel)
        elif "patches" in parts[:-1]:
            selected.append(rel)
        elif len(parts) >= 3 and parts[0] == ".yarn" and parts[1] in {"releases", "plugins"}:
            selected.append(rel)
    return _build_copy_lines(selected, dest_root=dest_root)


def _collect_python_manifests(
    relpaths: list[str],
    *,
    exclude_files: list[str] | None = None,
    dest_root: str = "/app",
) -> tuple[list[str], list[str]]:
    excluded = {f.lstrip("./") for f in (exclude_files or [])}
    manifest_files: list[str] = []
    pp_dirs: list[str] = []
    root_norm = dest_root.rstrip("/") or "/app"
    for rel in relpaths:
        p = Path(rel)
        if p.name in _PYTHON_MANIFEST_NAMES and rel not in excluded:
            manifest_files.append(rel)
        if p.name == "pyproject.toml" and len(p.parts) <= 3:
            pp_dir = root_norm if p.parent == Path(".") else f"{root_norm}/{p.parent.as_posix()}"
            if pp_dir not in pp_dirs:
                pp_dirs.append(pp_dir)
    return _build_copy_lines(manifest_files, dest_root=dest_root), pp_dirs


def _noneditable_pyproject_dirs(pp_dirs: list[str], stack: DetectedStack) -> list[str]:
    editable_dirs = {(Path("/app") / pkg).as_posix() for pkg in stack.python_editable_packages}
    return [directory for directory in pp_dirs if directory not in editable_dirs]


def _collect_go_manifests(relpaths: list[str], *, dest_root: str = "/app") -> tuple[list[str], list[str]]:
    go_mods: set[str] = {Path(rel).parent.as_posix() for rel in relpaths if Path(rel).name == "go.mod"}
    if not go_mods:
        return [], []
    selected = [
        rel
        for rel in relpaths
        if Path(rel).name in {"go.mod", "go.sum"} and Path(rel).parent.as_posix() in go_mods
    ]
    root_norm = dest_root.rstrip("/") or "/app"
    dirs = [root_norm if d == "." else f"{root_norm}/{d}" for d in sorted(go_mods)]
    return _build_copy_lines(selected, dest_root=dest_root), dirs


def _collect_rust_manifest_copy_lines(relpaths: list[str], *, dest_root: str = "/app") -> list[str]:
    selected: list[str] = []
    for rel in relpaths:
        p = Path(rel)
        if p.name in {"Cargo.toml", "Cargo.lock"} or (len(p.parts) >= 2 and p.parts[-2] == ".cargo" and p.name == "config.toml"):
            selected.append(rel)
    return _build_copy_lines(selected, dest_root=dest_root)


_STATIC_CONTEXT_SKIP_DIRS = {
    ".git",
    ".agents",
    ".claude",
    ".cursor",
    ".gemini",
    ".codex",
    ".windsurf",
    ".idea",
    ".vscode",
    ".gradle",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    ".parcel-cache",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "coverage",
    "Pods",
    "DerivedData",
}


def _should_skip_context_dir(parent_dir: Path, name: str, rel_dir: Path, full_dir: Path) -> bool:
    if name in _STATIC_CONTEXT_SKIP_DIRS:
        return True
    if name == "cache" and rel_dir.name == ".next":
        return True
    if name == "target" and (
        (parent_dir / "Cargo.toml").is_file()
        or (parent_dir / "pom.xml").is_file()
        or (full_dir / "CACHEDIR.TAG").is_file()
        or (full_dir / "debug").is_dir()
        or (full_dir / "release").is_dir()
    ):
        return True
    if name == "build" and (
        "android" in rel_dir.parts
        or (parent_dir / "build.gradle").is_file()
        or (parent_dir / "build.gradle.kts").is_file()
        or (full_dir / "intermediates").is_dir()
        or (full_dir / "outputs").is_dir()
    ):
        return True
    return False


def _create_sanitized_context_tar(
    clone_dir: Path,
    tar_path: Path,
    *,
    exclude_vcs: bool = True,
) -> None:
    root = clone_dir.resolve()
    with tarfile.open(tar_path, "w:gz", compresslevel=1) as tf:
        for dirpath, dirnames, filenames in os.walk(root):
            kept_dirs: list[str] = []
            dirpath_p = Path(dirpath)
            rel_dir = dirpath_p.relative_to(root)
            for d in sorted(dirnames):
                full_dir = dirpath_p / d
                keep_git_dir = not exclude_vcs and (d == ".git" or ".git" in rel_dir.parts)
                if not keep_git_dir and _should_skip_context_dir(dirpath_p, d, rel_dir, full_dir):
                    continue
                if full_dir.is_symlink():
                    try:
                        if full_dir.resolve().is_relative_to(root):
                            arcname = (rel_dir / d).as_posix() if rel_dir != Path(".") else d
                            tf.add(full_dir, arcname=arcname, recursive=False)
                    except OSError:
                        pass
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                if fname in {".env", ".env.local", ".env.prod", ".env.production"}:
                    continue
                full = Path(dirpath) / fname
                if full.is_symlink():
                    try:
                        if not full.resolve().is_relative_to(root):
                            continue
                    except OSError:
                        continue
                arcname = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
                tf.add(full, arcname=arcname, recursive=False)


def safe_extract_static_bundle(tar_path: Path, dest_dir: Path) -> int:
    """Extract a built static SPA archive cleanly with path-traversal guards and group-readable perms."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_root, 0o775)
    file_count = 0
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                continue
            parts = [p for p in Path(member.name.replace("\\", "/")).parts if p not in {"", "."}]
            if not parts or any(p == ".." or ":" in p for p in parts):
                continue
            if any(p == ".git" for p in parts) or parts[-1] == ".env" or parts[-1].startswith(".env."):
                continue
            target = (dest_root / Path(*parts)).resolve()
            if not target.is_relative_to(dest_root) or target == dest_root:
                continue
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                os.chmod(target, 0o775)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.chmod(target.parent, 0o775)
                src_fh = tf.extractfile(member)
                if src_fh is not None:
                    with src_fh, target.open("wb") as out_fh:
                        shutil.copyfileobj(src_fh, out_fh)
                    os.chmod(target, 0o664)
                    file_count += 1
    return file_count


def copy_static_tree(src_dir: Path, dest_dir: Path) -> int:
    """Copy a pure static site folder into dest_dir safely without secret files or symlinks."""
    src_root = src_dir.resolve()
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_root, 0o775)
    if not src_root.is_dir():
        return 0
    file_count = 0
    for walk_root, dirs, filenames in os.walk(src_root):
        rel_root = Path(walk_root).relative_to(src_root)
        dirs[:] = sorted(d for d in dirs if d not in {".git", "node_modules", ".branchbox", ".bb-meta"})
        for fname in sorted(filenames):
            if fname == ".env" or (fname.startswith(".env.") and fname not in {".env.example", ".env.sample"}):
                continue
            src_f = Path(walk_root) / fname
            if src_f.is_symlink() or not src_f.is_file():
                continue
            target = (dest_root / rel_root / fname).resolve()
            if not target.is_relative_to(dest_root):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(target.parent, 0o775)
            shutil.copy2(src_f, target)
            os.chmod(target, 0o664)
            file_count += 1
    return file_count


async def _build_via_worker(
    *,
    clone_dir: Path,
    dockerfile_path: Path,
    image_name: str,
    mode: str,
    build_worker_url: str,
    build_worker_token: str,
    log_cb: Callable[[str], Awaitable[None]],
    timeout_seconds: int,
    build_args: dict[str, str] | None = None,
    build_secrets: dict[str, str] | None = None,
    nix_start_cmd: str | None = None,
    nix_build_cmd: str | None = None,
    nix_pkgs: list[str] | None = None,
    cache_registry: str = "",
    cache_key: str = "",
    prewarmed_tag: str = "",
    telemetry_out: dict[str, Any] | None = None,
    relaxed_node_install: bool = False,
    node_max_old_space_mb: int | None = None,
    include_vcs: bool = False,
    deps_tag: str = "",
    deps_dockerfile_rel: str = "",
    app_dockerfile_rel: str = "",
    export_cache: bool = False,
    export_cache_mode: str = "",
    project_cache_id: str = "",
    export_static: bool = False,
    static_dest_dir: Path | None = None,
) -> None:
    tmp_tar = Path(tempfile.mkstemp(prefix="bb-ctx-", suffix=".tar.gz")[1])
    try:
        await asyncio.to_thread(_create_sanitized_context_tar, clone_dir, tmp_tar, exclude_vcs=not include_vcs)
        try:
            dockerfile_rel = dockerfile_path.resolve().relative_to(clone_dir.resolve()).as_posix()
        except ValueError:
            dockerfile_rel = dockerfile_path.name

        meta = {
            "image_name": image_name,
            "mode": mode,
            "dockerfile_rel": dockerfile_rel,
            "timeout_seconds": timeout_seconds,
            "build_args": build_args or {},
            "nix_start_cmd": nix_start_cmd,
            "nix_build_cmd": nix_build_cmd,
            "nix_pkgs": nix_pkgs or [],
            "cache_registry": cache_registry,
            "cache_key": cache_key,
            "prewarmed_tag": prewarmed_tag,
            "relaxed_node_install": bool(relaxed_node_install),
            "node_max_old_space_mb": node_max_old_space_mb,
            "include_vcs": bool(include_vcs),
            "deps_tag": deps_tag,
            "deps_dockerfile_rel": deps_dockerfile_rel,
            "app_dockerfile_rel": app_dockerfile_rel,
            "export_cache": bool(export_cache),
            "export_cache_mode": export_cache_mode,
            "project_cache_id": _sanitize_project_cache_id(project_cache_id),
            "export_static": bool(export_static),
        }
        headers: dict[str, str] = {}
        if build_worker_token.strip():
            headers["Authorization"] = f"Bearer {build_worker_token.strip()}"

        with tmp_tar.open("rb") as tar_fh:
            files_payload: dict[str, tuple[str | None, Any, str]] = {
                "meta": (None, json.dumps(meta), "application/json"),
                "secrets": (None, json.dumps(build_secrets or {}), "application/json"),
                "context": ("context.tar.gz", tar_fh, "application/gzip"),
            }
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds + 60.0, connect=15.0)) as client:
                async with client.stream(
                    "POST",
                    f"{build_worker_url.rstrip('/')}/builds",
                    headers=headers,
                    files=files_payload,
                ) as resp:
                    if resp.status_code >= 400:
                        err_text = (await resp.aread()).decode("utf-8", errors="replace")
                        raise BuildError(f"build-worker rejected build ({resp.status_code}): {err_text[:300]}")
                    done_ok = False
                    done_err = ""
                    done_tail: list[str] = []
                    done_artifact_id = ""
                    streamed_tail: list[str] = []
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            streamed_tail.append(line.strip())
                            if len(streamed_tail) > 40:
                                del streamed_tail[: len(streamed_tail) - 40]
                            await log_cb(line)
                            continue
                        if ev.get("type") == "log" and ev.get("line"):
                            log_line = str(ev["line"])
                            if log_line.strip():
                                streamed_tail.append(log_line.strip())
                                if len(streamed_tail) > 40:
                                    del streamed_tail[: len(streamed_tail) - 40]
                            await log_cb(log_line)
                        elif ev.get("type") == "done":
                            done_ok = bool(ev.get("ok"))
                            done_err = str(ev.get("error") or "")
                            done_artifact_id = str(ev.get("artifact_id") or "").strip()
                            raw_tail = ev.get("error_tail")
                            if isinstance(raw_tail, list):
                                done_tail = [str(x).strip() for x in raw_tail if str(x).strip()][-40:]
                            if telemetry_out is not None:
                                for tk in ("image_load_ms", "image_bytes", "registry_cache_used", "registry_fail_open"):
                                    if tk in ev:
                                        telemetry_out[tk] = ev[tk]
                    if not done_ok:
                        final_tail = done_tail or streamed_tail
                        raise BuildError(
                            done_err or f"Isolated build failed for '{image_name}'.",
                            error_tail=final_tail,
                        )
                    if export_static and static_dest_dir is not None:
                        if not done_artifact_id:
                            raise BuildError("Static export build finished without artifact_id.")
                        art_tmp = Path(tempfile.mkstemp(prefix="bb-static-", suffix=".tar.gz")[1])
                        try:
                            async with client.stream(
                                "GET",
                                f"{build_worker_url.rstrip('/')}/artifacts/{done_artifact_id}",
                                headers=headers,
                            ) as art_resp:
                                if art_resp.status_code >= 400:
                                    raise BuildError(
                                        f"Failed to download static export artifact ({art_resp.status_code})."
                                    )
                                with art_tmp.open("wb") as art_fh:
                                    async for chunk in art_resp.aiter_bytes():
                                        art_fh.write(chunk)
                            extracted_count = await asyncio.to_thread(
                                safe_extract_static_bundle,
                                art_tmp,
                                static_dest_dir,
                            )
                            if extracted_count == 0:
                                raise BuildError("Static export produced no output files.")
                        finally:
                            art_tmp.unlink(missing_ok=True)
    finally:
        tmp_tar.unlink(missing_ok=True)


async def _build_with_buildx(
    *,
    clone_dir: Path,
    dockerfile_path: Path,
    image_name: str,
    docker_buildkit: bool,
    log_cb: Callable[[str], Awaitable[None]],
    timeout_seconds: int,
    step_label: str,
    build_args: dict[str, str] | None = None,
    build_secrets: dict[str, str] | None = None,
    exclude_vcs_context: bool = True,
    build_worker_url: str = "",
    build_worker_token: str = "",
    require_build_worker: bool = False,
    cache_registry: str = "",
    cache_key: str = "",
    prewarmed_tag: str = "",
    telemetry_out: dict[str, Any] | None = None,
    deps_tag: str = "",
    deps_dockerfile_rel: str = "",
    app_dockerfile_rel: str = "",
    export_cache: bool = False,
    export_cache_mode: str = "",
    project_cache_id: str = "",
    export_static: bool = False,
    static_dest_dir: Path | None = None,
) -> None:
    if not exclude_vcs_context:
        await asyncio.to_thread(scrub_git_config_credentials, clone_dir)
    dockerignore_state = await asyncio.to_thread(_snapshot_dockerignore_state, clone_dir)
    await asyncio.to_thread(_ensure_fast_dockerignore, clone_dir, exclude_vcs=exclude_vcs_context)
    await asyncio.to_thread(_scrub_env_files, clone_dir)
    await asyncio.to_thread(_repair_contained_symlinks, clone_dir)

    try:
        if build_worker_url.strip():
            await _build_via_worker(
                clone_dir=clone_dir,
                dockerfile_path=dockerfile_path,
                image_name=image_name,
                mode="dockerfile",
                build_worker_url=build_worker_url,
                build_worker_token=build_worker_token,
                log_cb=log_cb,
                timeout_seconds=timeout_seconds,
                build_args=build_args,
                build_secrets=build_secrets,
                cache_registry=cache_registry,
                cache_key=cache_key,
                prewarmed_tag=prewarmed_tag,
                telemetry_out=telemetry_out,
                include_vcs=not exclude_vcs_context,
                deps_tag=deps_tag,
                deps_dockerfile_rel=deps_dockerfile_rel,
                app_dockerfile_rel=app_dockerfile_rel,
                export_cache=export_cache,
                export_cache_mode=export_cache_mode,
                project_cache_id=project_cache_id,
                export_static=export_static,
                static_dest_dir=static_dest_dir,
            )
            return

        if require_build_worker:
            raise BuildError(
                "Isolated build worker is required by security policy (REQUIRE_BUILD_WORKER=true) "
                "but BUILD_WORKER_URL is not configured."
            )

        env = os.environ.copy()
        env["DOCKER_BUILDKIT"] = "1" if docker_buildkit else "0"
        env["BUILDKIT_PROGRESS"] = "plain"

        if export_static and static_dest_dir is not None:
            static_dest_dir.mkdir(parents=True, exist_ok=True)
            cmd = [
                "docker",
                "buildx",
                "build",
                "--output",
                f"type=local,dest={static_dest_dir}",
                "--progress=plain",
                "-f",
                str(dockerfile_path),
            ]
        else:
            cmd = [
                "docker",
                "buildx",
                "build",
                "--load",
                "--provenance=false",
                "--progress=plain",
                "-f",
                str(dockerfile_path),
                "-t",
                image_name,
            ]
        if build_args:
            for k, v in sorted(build_args.items()):
                cmd.extend(["--build-arg", f"{k}={v}"])

        secret_files: list[Path] = []
        try:
            if build_secrets:
                for sec_id, sec_val in sorted(build_secrets.items()):
                    sec_path = Path(tempfile.mkstemp(prefix=f"bb-sec-{sec_id}-")[1])
                    sec_path.write_text(str(sec_val), encoding="utf-8")
                    os.chmod(sec_path, 0o600)
                    secret_files.append(sec_path)
                    cmd.extend(["--secret", f"id={sec_id},src={sec_path}"])
            cmd.append(str(clone_dir))

            captured_buildx_tail: list[str] = []

            async def _tracked_buildx_log(raw_line: str) -> None:
                if raw_line.strip():
                    captured_buildx_tail.append(raw_line.strip())
                    if len(captured_buildx_tail) > 40:
                        del captured_buildx_tail[: len(captured_buildx_tail) - 40]
                await log_cb(raw_line)

            rc = await _run_streaming_command(
                cmd,
                env=env,
                log_cb=_tracked_buildx_log,
                timeout_seconds=timeout_seconds,
                step_label=step_label,
            )
            if rc != 0:
                detail = captured_buildx_tail[-1][:240] if captured_buildx_tail else ""
                msg = (
                    f"{step_label} failed with exit code {rc}: {detail}"
                    if detail
                    else f"{step_label} failed with exit code {rc}."
                )
                raise BuildError(msg, error_tail=captured_buildx_tail)
        finally:
            for sf in secret_files:
                sf.unlink(missing_ok=True)
    finally:
        await asyncio.to_thread(_restore_dockerignore_state, clone_dir, dockerignore_state)


def prepare_fast_standard_artifacts(
    clone_dir: Path,
    stack: DetectedStack,
    start_cmd: str,
    prewarmed_base: str | None = None,
    *,
    relaxed_node_install: bool = False,
    node_max_old_space_mb: int | None = None,
    allow_next_ts_fallback: bool = False,
    render_mode: str = "full",
    deps_base_ref: str = "",
    project_cache_id: str = "",
    unify_workspace: bool = False,
    static_export_only: bool = False,
    out_filename: str = "Dockerfile.standard",
) -> Path:
    meta_dir = clone_dir / ".branchbox"
    meta_dir.mkdir(parents=True, exist_ok=True)
    _write_entrypoint_script(meta_dir)
    primary_svc = stack.services[0] if stack.services else None
    primary_port = stack.primary_web_port or (primary_svc.port if primary_svc else None) or 3000
    build_cmd = primary_svc.build_cmd if primary_svc else None
    py_ver = stack.python_version_hint or "3.12"
    relpaths = _walk_manifest_relpaths(clone_dir)
    node_manifest_copy_lines = _collect_node_manifest_copy_lines(relpaths, dest_root="/app") if stack.has_node else []
    py_manifest_copy_lines, pp_dirs = (
        _collect_python_manifests(relpaths, exclude_files=stack.python_requirements_files, dest_root="/app")
        if stack.has_python
        else ([], [])
    )
    template = _JINJA_ENV.get_template("Dockerfile.standard.j2")
    content = template.render(
        stack=stack,
        primary_port=primary_port,
        start_cmd_json=json.dumps(start_cmd),
        build_cmd=build_cmd,
        prewarmed_base=prewarmed_base,
        python_base_image=f"python:{py_ver}-slim",
        prewarmed_has_node=(prewarmed_base in (PREWARMED_BASE_NODE20, PREWARMED_BASE_POLYGLOT)),
        node_manifest_copy_lines=node_manifest_copy_lines,
        python_manifest_copy_lines=py_manifest_copy_lines,
        standard_pyproject_dirs=pp_dirs,
        relaxed_node_install=relaxed_node_install,
        node_max_old_space_mb=node_max_old_space_mb,
        allow_next_ts_fallback=allow_next_ts_fallback,
        render_mode=render_mode,
        deps_base_ref=deps_base_ref,
        project_cache_id=_sanitize_project_cache_id(project_cache_id),
        unify_workspace=unify_workspace,
        static_export_only=static_export_only,
    )
    df_path = meta_dir / out_filename
    df_path.write_text(content, encoding="utf-8")
    return df_path


async def build_fast_standard_image(
    clone_dir: Path,
    image_name: str,
    stack: DetectedStack,
    start_cmd: str,
    docker_buildkit: bool,
    log_cb: Callable[[str], Awaitable[None]],
    *,
    timeout_seconds: int = 300,
    docker_client: docker.DockerClient | None = None,
    force_cold: bool = False,
    build_worker_url: str = "",
    build_worker_token: str = "",
    require_build_worker: bool = False,
    cache_registry: str = "",
    cache_key: str = "",
    telemetry_out: dict[str, Any] | None = None,
    relaxed_node_install: bool = False,
    node_max_old_space_mb: int | None = None,
    allow_next_ts_fallback: bool = False,
    exclude_vcs_context: bool = True,
    project_cache_id: str = "",
    export_cache: bool = False,
    export_cache_mode: str = "",
    unify_workspace: bool = False,
    build_secrets: dict[str, str] | None = None,
    static_export_only: bool = False,
    static_dest_dir: Path | None = None,
) -> None:
    validate_polyglot_runnable_target(clone_dir, stack)
    clean_cache_id = _sanitize_project_cache_id(project_cache_id)
    prewarmed_base = await _resolve_worker_prewarmed_base(
        stack=stack,
        mode="fast_standard",
        build_worker_url=build_worker_url,
        cache_registry=cache_registry,
        force_cold=force_cold,
        docker_client=docker_client,
    )
    df_path = await asyncio.to_thread(
        prepare_fast_standard_artifacts,
        clone_dir,
        stack,
        start_cmd,
        prewarmed_base,
        relaxed_node_install=relaxed_node_install,
        node_max_old_space_mb=node_max_old_space_mb,
        allow_next_ts_fallback=allow_next_ts_fallback,
        project_cache_id=clean_cache_id,
        unify_workspace=unify_workspace,
        static_export_only=static_export_only,
    )
    if prewarmed_base and build_worker_url.strip():
        await asyncio.to_thread(_rewrite_dockerfile_worker_base, df_path, prewarmed_base, cache_registry)

    deps_tag = ""
    deps_dockerfile_rel = ""
    app_dockerfile_rel = ""
    if build_worker_url.strip() and cache_registry.strip() and not force_cold and not build_secrets and not stack.install_cmd and (stack.has_node or stack.has_python):
        deps_tag = await asyncio.to_thread(
            compute_deps_layer_hash,
            clone_dir,
            stack,
            mode="fast_standard",
            prewarmed_base=prewarmed_base,
            relaxed_node_install=relaxed_node_install,
        )
        deps_base_ref = _format_worker_registry_ref(cache_registry, "branchbox/deps", deps_tag)
        deps_df = await asyncio.to_thread(
            prepare_fast_standard_artifacts,
            clone_dir,
            stack,
            start_cmd,
            prewarmed_base,
            relaxed_node_install=relaxed_node_install,
            node_max_old_space_mb=node_max_old_space_mb,
            allow_next_ts_fallback=allow_next_ts_fallback,
            render_mode="deps_only",
            project_cache_id=clean_cache_id,
            unify_workspace=unify_workspace,
            out_filename="Dockerfile.standard.deps",
        )
        if prewarmed_base:
            await asyncio.to_thread(_rewrite_dockerfile_worker_base, deps_df, prewarmed_base, cache_registry)
        await asyncio.to_thread(
            prepare_fast_standard_artifacts,
            clone_dir,
            stack,
            start_cmd,
            prewarmed_base,
            relaxed_node_install=relaxed_node_install,
            node_max_old_space_mb=node_max_old_space_mb,
            allow_next_ts_fallback=allow_next_ts_fallback,
            render_mode="app_from_deps",
            deps_base_ref=deps_base_ref,
            project_cache_id=clean_cache_id,
            unify_workspace=unify_workspace,
            static_export_only=static_export_only,
            out_filename="Dockerfile.standard.app",
        )
        deps_dockerfile_rel = ".branchbox/Dockerfile.standard.deps"
        app_dockerfile_rel = ".branchbox/Dockerfile.standard.app"

    py_ver = stack.python_version_hint or "3.12"
    runtime_label = prewarmed_base or (f"python:{py_ver}-slim" if stack.has_python else "node:22-bookworm-slim")
    await log_cb(f"[fast-build] Building '{image_name}' from {runtime_label} (cmd: {start_cmd})")
    await _build_with_buildx(
        build_secrets=build_secrets,
        clone_dir=clone_dir,
        dockerfile_path=df_path,
        image_name=image_name,
        docker_buildkit=docker_buildkit,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"fast build ({image_name})",
        build_worker_url=build_worker_url,
        build_worker_token=build_worker_token,
        require_build_worker=require_build_worker,
        cache_registry=cache_registry,
        cache_key=cache_key,
        prewarmed_tag=prewarmed_base or "",
        telemetry_out=telemetry_out,
        exclude_vcs_context=exclude_vcs_context,
        deps_tag=deps_tag,
        deps_dockerfile_rel=deps_dockerfile_rel,
        app_dockerfile_rel=app_dockerfile_rel,
        export_cache=export_cache,
        export_cache_mode=export_cache_mode,
        project_cache_id=clean_cache_id,
        export_static=static_export_only,
        static_dest_dir=static_dest_dir,
    )
    await log_cb(f"[fast-build] Image '{image_name}' built successfully")


def _format_supervisor_env(env: dict[str, str]) -> str:
    if not env:
        return ""
    pairs = []
    for k, v in sorted(env.items()):
        safe_v = str(v).replace("%", "%%").replace('"', '\\"')
        pairs.append(f'{k}="{safe_v}"')
    return ",".join(pairs)


def _format_supervisor_cmd(raw_cmd: str) -> str:
    # Escape '%' for Python ConfigParser inside supervisord and wrap double quotes for bash -c
    if "\n" in raw_cmd or "\r" in raw_cmd:
        payload = base64.b64encode(raw_cmd.encode("utf-8")).decode("ascii")
        # Decode multiline scripts at runtime so supervisor INI never splits lines.
        return f'"eval \\"$(echo {payload} | base64 -d)\\""'
    safe = raw_cmd.replace("%", "%%").replace('"', '\\"')
    return f'"{safe}"'


def prepare_polyglot_artifacts(
    clone_dir: Path,
    stack: DetectedStack,
    prewarmed_base: str | None = None,
    *,
    relaxed_node_install: bool = False,
    node_max_old_space_mb: int | None = None,
    allow_next_ts_fallback: bool = False,
    render_mode: str = "full",
    deps_base_ref: str = "",
    project_cache_id: str = "",
    unify_workspace: bool = False,
    static_export_only: bool = False,
    out_filename: str = "Dockerfile",
) -> list[int]:
    meta_dir = clone_dir / ".branchbox"
    meta_dir.mkdir(parents=True, exist_ok=True)
    _write_entrypoint_script(meta_dir)

    if stack.has_mosquitto:
        mosquitto_conf = (
            "user root\n"
            "listener 1883 0.0.0.0\n"
            "protocol mqtt\n\n"
            "listener 9001 0.0.0.0\n"
            "protocol websockets\n\n"
            "allow_anonymous true\n"
        )
        (meta_dir / "mosquitto.conf").write_text(mosquitto_conf, encoding="utf-8")

    rendered_services = []
    exposed_ports: set[int] = set()

    for svc in stack.services:
        if svc.port:
            exposed_ports.add(svc.port)
        for p in svc.secondary_ports:
            exposed_ports.add(p)

        svc_cwd = svc.cwd
        if stack.use_workspace_copy and svc_cwd.startswith("/app"):
            svc_cwd = "/workspace" + svc_cwd[len("/app"):]

        rendered_services.append(
            {
                "name": svc.name,
                "escaped_cmd": _format_supervisor_cmd(svc.cmd),
                "cwd": svc_cwd,
                "priority": svc.priority,
                "env_line": _format_supervisor_env(svc.env),
            }
        )

    sup_template = _JINJA_ENV.get_template("supervisord.conf.j2")
    sup_conf = sup_template.render(services=rendered_services)
    (meta_dir / "branchbox.conf").write_text(sup_conf, encoding="utf-8")

    relpaths = _walk_manifest_relpaths(clone_dir)
    py_manifest_copy_lines, pp_dirs = _collect_python_manifests(
        relpaths,
        exclude_files=stack.python_requirements_files,
        dest_root="/app",
    )
    node_manifest_copy_lines = _collect_node_manifest_copy_lines(relpaths, dest_root="/app") if stack.has_node else []
    go_manifest_copy_lines, polyglot_go_dirs = _collect_go_manifests(relpaths, dest_root="/app")
    rust_manifest_copy_lines = _collect_rust_manifest_copy_lines(relpaths, dest_root="/app")

    df_template = _JINJA_ENV.get_template("Dockerfile.polyglot.j2")
    sorted_ports = sorted(exposed_ports)
    py_ver = stack.python_version_hint or "3.12"
    dockerfile_content = df_template.render(
        stack=stack,
        exposed_ports=sorted_ports,
        polyglot_pyproject_dirs=pp_dirs,
        noneditable_pyproject_dirs=_noneditable_pyproject_dirs(pp_dirs, stack),
        python_manifest_copy_lines=py_manifest_copy_lines,
        node_manifest_copy_lines=node_manifest_copy_lines,
        go_manifest_copy_lines=go_manifest_copy_lines,
        polyglot_go_dirs=polyglot_go_dirs,
        rust_manifest_copy_lines=rust_manifest_copy_lines,
        prewarmed_base=prewarmed_base,
        python_base_image=f"python:{py_ver}-slim",
        prewarmed_has_supervisor=(prewarmed_base is not None),
        prewarmed_has_c_mosquitto=(
            prewarmed_base in (PREWARMED_BASE_POLYGLOT, PREWARMED_BASE_PYTHON_ML)
        ),
        prewarmed_has_node=(
            prewarmed_base in (PREWARMED_BASE_POLYGLOT, PREWARMED_BASE_NODE20)
        ),
        relaxed_node_install=relaxed_node_install,
        node_max_old_space_mb=node_max_old_space_mb,
        allow_next_ts_fallback=allow_next_ts_fallback,
        render_mode=render_mode,
        deps_base_ref=deps_base_ref,
        project_cache_id=_sanitize_project_cache_id(project_cache_id),
        unify_workspace=unify_workspace,
        static_export_only=static_export_only,
    )
    (meta_dir / out_filename).write_text(dockerfile_content, encoding="utf-8")

    return sorted_ports


async def build_polyglot_image(
    clone_dir: Path,
    image_name: str,
    stack: DetectedStack,
    build_args: dict[str, str],
    docker_buildkit: bool,
    log_cb: Callable[[str], Awaitable[None]],
    *,
    timeout_seconds: int = 300,
    docker_client: docker.DockerClient | None = None,
    force_cold: bool = False,
    build_worker_url: str = "",
    build_worker_token: str = "",
    require_build_worker: bool = False,
    cache_registry: str = "",
    cache_key: str = "",
    telemetry_out: dict[str, Any] | None = None,
    relaxed_node_install: bool = False,
    node_max_old_space_mb: int | None = None,
    allow_next_ts_fallback: bool = False,
    exclude_vcs_context: bool = True,
    project_cache_id: str = "",
    export_cache: bool = False,
    export_cache_mode: str = "",
    unify_workspace: bool = False,
    build_secrets: dict[str, str] | None = None,
    static_export_only: bool = False,
    static_dest_dir: Path | None = None,
) -> None:
    validate_polyglot_runnable_target(clone_dir, stack)
    clean_cache_id = _sanitize_project_cache_id(project_cache_id)
    prewarmed_base = await _resolve_worker_prewarmed_base(
        stack=stack,
        mode="polyglot",
        build_worker_url=build_worker_url,
        cache_registry=cache_registry,
        force_cold=force_cold,
        docker_client=docker_client,
    )
    await asyncio.to_thread(
        prepare_polyglot_artifacts,
        clone_dir,
        stack,
        prewarmed_base,
        relaxed_node_install=relaxed_node_install,
        node_max_old_space_mb=node_max_old_space_mb,
        allow_next_ts_fallback=allow_next_ts_fallback,
        project_cache_id=clean_cache_id,
        unify_workspace=unify_workspace,
        static_export_only=static_export_only,
    )
    if prewarmed_base and build_worker_url.strip():
        await asyncio.to_thread(
            _rewrite_dockerfile_worker_base,
            clone_dir / ".branchbox" / "Dockerfile",
            prewarmed_base,
            cache_registry,
        )

    deps_tag = ""
    deps_dockerfile_rel = ""
    app_dockerfile_rel = ""
    if build_worker_url.strip() and cache_registry.strip() and not force_cold and not build_secrets and not stack.install_cmd:
        deps_tag = await asyncio.to_thread(
            compute_deps_layer_hash,
            clone_dir,
            stack,
            mode="polyglot",
            prewarmed_base=prewarmed_base,
            relaxed_node_install=relaxed_node_install,
        )
        deps_base_ref = _format_worker_registry_ref(cache_registry, "branchbox/deps", deps_tag)
        await asyncio.to_thread(
            prepare_polyglot_artifacts,
            clone_dir,
            stack,
            prewarmed_base,
            relaxed_node_install=relaxed_node_install,
            node_max_old_space_mb=node_max_old_space_mb,
            allow_next_ts_fallback=allow_next_ts_fallback,
            render_mode="deps_only",
            project_cache_id=clean_cache_id,
            unify_workspace=unify_workspace,
            out_filename="Dockerfile.deps",
        )
        if prewarmed_base:
            await asyncio.to_thread(
                _rewrite_dockerfile_worker_base,
                clone_dir / ".branchbox" / "Dockerfile.deps",
                prewarmed_base,
                cache_registry,
            )
        await asyncio.to_thread(
            prepare_polyglot_artifacts,
            clone_dir,
            stack,
            prewarmed_base,
            relaxed_node_install=relaxed_node_install,
            node_max_old_space_mb=node_max_old_space_mb,
            allow_next_ts_fallback=allow_next_ts_fallback,
            render_mode="app_from_deps",
            deps_base_ref=deps_base_ref,
            project_cache_id=clean_cache_id,
            unify_workspace=unify_workspace,
            static_export_only=static_export_only,
            out_filename="Dockerfile.app",
        )
        deps_dockerfile_rel = ".branchbox/Dockerfile.deps"
        app_dockerfile_rel = ".branchbox/Dockerfile.app"

    py_ver = stack.python_version_hint or "3.12"
    base_info = f"base={prewarmed_base}" if prewarmed_base else f"base=python:{py_ver}-slim (cold)"
    await log_cb(
        f"[polyglot] Building supervisor image '{image_name}' "
        f"({base_info}, profile={stack.resource_profile}, services={len(stack.services)})"
    )
    await _build_with_buildx(
        build_secrets=build_secrets,
        clone_dir=clone_dir,
        dockerfile_path=clone_dir / ".branchbox" / "Dockerfile",
        image_name=image_name,
        docker_buildkit=docker_buildkit,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"polyglot build ({image_name})",
        build_args=build_args,
        build_worker_url=build_worker_url,
        build_worker_token=build_worker_token,
        require_build_worker=require_build_worker,
        cache_registry=cache_registry,
        cache_key=cache_key,
        prewarmed_tag=prewarmed_base or "",
        telemetry_out=telemetry_out,
        exclude_vcs_context=exclude_vcs_context,
        deps_tag=deps_tag,
        deps_dockerfile_rel=deps_dockerfile_rel,
        app_dockerfile_rel=app_dockerfile_rel,
        export_cache=export_cache,
        export_cache_mode=export_cache_mode,
        project_cache_id=clean_cache_id,
        export_static=static_export_only,
        static_dest_dir=static_dest_dir,
    )
    await log_cb(f"[polyglot] Image '{image_name}' built successfully")


async def build_static_html_image(
    clone_dir: Path,
    image_name: str,
    stack: DetectedStack,
    docker_buildkit: bool,
    log_cb: Callable[[str], Awaitable[None]],
    *,
    timeout_seconds: int = 120,
    build_worker_url: str = "",
    build_worker_token: str = "",
    require_build_worker: bool = False,
    cache_registry: str = "",
    cache_key: str = "",
    telemetry_out: dict[str, Any] | None = None,
    exclude_vcs_context: bool = True,
) -> None:
    def _prep() -> Path:
        meta_dir = clone_dir / ".branchbox"
        meta_dir.mkdir(parents=True, exist_ok=True)
        static_root = stack.static_root.strip("/")
        copy_src = "." if not static_root or static_root == "." else f"{static_root}/"
        tmpl = _JINJA_ENV.get_template("Dockerfile.static.j2")
        df_path = meta_dir / "Dockerfile.static"
        df_path.write_text(tmpl.render(static_copy_src=copy_src), encoding="utf-8")
        return df_path

    df_path = await asyncio.to_thread(_prep)
    await log_cb(
        f"[static-html] Building nginx:alpine image '{image_name}' (root={stack.static_root})"
    )
    await _build_with_buildx(
        clone_dir=clone_dir,
        dockerfile_path=df_path,
        image_name=image_name,
        docker_buildkit=docker_buildkit,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"static html build ({image_name})",
        exclude_vcs_context=exclude_vcs_context,
        build_worker_url=build_worker_url,
        build_worker_token=build_worker_token,
        require_build_worker=require_build_worker,
        cache_registry=cache_registry,
        cache_key=cache_key,
        telemetry_out=telemetry_out,
    )
    await log_cb(f"[static-html] Image '{image_name}' built successfully")


async def build_native_dockerfile_image(
    clone_dir: Path,
    image_name: str,
    stack: DetectedStack,
    build_args: dict[str, str],
    docker_buildkit: bool,
    log_cb: Callable[[str], Awaitable[None]],
    *,
    timeout_seconds: int = 300,
    build_worker_url: str = "",
    build_worker_token: str = "",
    require_build_worker: bool = False,
    build_secrets: dict[str, str] | None = None,
    cache_registry: str = "",
    cache_key: str = "",
    telemetry_out: dict[str, Any] | None = None,
    exclude_vcs_context: bool = True,
    export_cache: bool = False,
    export_cache_mode: str = "",
) -> None:
    df_name = stack.dockerfile_path or "Dockerfile"
    df_path = clone_dir / df_name
    if not df_path.is_file():
        raise BuildError(f"Expected root {df_name} was not found.")

    if stack.strip_amd64_platform:
        try:
            raw_df = df_path.read_text(encoding="utf-8", errors="replace")
            stripped_df, stripped_any = strip_dockerfile_amd64_platform(raw_df)
            if stripped_any:
                meta_dir = clone_dir / ".branchbox"
                meta_dir.mkdir(parents=True, exist_ok=True)
                patched_df = meta_dir / "Dockerfile.native"
                patched_df.write_text(stripped_df, encoding="utf-8")
                df_path = patched_df
                await log_cb(
                    f"[dockerfile] Stripped --platform=linux/amd64 from {df_name} for native multi-arch build"
                )
        except OSError:
            pass

    expose_hint = (
        ",".join(str(p) for p in stack.dockerfile_exposed_ports)
        if stack.dockerfile_exposed_ports
        else "auto"
    )
    await log_cb(
        f"[dockerfile] Building native {df_name} -> '{image_name}' (EXPOSE hint={expose_hint})"
    )
    await _build_with_buildx(
        clone_dir=clone_dir / stack.root_subdir,
        dockerfile_path=df_path,
        image_name=image_name,
        docker_buildkit=docker_buildkit,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"dockerfile build ({image_name})",
        build_args={"PORT": str(stack.primary_web_port or 3000), **build_args},
        build_secrets=build_secrets,
        exclude_vcs_context=exclude_vcs_context,
        export_cache=export_cache,
        export_cache_mode=export_cache_mode,
        build_worker_url=build_worker_url,
        build_worker_token=build_worker_token,
        require_build_worker=require_build_worker,
        cache_registry=cache_registry,
        cache_key=cache_key,
        telemetry_out=telemetry_out,
    )
    await log_cb(f"[dockerfile] Native image '{image_name}' built successfully")


async def build_recipe_image(
    clone_dir: Path,
    image_name: str,
    stack: DetectedStack,
    docker_buildkit: bool,
    log_cb: Callable[[str], Awaitable[None]],
    *,
    timeout_seconds: int = 300,
    docker_client: docker.DockerClient | None = None,
    force_cold: bool = False,
    build_worker_url: str = "",
    build_worker_token: str = "",
    require_build_worker: bool = False,
    cache_registry: str = "",
    cache_key: str = "",
    telemetry_out: dict[str, Any] | None = None,
    exclude_vcs_context: bool = True,
    project_cache_id: str = "",
    export_cache: bool = False,
    export_cache_mode: str = "",
    unify_workspace: bool = False,
    build_secrets: dict[str, str] | None = None,
    static_export_only: bool = False,
    static_dest_dir: Path | None = None,
) -> None:
    validate_polyglot_runnable_target(clone_dir, stack)
    clean_cache_id = _sanitize_project_cache_id(project_cache_id)
    is_python_recipe = stack.has_python and not stack.has_go and not stack.has_rust and "Dart" not in stack.languages
    prewarmed_base: str | None = None
    if stack.has_python and not stack.has_go and not stack.has_rust:
        prewarmed_base = await _resolve_worker_prewarmed_base(
            stack=stack,
            mode="recipe",
            build_worker_url=build_worker_url,
            cache_registry=cache_registry,
            force_cold=force_cold,
            docker_client=docker_client,
        )

    def _prep(
        render_mode: str = "full",
        deps_base_ref: str = "",
        out_filename: str = "Dockerfile.recipe",
    ) -> tuple[Path, str, str]:
        meta_dir = clone_dir / ".branchbox"
        meta_dir.mkdir(parents=True, exist_ok=True)
        _write_entrypoint_script(meta_dir)

        primary_svc = stack.services[0] if stack.services else None
        primary_port = stack.primary_web_port or (primary_svc.port if primary_svc and primary_svc.port else 3000)
        start_cmd = primary_svc.cmd if primary_svc else "python3 -m http.server 3000"
        go_build_cmd = (
            primary_svc.build_cmd if (primary_svc and primary_svc.build_cmd) else "go build -o /usr/local/bin/bb-go-app ."
        )
        svc_subdir = ""
        if primary_svc and primary_svc.cwd.startswith("/app/"):
            svc_subdir = primary_svc.cwd[len("/app/"):].strip("/")

        relpaths = _walk_manifest_relpaths(clone_dir)
        py_manifest_copy_lines, pp_dirs = _collect_python_manifests(
            relpaths,
            exclude_files=stack.python_requirements_files,
            dest_root="/app",
        )
        rust_manifest_copy_lines = _collect_rust_manifest_copy_lines(relpaths, dest_root=".") if stack.has_rust else []
        go_manifest_copy_lines, go_mod_dirs = _collect_go_manifests(relpaths, dest_root=".") if stack.has_go else ([], [])

        py_ver = stack.python_version_hint or "3.12"
        tmpl = _JINJA_ENV.get_template("Dockerfile.recipe.j2")
        content = tmpl.render(
            stack=stack,
            primary_port=primary_port,
            start_cmd_json=json.dumps(start_cmd),
            go_build_cmd=go_build_cmd,
            has_go_sum=(clone_dir / "go.sum").is_file(),
            go_manifest_copy_lines=go_manifest_copy_lines,
            go_mod_dirs=go_mod_dirs,
            rust_bin_name=(stack.services[0].name if stack.has_rust and stack.services else ""),
            rust_manifest_copy_lines=rust_manifest_copy_lines,
            has_pyproject=bool(pp_dirs),
            pyproject_dirs=pp_dirs or ["/app"],
            noneditable_pyproject_dirs=_noneditable_pyproject_dirs(pp_dirs, stack),
            python_manifest_copy_lines=py_manifest_copy_lines,
            svc_subdir=svc_subdir,
            prewarmed_base=prewarmed_base,
            python_base_image=f"python:{py_ver}-slim",
            render_mode=render_mode,
            deps_base_ref=deps_base_ref,
            project_cache_id=clean_cache_id,
            unify_workspace=unify_workspace,
        )
        df_path = meta_dir / out_filename
        df_path.write_text(content, encoding="utf-8")
        return df_path, start_cmd, str(primary_port)

    df_path, start_cmd, port_hint = await asyncio.to_thread(_prep)
    if prewarmed_base and build_worker_url.strip():
        await asyncio.to_thread(_rewrite_dockerfile_worker_base, df_path, prewarmed_base, cache_registry)

    deps_tag = ""
    deps_dockerfile_rel = ""
    app_dockerfile_rel = ""
    if build_worker_url.strip() and cache_registry.strip() and not force_cold and not build_secrets and not stack.install_cmd and is_python_recipe:
        deps_tag = await asyncio.to_thread(
            compute_deps_layer_hash,
            clone_dir,
            stack,
            mode="recipe",
            prewarmed_base=prewarmed_base,
        )
        deps_base_ref = _format_worker_registry_ref(cache_registry, "branchbox/deps", deps_tag)
        deps_df, _, _ = await asyncio.to_thread(_prep, "deps_only", "", "Dockerfile.recipe.deps")
        if prewarmed_base:
            await asyncio.to_thread(_rewrite_dockerfile_worker_base, deps_df, prewarmed_base, cache_registry)
        await asyncio.to_thread(_prep, "app_from_deps", deps_base_ref, "Dockerfile.recipe.app")
        deps_dockerfile_rel = ".branchbox/Dockerfile.recipe.deps"
        app_dockerfile_rel = ".branchbox/Dockerfile.recipe.app"

    lang_label = (
        "Go"
        if stack.has_go
        else ("Rust" if stack.has_rust else ("Dart" if "Dart" in stack.languages else f"Python/{stack.python_tool}"))
    )
    await log_cb(
        f"[recipe] Building {lang_label} image '{image_name}' (port hint={port_hint}, cmd={start_cmd})"
    )
    await _build_with_buildx(
        build_secrets=build_secrets,
        clone_dir=clone_dir,
        dockerfile_path=df_path,
        image_name=image_name,
        docker_buildkit=docker_buildkit,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"recipe build ({image_name})",
        build_worker_url=build_worker_url,
        build_worker_token=build_worker_token,
        require_build_worker=require_build_worker,
        cache_registry=cache_registry,
        cache_key=cache_key,
        prewarmed_tag=prewarmed_base or "",
        telemetry_out=telemetry_out,
        exclude_vcs_context=exclude_vcs_context,
        deps_tag=deps_tag,
        deps_dockerfile_rel=deps_dockerfile_rel,
        app_dockerfile_rel=app_dockerfile_rel,
        export_cache=export_cache,
        export_cache_mode=export_cache_mode,
        project_cache_id=clean_cache_id,
        export_static=static_export_only,
        static_dest_dir=static_dest_dir,
    )
    await log_cb(f"[recipe] Image '{image_name}' built successfully")
