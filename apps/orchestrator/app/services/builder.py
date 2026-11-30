import asyncio
from collections.abc import Awaitable, Callable
import json
import os
from pathlib import Path
import re
import shutil

import docker
from docker.errors import DockerException, ImageNotFound
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.schemas import DetectedStack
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
) -> str:
    if dest_dir.exists():
        await asyncio.to_thread(shutil.rmtree, dest_dir, True)
    await asyncio.to_thread(dest_dir.parent.mkdir, parents=True, exist_ok=True)

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"

    await log_cb(f"[git] Cloning {clone_url} (branch: {branch}) into {dest_dir}")
    rc = await _run_streaming_command(
        [
            "git",
            "clone",
            "--progress",
            "--depth",
            "1",
            "--single-branch",
            "--no-tags",
            "--branch",
            branch,
            "--",
            clone_url,
            str(dest_dir),
        ],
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
) -> None:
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


def select_prewarmed_base_image(
    stack: DetectedStack,
    docker_client: docker.DockerClient | None = None,
) -> str | None:
    """Choose the best locally cached pre-warmed base image for the detected stack."""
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

    try:
        for candidate in candidates:
            try:
                client.images.get(candidate)
                return candidate
            except (ImageNotFound, DockerException):
                continue
    finally:
        if close_client and client is not None:
            client.close()
    return None


def prepare_fast_standard_artifacts(
    clone_dir: Path,
    stack: DetectedStack,
    start_cmd: str,
    prewarmed_base: str | None = None,
) -> Path:
    meta_dir = clone_dir / ".branchbox"
    meta_dir.mkdir(parents=True, exist_ok=True)
    primary_port = stack.primary_web_port or stack.services[0].port or 3000
    template = _JINJA_ENV.get_template("Dockerfile.standard.j2")
    content = template.render(
        stack=stack,
        primary_port=primary_port,
        start_cmd_json=json.dumps(start_cmd),
        prewarmed_base=prewarmed_base,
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
) -> None:
    prewarmed_base = await asyncio.to_thread(select_prewarmed_base_image, stack, docker_client)
    df_path = await asyncio.to_thread(
        prepare_fast_standard_artifacts, clone_dir, stack, start_cmd, prewarmed_base
    )

    env = os.environ.copy()
    env["DOCKER_BUILDKIT"] = "1" if docker_buildkit else "0"
    env["BUILDKIT_PROGRESS"] = "plain"

    runtime_label = prewarmed_base or ("python:3.12-slim" if stack.has_python else "node:22-bookworm-slim")
    await log_cb(f"[fast-build] Building '{image_name}' from {runtime_label} (cmd: {start_cmd})")

    cmd = [
        "docker",
        "buildx",
        "build",
        "--load",
        "--progress=plain",
        "-f",
        str(df_path),
        "-t",
        image_name,
        str(clone_dir),
    ]
    rc = await _run_streaming_command(
        cmd,
        env=env,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"fast build ({image_name})",
    )
    if rc != 0:
        raise BuildError(f"Fast Docker build failed with exit code {rc}.")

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

        rendered_services.append(
            {
                "name": svc.name,
                "escaped_cmd": _format_supervisor_cmd(svc.cmd),
                "cwd": svc.cwd,
                "priority": svc.priority,
                "env_line": _format_supervisor_env(svc.env),
            }
        )

    sup_template = _JINJA_ENV.get_template("supervisord.conf.j2")
    sup_conf = sup_template.render(services=rendered_services)
    (meta_dir / "branchbox.conf").write_text(sup_conf, encoding="utf-8")

    df_template = _JINJA_ENV.get_template("Dockerfile.polyglot.j2")
    sorted_ports = sorted(exposed_ports)
    dockerfile_content = df_template.render(
        stack=stack,
        exposed_ports=sorted_ports,
        prewarmed_base=prewarmed_base,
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
) -> None:
    prewarmed_base = await asyncio.to_thread(select_prewarmed_base_image, stack, docker_client)
    await asyncio.to_thread(prepare_polyglot_artifacts, clone_dir, stack, prewarmed_base)

    env = os.environ.copy()
    env["DOCKER_BUILDKIT"] = "1" if docker_buildkit else "0"
    env["BUILDKIT_PROGRESS"] = "plain"

    cmd = [
        "docker",
        "buildx",
        "build",
        "--load",
        "--progress=plain",
        "-f",
        str(clone_dir / ".branchbox" / "Dockerfile"),
        "-t",
        image_name,
    ]
    for k, v in sorted(build_args.items()):
        cmd.extend(["--build-arg", f"{k}={v}"])
    cmd.append(str(clone_dir))

    base_info = f"base={prewarmed_base}" if prewarmed_base else "base=python:3.12-slim (cold)"
    await log_cb(
        f"[polyglot] Building supervisor image '{image_name}' "
        f"({base_info}, profile={stack.resource_profile}, services={len(stack.services)})"
    )
    rc = await _run_streaming_command(
        cmd,
        env=env,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        step_label=f"polyglot build ({image_name})",
    )
    if rc != 0:
        raise BuildError(f"Polyglot Docker build failed with exit code {rc}.")

    await log_cb(f"[polyglot] Image '{image_name}' built successfully")
