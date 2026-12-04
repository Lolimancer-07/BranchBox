import asyncio
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import docker
import httpx
from docker.errors import DockerException, ImageNotFound
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.schemas import DetectedStack
from app.services.git_provider import git_auth_header_args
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
logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_JINJA_ENV = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(enabled_extensions=()),
    trim_blocks=True,
    lstrip_blocks=True,
)


class BuildError(RuntimeError):
    """Raised when git clone, Nixpacks, or polyglot Docker build fails."""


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
    """Return parsed JSON output of `nixpacks plan <clone_dir>`, or {} on failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "nixpacks",
            "plan",
            str(clone_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        if proc.returncode != 0:
            return {}
        parsed = json.loads(stdout_bytes.decode("utf-8", errors="replace") or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


async def build_with_nixpacks(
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
) -> None:
    await asyncio.to_thread(_ensure_fast_dockerignore, clone_dir, exclude_vcs=True)
    await asyncio.to_thread(_scrub_env_files, clone_dir)

    if build_worker_url.strip():
        await log_cb(f"[nixpacks] Delegating isolated build '{image_name}' to build-worker")
        await _build_via_worker(
            clone_dir=clone_dir,
            dockerfile_path=clone_dir / "Dockerfile",
            image_name=image_name,
            mode="nixpacks",
            build_worker_url=build_worker_url,
            build_worker_token=build_worker_token,
            log_cb=log_cb,
            timeout_seconds=timeout_seconds,
            nix_start_cmd=start_cmd,
            nix_build_cmd=build_cmd,
            nix_pkgs=pkgs,
            build_secrets=build_secrets,
            cache_registry=cache_registry,
            cache_key=cache_key,
            telemetry_out=telemetry_out,
        )
        await log_cb(f"[nixpacks] Image '{image_name}' built successfully")
        return

    if require_build_worker:
        raise BuildError(
            "Isolated build worker is required by security policy (REQUIRE_BUILD_WORKER=true) "
            "but BUILD_WORKER_URL is not configured."
        )

    env = os.environ.copy()
    env["DOCKER_BUILDKIT"] = "1" if docker_buildkit else "0"
    env["BUILDKIT_PROGRESS"] = "plain"

    cmd = [
        "nixpacks",
        "build",
        str(clone_dir),
        "--name",
        image_name,
        "--env",
        "PORT=3000",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
    ]
    if pkgs:
        for pkg in pkgs:
            cmd.extend(["--pkgs", pkg])
    if build_cmd:
        cmd.extend(["--build-cmd", build_cmd])
    if start_cmd:
        cmd.extend(["--start-cmd", start_cmd])

    await log_cb(f"[nixpacks] Building image '{image_name}' with DOCKER_BUILDKIT={env['DOCKER_BUILDKIT']}")
    rc = await _run_streaming_command(
        cmd,
        env=env,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"nixpacks build ({image_name})",
    )
    if rc != 0:
        raise BuildError(f"nixpacks build failed with exit code {rc}.")

    await log_cb(f"[nixpacks] Image '{image_name}' built successfully")


def can_use_fast_standard(clone_dir: Path, stack: DetectedStack) -> bool:
    """Return True when a single-service Python or Node app can build via cached slim base images."""
    if stack.mode != "nixpacks":
        return False
    if stack.has_go or (clone_dir / "go.mod").is_file():
        return False
    if (stack.has_python and stack.has_node) or (not stack.has_python and not stack.has_node):
        return False
    if not stack.services or stack.services[0].build_cmd:
        return False
    for cfg in ("Dockerfile", "dockerfile", "nixpacks.toml", "nixpacks.json", "railway.toml", "railway.json"):
        if (clone_dir / cfg).is_file():
            return False
    if stack.has_python and not stack.python_requirements_files:
        for alt in ("pyproject.toml", "Pipfile", "poetry.lock", "setup.py"):
            if (clone_dir / alt).is_file():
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


def _ensure_fast_dockerignore(clone_dir: Path, *, exclude_vcs: bool = True) -> None:
    """Exclude .env secrets (always) and .git/transient caches from Docker build contexts while preserving .branchbox."""
    dockerignore_path = clone_dir / ".dockerignore"
    required_unignore = ["!.branchbox", "!.branchbox/**"]
    default_ignores = [
        *((".git", ".git/**") if exclude_vcs else ()),
        "**/__pycache__",
        "**/*.pyc",
        ".pytest_cache",
        "node_modules",
        ".venv",
        "venv",
        *SECRET_IGNORE_RULES,
    ]
    if not dockerignore_path.is_file():
        lines = [*default_ignores, *required_unignore]
        dockerignore_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return

    existing_lines = dockerignore_path.read_text(encoding="utf-8", errors="replace").splitlines()
    stripped = {ln.strip() for ln in existing_lines}
    additions: list[str] = []
    if exclude_vcs and ".git" not in stripped and ".git/" not in stripped and "**/.git" not in stripped:
        additions.extend([".git", ".git/**"])
    for sec_rule in SECRET_IGNORE_RULES:
        if sec_rule not in stripped:
            additions.append(sec_rule)
    for entry in required_unignore:
        if entry not in stripped:
            additions.append(entry)
    if additions:
        body = "\n".join(existing_lines).rstrip("\n")
        dockerignore_path.write_text(
            (body + "\n" if body else "") + "\n".join(additions) + "\n",
            encoding="utf-8",
        )


def _create_sanitized_context_tar(clone_dir: Path, tar_path: Path) -> None:
    root = clone_dir.resolve()
    with tarfile.open(tar_path, "w:gz") as tf:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in {".git", "node_modules", ".venv", "venv", "__pycache__"})
            rel_dir = Path(dirpath).relative_to(root)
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
    telemetry_out: dict[str, Any] | None = None,
) -> None:
    tmp_tar = Path(tempfile.mkstemp(prefix="bb-ctx-", suffix=".tar.gz")[1])
    try:
        await asyncio.to_thread(_create_sanitized_context_tar, clone_dir, tmp_tar)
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
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            await log_cb(line)
                            continue
                        if ev.get("type") == "log" and ev.get("line"):
                            await log_cb(str(ev["line"]))
                        elif ev.get("type") == "done":
                            done_ok = bool(ev.get("ok"))
                            done_err = str(ev.get("error") or "")
                            if telemetry_out is not None:
                                for tk in ("image_load_ms", "image_bytes", "registry_cache_used", "registry_fail_open"):
                                    if tk in ev:
                                        telemetry_out[tk] = ev[tk]
                    if not done_ok:
                        raise BuildError(done_err or f"Isolated build failed for '{image_name}'.")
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
    telemetry_out: dict[str, Any] | None = None,
) -> None:
    await asyncio.to_thread(_ensure_fast_dockerignore, clone_dir, exclude_vcs=exclude_vcs_context)
    await asyncio.to_thread(_scrub_env_files, clone_dir)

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
            telemetry_out=telemetry_out,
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

        rc = await _run_streaming_command(
            cmd,
            env=env,
            log_cb=log_cb,
            timeout_seconds=timeout_seconds,
            step_label=step_label,
        )
        if rc != 0:
            raise BuildError(f"{step_label} failed with exit code {rc}.")
    finally:
        for sf in secret_files:
            sf.unlink(missing_ok=True)


def prepare_fast_standard_artifacts(
    clone_dir: Path,
    stack: DetectedStack,
    start_cmd: str,
    prewarmed_base: str | None = None,
) -> Path:
    meta_dir = clone_dir / ".branchbox"
    meta_dir.mkdir(parents=True, exist_ok=True)
    _write_entrypoint_script(meta_dir)
    primary_port = stack.primary_web_port or stack.services[0].port or 3000
    py_ver = stack.python_version_hint or "3.12"
    template = _JINJA_ENV.get_template("Dockerfile.standard.j2")
    content = template.render(
        stack=stack,
        primary_port=primary_port,
        start_cmd_json=json.dumps(start_cmd),
        prewarmed_base=prewarmed_base,
        python_base_image=f"python:{py_ver}-slim",
        prewarmed_has_node=(prewarmed_base in (PREWARMED_BASE_NODE20, PREWARMED_BASE_POLYGLOT)),
    )
    df_path = meta_dir / "Dockerfile.standard"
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
) -> None:
    use_cold = force_cold or bool(build_worker_url.strip())
    prewarmed_base = await asyncio.to_thread(
        select_prewarmed_base_image, stack, docker_client, force_cold=use_cold
    )
    df_path = await asyncio.to_thread(
        prepare_fast_standard_artifacts, clone_dir, stack, start_cmd, prewarmed_base
    )

    py_ver = stack.python_version_hint or "3.12"
    runtime_label = prewarmed_base or (f"python:{py_ver}-slim" if stack.has_python else "node:22-bookworm-slim")
    await log_cb(f"[fast-build] Building '{image_name}' from {runtime_label} (cmd: {start_cmd})")
    await _build_with_buildx(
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
        telemetry_out=telemetry_out,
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
    safe = raw_cmd.replace("%", "%%").replace('"', '\\"')
    return f'"{safe}"'


def prepare_polyglot_artifacts(
    clone_dir: Path,
    stack: DetectedStack,
    prewarmed_base: str | None = None,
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

    pp_dirs: list[str] = []
    for pp in sorted(clone_dir.rglob("pyproject.toml")):
        rel = pp.relative_to(clone_dir)
        if any(part in {".git", "node_modules", ".venv", "venv", ".branchbox"} for part in rel.parts):
            continue
        if len(rel.parts) > 3:
            continue
        pp_dir = "/app" if rel.parent == Path(".") else f"/app/{rel.parent.as_posix()}"
        if pp_dir not in pp_dirs:
            pp_dirs.append(pp_dir)

    df_template = _JINJA_ENV.get_template("Dockerfile.polyglot.j2")
    sorted_ports = sorted(exposed_ports)
    py_ver = stack.python_version_hint or "3.12"
    dockerfile_content = df_template.render(
        stack=stack,
        exposed_ports=sorted_ports,
        polyglot_pyproject_dirs=pp_dirs,
        prewarmed_base=prewarmed_base,
        python_base_image=f"python:{py_ver}-slim",
        prewarmed_has_supervisor=(prewarmed_base is not None),
        prewarmed_has_c_mosquitto=(
            prewarmed_base in (PREWARMED_BASE_POLYGLOT, PREWARMED_BASE_PYTHON_ML)
        ),
        prewarmed_has_node=(
            prewarmed_base in (PREWARMED_BASE_POLYGLOT, PREWARMED_BASE_NODE20)
        ),
    )
    (meta_dir / "Dockerfile").write_text(dockerfile_content, encoding="utf-8")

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
) -> None:
    use_cold = force_cold or bool(build_worker_url.strip())
    prewarmed_base = await asyncio.to_thread(
        select_prewarmed_base_image, stack, docker_client, force_cold=use_cold
    )
    await asyncio.to_thread(prepare_polyglot_artifacts, clone_dir, stack, prewarmed_base)

    py_ver = stack.python_version_hint or "3.12"
    base_info = f"base={prewarmed_base}" if prewarmed_base else f"base=python:{py_ver}-slim (cold)"
    await log_cb(
        f"[polyglot] Building supervisor image '{image_name}' "
        f"({base_info}, profile={stack.resource_profile}, services={len(stack.services)})"
    )
    await _build_with_buildx(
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
        telemetry_out=telemetry_out,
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
) -> None:
    df_name = stack.dockerfile_path or "Dockerfile"
    df_path = clone_dir / df_name
    if not df_path.is_file():
        raise BuildError(f"Expected root {df_name} was not found.")

    expose_hint = (
        ",".join(str(p) for p in stack.dockerfile_exposed_ports)
        if stack.dockerfile_exposed_ports
        else "auto"
    )
    await log_cb(
        f"[dockerfile] Building native {df_name} -> '{image_name}' (EXPOSE hint={expose_hint})"
    )
    await _build_with_buildx(
        clone_dir=clone_dir,
        dockerfile_path=df_path,
        image_name=image_name,
        docker_buildkit=docker_buildkit,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"dockerfile build ({image_name})",
        build_args=build_args,
        build_secrets=build_secrets,
        exclude_vcs_context=False,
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
) -> None:
    use_cold = force_cold or bool(build_worker_url.strip())
    prewarmed_base: str | None = None
    if stack.has_python and not stack.has_go and not stack.has_rust:
        prewarmed_base = await asyncio.to_thread(
            select_prewarmed_base_image, stack, docker_client, force_cold=use_cold
        )

    def _prep() -> tuple[Path, str, str]:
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

        pp_dirs: list[str] = []
        for pp in sorted(clone_dir.rglob("pyproject.toml")):
            rel = pp.relative_to(clone_dir)
            if any(part in {".git", "node_modules", ".venv", "venv", ".branchbox"} for part in rel.parts):
                continue
            if len(rel.parts) > 3:
                continue
            pp_dir = "/app" if rel.parent == Path(".") else f"/app/{rel.parent.as_posix()}"
            if pp_dir not in pp_dirs:
                pp_dirs.append(pp_dir)

        py_ver = stack.python_version_hint or "3.12"
        tmpl = _JINJA_ENV.get_template("Dockerfile.recipe.j2")
        content = tmpl.render(
            stack=stack,
            primary_port=primary_port,
            start_cmd_json=json.dumps(start_cmd),
            go_build_cmd=go_build_cmd,
            has_go_sum=(clone_dir / "go.sum").is_file(),
            rust_bin_name=(stack.services[0].name if stack.has_rust and stack.services else ""),
            has_pyproject=bool(pp_dirs),
            pyproject_dirs=pp_dirs or ["/app"],
            svc_subdir=svc_subdir,
            prewarmed_base=prewarmed_base,
            python_base_image=f"python:{py_ver}-slim",
        )
        df_path = meta_dir / "Dockerfile.recipe"
        df_path.write_text(content, encoding="utf-8")
        return df_path, start_cmd, str(primary_port)

    df_path, start_cmd, port_hint = await asyncio.to_thread(_prep)
    lang_label = (
        "Go"
        if stack.has_go
        else ("Rust" if stack.has_rust else ("Dart" if "Dart" in stack.languages else f"Python/{stack.python_tool}"))
    )
    await log_cb(
        f"[recipe] Building {lang_label} image '{image_name}' (port hint={port_hint}, cmd={start_cmd})"
    )
    await _build_with_buildx(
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
        telemetry_out=telemetry_out,
    )
    await log_cb(f"[recipe] Image '{image_name}' built successfully")
