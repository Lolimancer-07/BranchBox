from __future__ import annotations

import asyncio
import json
import os
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import docker
from docker.errors import DockerException

from app.schemas import (
    DetectedStack,
    HealthcheckConfig,
    ManualRuntime,
    ServiceKind,
    ServiceSpec,
    ServiceType,
    validate_healthcheck_path,
    validate_safe_relpath,
)
from app.services.builder import (
    _JINJA_ENV,
    PREWARMED_BASE_NODE20,
    PREWARMED_BASE_POLYGLOT,
    PREWARMED_BASE_PYTHON_ML,
    BuildError,
    _build_with_buildx,
    _rewrite_dockerfile_worker_base,
    _write_entrypoint_script,
    copy_static_tree,
    mark_worker_prewarmed_unavailable,
)
from app.services.preflight_scanner import strip_dockerfile_amd64_platform

MANUAL_RUNTIME_BASE_TAGS: dict[str, str] = {
    "node20": PREWARMED_BASE_NODE20,
    "python312": PREWARMED_BASE_PYTHON_ML,
    "polyglot": PREWARMED_BASE_POLYGLOT,
    "static": PREWARMED_BASE_NODE20,
}

MANUAL_RUNTIME_COLD_FALLBACKS: dict[str, str] = {
    "node20": "node:22-bookworm-slim",
    "python312": "python:3.12-slim",
    "polyglot": "python:3.12-slim",
    "static": "node:22-bookworm-slim",
}


def validate_manual_deploy_config(
    *,
    runtime: ManualRuntime,
    root_directory: str = ".",
    install_command: str | None = None,
    build_command: str | None = None,
    start_command: str | None = None,
    output_directory: str | None = None,
    dockerfile_path: str | None = None,
    app_port: int = 3000,
    healthcheck_path: str = "/",
) -> dict[str, Any]:
    """Validate and normalize explicit manual deploy configuration."""
    if runtime not in {"node20", "python312", "polyglot", "static", "dockerfile"}:
        raise BuildError(f"Unsupported manual runtime '{runtime}'.")

    norm_root = validate_safe_relpath(root_directory, field_name="root_directory", allow_dot=True) or "."
    clean_install = (install_command or "").strip() or None
    clean_build = (build_command or "").strip() or None
    clean_start = (start_command or "").strip() or None
    clean_output = (
        validate_safe_relpath(output_directory, field_name="output_directory", allow_dot=True)
        if output_directory and output_directory.strip()
        else None
    )
    clean_dockerfile = (
        validate_safe_relpath(dockerfile_path, field_name="dockerfile_path", allow_dot=False)
        if dockerfile_path and dockerfile_path.strip()
        else "Dockerfile"
    )
    norm_hc = validate_healthcheck_path(healthcheck_path)

    if runtime in {"node20", "python312", "polyglot"} and not clean_start:
        raise BuildError(
            f"start_command is required for manual '{runtime}' deployments.",
            error_code="missing_start_command",
        )

    if not (1 <= int(app_port) <= 65535):
        raise BuildError(f"app_port must be between 1 and 65535 (got {app_port}).")

    return {
        "runtime": runtime,
        "root_directory": norm_root,
        "install_command": clean_install,
        "build_command": clean_build,
        "start_command": clean_start,
        "output_directory": clean_output,
        "dockerfile_path": clean_dockerfile,
        "app_port": int(app_port),
        "healthcheck_path": norm_hc,
    }


def resolve_manual_root_dir(clone_dir: Path, root_directory: str = ".") -> Path:
    """Resolve root_directory strictly within clone_dir."""
    clone_root = clone_dir.resolve()
    norm_root = validate_safe_relpath(root_directory, field_name="root_directory", allow_dot=True) or "."
    target = clone_root if norm_root == "." else (clone_root / norm_root).resolve()
    if not target.is_relative_to(clone_root):
        raise BuildError(f"root_directory '{root_directory}' escapes repository boundary.")
    if not target.is_dir():
        raise BuildError(f"Configured root_directory '{norm_root}' does not exist in repository.")
    return target


def build_manual_detected_stack(
    *,
    runtime: ManualRuntime,
    root_directory: str = ".",
    install_command: str | None = None,
    build_command: str | None = None,
    start_command: str | None = None,
    output_directory: str | None = None,
    dockerfile_path: str | None = None,
    app_port: int = 3000,
    healthcheck_path: str = "/",
    service_type: ServiceType | None = None,
    preview_mode: str = "production",
    unify_workspace: bool = False,
    strip_amd64_platform: bool = False,
) -> DetectedStack:
    """Build synthetic DetectedStack metadata from explicit user settings (zero auto-detection)."""
    cfg = validate_manual_deploy_config(
        runtime=runtime,
        root_directory=root_directory,
        install_command=install_command,
        build_command=build_command,
        start_command=start_command,
        output_directory=output_directory,
        dockerfile_path=dockerfile_path,
        app_port=app_port,
        healthcheck_path=healthcheck_path,
    )
    resolved_service_type: ServiceType = (
        service_type
        if service_type in {"web", "static", "worker"}
        else ("static" if runtime == "static" else "web")
    )
    has_node = runtime in {"node20", "polyglot"}
    has_python = runtime in {"python312", "polyglot"}

    svc_kind: ServiceKind
    if resolved_service_type == "static":
        svc_kind = "static_web"
    elif resolved_service_type == "worker":
        svc_kind = "python_worker" if runtime == "python312" else "custom"
    elif runtime == "python312":
        svc_kind = "python_web"
    elif runtime in {"node20", "polyglot"}:
        svc_kind = "node_web"
    else:
        svc_kind = "custom"

    languages = {
        "node20": ["Node.js"],
        "python312": ["Python"],
        "polyglot": ["Node.js", "Python"],
        "static": ["Static"],
        "dockerfile": ["Dockerfile"],
    }[runtime]

    out_dir = cfg["output_directory"] or ("dist" if (cfg["install_command"] or cfg["build_command"]) else ".")
    effective_cmd = cfg["start_command"] or ("static" if runtime == "static" else "dockerfile-cmd")

    return DetectedStack(
        mode="manual",
        resource_profile="polyglot_ml" if runtime == "polyglot" else "standard",
        source="heuristic",
        languages=languages,
        has_node=has_node,
        has_python=has_python,
        has_ml=(runtime == "polyglot"),
        node_workdir=".",
        preview_mode="fast" if preview_mode == "fast" else "production",
        static_root=cfg["root_directory"] if runtime == "static" else ".",
        root_subdir=cfg["root_directory"],
        dockerfile_path=cfg["dockerfile_path"] if runtime == "dockerfile" else None,
        dockerfile_exposed_ports=[cfg["app_port"]] if runtime == "dockerfile" else [],
        use_workspace_copy=unify_workspace,
        install_cmd=cfg["install_command"],
        output_dir=cfg["output_directory"],
        static_spa_output_dir=out_dir if (runtime == "static" and (cfg["install_command"] or cfg["build_command"])) else None,
        service_type=resolved_service_type,
        strip_amd64_platform=strip_amd64_platform,
        primary_web_port=cfg["app_port"],
        healthcheck=HealthcheckConfig(path=cfg["healthcheck_path"]),
        services=[
            ServiceSpec(
                name="web",
                kind=svc_kind,
                language=runtime,
                cwd="/app",
                build_cmd=cfg["build_command"],
                cmd=effective_cmd,
                port=cfg["app_port"],
                is_primary_web=(resolved_service_type != "worker"),
            )
        ],
    )


def resolve_manual_base_image(
    runtime: ManualRuntime,
    *,
    build_worker_url: str = "",
    cache_registry: str = "",
    force_cold: bool = False,
    docker_client: docker.DockerClient | None = None,
) -> tuple[str, str | None, bool]:
    """Return `(base_image, prewarmed_tag_used, needs_polyglot_cold_node)` for manual Dockerfiles."""
    if runtime not in MANUAL_RUNTIME_BASE_TAGS:
        raise BuildError(f"Runtime '{runtime}' does not use managed base images.")
    prewarmed_tag = MANUAL_RUNTIME_BASE_TAGS[runtime]
    cold_fallback = MANUAL_RUNTIME_COLD_FALLBACKS[runtime]

    if not force_cold:
        if build_worker_url.strip() and cache_registry.strip():
            clean_reg = cache_registry.strip().rstrip("/").removeprefix("http://").removeprefix("https://")
            return f"{clean_reg}/branchbox/{prewarmed_tag}", prewarmed_tag, False
        client = docker_client
        close_client = False
        if client is None and not build_worker_url.strip():
            try:
                client = docker.from_env()
                close_client = True
            except DockerException:
                client = None
        if client is not None:
            try:
                client.images.get(prewarmed_tag)
                return prewarmed_tag, prewarmed_tag, False
            except DockerException:
                pass
            finally:
                if close_client:
                    try:
                        client.close()
                    except Exception:
                        pass
        else:
            # No local Docker daemon inspection available -> prefer deterministic prewarmed registry ref if configured, else tag
            if cache_registry.strip():
                clean_reg = cache_registry.strip().rstrip("/").removeprefix("http://").removeprefix("https://")
                return f"{clean_reg}/branchbox/{prewarmed_tag}", prewarmed_tag, False
            return cold_fallback, None, (runtime == "polyglot")

    return cold_fallback, None, (runtime == "polyglot")


def _sanitize_arg_key(key: str) -> str | None:
    cleaned = str(key).strip()
    if cleaned and cleaned.replace("_", "").isalnum() and (cleaned[0].isalpha() or cleaned[0] == "_"):
        return cleaned
    return None


def prepare_manual_dockerfile(
    clone_dir: Path,
    *,
    runtime: ManualRuntime,
    root_directory: str = ".",
    install_command: str | None = None,
    build_command: str | None = None,
    start_command: str | None = None,
    output_directory: str | None = None,
    app_port: int = 3000,
    build_args: dict[str, str] | None = None,
    base_image: str | None = None,
    prewarmed_tag: str | None = None,
    cache_registry: str = "",
    install_polyglot_cold_node: bool = False,
    unify_workspace: bool = False,
    export_static_scratch: bool = True,
    out_filename: str = "Dockerfile.manual",
) -> Path:
    """Render deterministic `.branchbox/Dockerfile.manual` without any auto-detection."""
    cfg = validate_manual_deploy_config(
        runtime=runtime,
        root_directory=root_directory,
        install_command=install_command,
        build_command=build_command,
        start_command=start_command,
        output_directory=output_directory,
        app_port=app_port,
    )
    resolve_manual_root_dir(clone_dir, cfg["root_directory"])

    is_static = runtime == "static"
    resolved_base = base_image or (
        MANUAL_RUNTIME_BASE_TAGS[runtime] if runtime in MANUAL_RUNTIME_BASE_TAGS else MANUAL_RUNTIME_COLD_FALLBACKS["node20"]
    )
    meta_dir = clone_dir / ".branchbox"
    meta_dir.mkdir(parents=True, exist_ok=True)
    if unify_workspace:
        _write_entrypoint_script(meta_dir)

    copy_src = "." if cfg["root_directory"] == "." else f"{cfg['root_directory']}/"
    out_dir_rel = (cfg["output_directory"] or "dist").strip("/") or "."
    static_copy_src = (
        copy_src
        if out_dir_rel in {"", "."}
        else (f"{out_dir_rel}/" if cfg["root_directory"] == "." else f"{cfg['root_directory']}/{out_dir_rel}/")
    )
    arg_keys = [
        cleaned
        for k in sorted((build_args or {}).keys())
        if (cleaned := _sanitize_arg_key(k)) is not None
    ]
    cmd_str = cfg["start_command"] or "echo ready"
    template = _JINJA_ENV.get_template("Dockerfile.manual.j2")
    rendered = template.render(
        is_static=is_static,
        export_static_scratch=export_static_scratch,
        base_image=resolved_base,
        install_polyglot_cold_node=install_polyglot_cold_node,
        copy_src=copy_src,
        static_copy_src=static_copy_src,
        build_arg_keys=arg_keys,
        install_command=cfg["install_command"],
        build_command=cfg["build_command"],
        start_cmd_exec_json=json.dumps(["/bin/sh", "-c", cmd_str]),
        output_dir_rel=out_dir_rel,
        app_port=cfg["app_port"],
        unify_workspace=unify_workspace,
    )
    df_path = meta_dir / out_filename
    df_path.write_text(rendered, encoding="utf-8")
    if prewarmed_tag and cache_registry.strip() and not base_image:
        _rewrite_dockerfile_worker_base(df_path, prewarmed_tag, cache_registry)
    return df_path


async def build_manual_artifact(
    *,
    clone_dir: Path,
    image_name: str,
    runtime: ManualRuntime,
    root_directory: str = ".",
    install_command: str | None = None,
    build_command: str | None = None,
    start_command: str | None = None,
    output_directory: str | None = None,
    dockerfile_path: str | None = None,
    app_port: int = 3000,
    healthcheck_path: str = "/",
    service_type: ServiceType | None = None,
    public_env: dict[str, str] | None = None,
    build_secrets: dict[str, str] | None = None,
    docker_buildkit: bool = True,
    log_cb: Callable[[str], Awaitable[None]],
    timeout_seconds: int = 300,
    docker_client: docker.DockerClient | None = None,
    build_worker_url: str = "",
    build_worker_token: str = "",
    require_build_worker: bool = False,
    cache_registry: str = "",
    cache_key: str = "",
    project_cache_id: str = "",
    export_cache: bool = False,
    export_cache_mode: str = "",
    exclude_vcs_context: bool = True,
    unify_workspace: bool = False,
    strip_amd64_platform: bool = False,
    static_dest_dir: Path | None = None,
    telemetry_out: dict[str, Any] | None = None,
) -> tuple[DetectedStack, bool]:
    """Execute a 100% deterministic manual build cleanly bypassing Railpack/detector/polyglot_supervisor.

    Returns `(stack, exported_static)`.
    """
    cfg = validate_manual_deploy_config(
        runtime=runtime,
        root_directory=root_directory,
        install_command=install_command,
        build_command=build_command,
        start_command=start_command,
        output_directory=output_directory,
        dockerfile_path=dockerfile_path,
        app_port=app_port,
        healthcheck_path=healthcheck_path,
    )
    eff_root = resolve_manual_root_dir(clone_dir, cfg["root_directory"])
    stack = build_manual_detected_stack(
        runtime=runtime,
        root_directory=cfg["root_directory"],
        install_command=cfg["install_command"],
        build_command=cfg["build_command"],
        start_command=cfg["start_command"],
        output_directory=cfg["output_directory"],
        dockerfile_path=cfg["dockerfile_path"],
        app_port=cfg["app_port"],
        healthcheck_path=cfg["healthcheck_path"],
        service_type=service_type,
        unify_workspace=unify_workspace,
        strip_amd64_platform=strip_amd64_platform,
    )

    build_args = {**dict(public_env or {}), "PORT": str(cfg["app_port"]), "HOST": "0.0.0.0"}

    if runtime == "static" and static_dest_dir is not None:
        static_dest_dir.mkdir(parents=True, exist_ok=True)
        out_dir_rel = cfg["output_directory"] or "."

        # Sub-case 1: plain static assets with empty install & build commands -> direct copy, zero container build
        if not cfg["install_command"] and not cfg["build_command"]:
            src_assets = eff_root if out_dir_rel == "." else (eff_root / out_dir_rel).resolve()
            if not src_assets.is_relative_to(eff_root):
                raise BuildError(f"output_directory '{out_dir_rel}' escapes root_directory.")
            if not src_assets.is_dir():
                raise BuildError(f"Static output directory '{cfg['root_directory']}/{out_dir_rel}' was not found.")
            copied = await asyncio.to_thread(copy_static_tree, src_assets, static_dest_dir)
            if copied == 0:
                raise BuildError(f"Static output directory '{out_dir_rel}' contains no servable files.")
            await log_cb(f"[manual:static] Packaged {copied} static asset(s) directly (zero build container needed)")
            return stack, True

        # Sub-case 2: built static SPA -> compile inside node20 and extract output_directory directly
        await _build_manual_image_with_fallback(
            clone_dir=clone_dir,
            image_name=image_name or f"static-{project_cache_id or static_dest_dir.name}",
            runtime="static",
            cfg=cfg,
            build_args=build_args,
            build_secrets=build_secrets,
            docker_buildkit=docker_buildkit,
            log_cb=log_cb,
            timeout_seconds=timeout_seconds,
            docker_client=docker_client,
            build_worker_url=build_worker_url,
            build_worker_token=build_worker_token,
            require_build_worker=require_build_worker,
            cache_registry=cache_registry,
            cache_key=cache_key,
            project_cache_id=project_cache_id,
            export_cache=False,
            export_cache_mode="",
            exclude_vcs_context=True,
            unify_workspace=False,
            export_static=True,
            static_dest_dir=static_dest_dir,
            telemetry_out=telemetry_out,
        )
        return stack, True

    if runtime == "static":
        # Sandbox /session static preview without static-host: build runnable Nginx container image
        await _build_manual_image_with_fallback(
            clone_dir=clone_dir,
            image_name=image_name,
            runtime="static",
            cfg=cfg,
            build_args=build_args,
            build_secrets=build_secrets,
            docker_buildkit=docker_buildkit,
            log_cb=log_cb,
            timeout_seconds=timeout_seconds,
            docker_client=docker_client,
            build_worker_url=build_worker_url,
            build_worker_token=build_worker_token,
            require_build_worker=require_build_worker,
            cache_registry=cache_registry,
            cache_key=cache_key,
            project_cache_id=project_cache_id,
            export_cache=export_cache,
            export_cache_mode=export_cache_mode,
            exclude_vcs_context=exclude_vcs_context,
            unify_workspace=False,
            export_static=False,
            static_dest_dir=None,
            telemetry_out=telemetry_out,
        )
        return stack, False

    if runtime == "dockerfile":
        df_rel = cfg["dockerfile_path"] or "Dockerfile"
        df_full = (eff_root / df_rel).resolve()
        if not df_full.is_relative_to(eff_root):
            raise BuildError(f"dockerfile_path '{df_rel}' escapes root_directory.")
        if not df_full.is_file():
            raise BuildError(f"Configured Dockerfile not found at '{cfg['root_directory']}/{df_rel}'.")

        target_df = df_full
        cleanup_temp_df: Path | None = None
        if strip_amd64_platform:
            raw_df = await asyncio.to_thread(df_full.read_text, encoding="utf-8", errors="replace")
            stripped_df, changed = strip_dockerfile_amd64_platform(raw_df)
            if changed:
                meta_dir = eff_root / ".branchbox"
                meta_dir.mkdir(parents=True, exist_ok=True)
                target_df = meta_dir / "Dockerfile.manual-native"
                await asyncio.to_thread(target_df.write_text, stripped_df, encoding="utf-8")
                cleanup_temp_df = target_df
                await log_cb(f"[manual:dockerfile] Stripped --platform=linux/amd64 from {df_rel}")

        await log_cb(
            f"[manual:dockerfile] Building '{image_name}' from {cfg['root_directory']}/{df_rel} (port={cfg['app_port']})"
        )
        try:
            await _build_with_buildx(
                clone_dir=eff_root,
                dockerfile_path=target_df,
                image_name=image_name,
                docker_buildkit=docker_buildkit,
                log_cb=log_cb,
                timeout_seconds=timeout_seconds,
                step_label=f"manual dockerfile build ({image_name})",
                build_args=build_args,
                build_secrets=build_secrets,
                exclude_vcs_context=exclude_vcs_context,
                build_worker_url=build_worker_url,
                build_worker_token=build_worker_token,
                require_build_worker=require_build_worker,
                cache_registry=cache_registry,
                cache_key=cache_key,
                export_cache=export_cache,
                export_cache_mode=export_cache_mode,
                project_cache_id=project_cache_id,
                telemetry_out=telemetry_out,
            )
        finally:
            if cleanup_temp_df is not None:
                cleanup_temp_df.unlink(missing_ok=True)
        return stack, False

    await _build_manual_image_with_fallback(
        clone_dir=clone_dir,
        image_name=image_name,
        runtime=runtime,
        cfg=cfg,
        build_args=build_args,
        build_secrets=build_secrets,
        docker_buildkit=docker_buildkit,
        log_cb=log_cb,
        timeout_seconds=timeout_seconds,
        docker_client=docker_client,
        build_worker_url=build_worker_url,
        build_worker_token=build_worker_token,
        require_build_worker=require_build_worker,
        cache_registry=cache_registry,
        cache_key=cache_key,
        project_cache_id=project_cache_id,
        export_cache=export_cache,
        export_cache_mode=export_cache_mode,
        exclude_vcs_context=exclude_vcs_context,
        unify_workspace=unify_workspace,
        export_static=False,
        static_dest_dir=None,
        telemetry_out=telemetry_out,
    )
    return stack, False


async def _build_manual_image_with_fallback(
    *,
    clone_dir: Path,
    image_name: str,
    runtime: ManualRuntime,
    cfg: dict[str, Any],
    build_args: dict[str, str],
    build_secrets: dict[str, str] | None,
    docker_buildkit: bool,
    log_cb: Callable[[str], Awaitable[None]],
    timeout_seconds: int,
    docker_client: docker.DockerClient | None,
    build_worker_url: str,
    build_worker_token: str,
    require_build_worker: bool,
    cache_registry: str,
    cache_key: str,
    project_cache_id: str,
    export_cache: bool,
    export_cache_mode: str,
    exclude_vcs_context: bool,
    unify_workspace: bool,
    export_static: bool,
    static_dest_dir: Path | None,
    telemetry_out: dict[str, Any] | None,
) -> None:
    async def _run_attempt(force_cold: bool) -> None:
        base_image, prewarmed_tag, cold_polyglot_node = await asyncio.to_thread(
            resolve_manual_base_image,
            runtime,
            build_worker_url=build_worker_url,
            cache_registry=cache_registry,
            force_cold=force_cold,
            docker_client=docker_client,
        )
        df_path = await asyncio.to_thread(
            prepare_manual_dockerfile,
            clone_dir,
            runtime=runtime,
            root_directory=cfg["root_directory"],
            install_command=cfg["install_command"],
            build_command=cfg["build_command"],
            start_command=cfg["start_command"],
            output_directory=cfg["output_directory"],
            app_port=cfg["app_port"],
            build_args=build_args,
            base_image=base_image,
            prewarmed_tag=prewarmed_tag,
            cache_registry=cache_registry,
            install_polyglot_cold_node=cold_polyglot_node,
            unify_workspace=unify_workspace,
            export_static_scratch=export_static,
        )
        await log_cb(
            f"[manual:{runtime}] Building '{image_name}' from {base_image} "
            f"(root={cfg['root_directory']}, port={cfg['app_port']})"
        )
        await _build_with_buildx(
            clone_dir=clone_dir,
            dockerfile_path=df_path,
            image_name=image_name,
            docker_buildkit=docker_buildkit,
            log_cb=log_cb,
            timeout_seconds=timeout_seconds,
            step_label=f"manual {runtime} build ({image_name})",
            build_args=build_args,
            build_secrets=build_secrets,
            exclude_vcs_context=exclude_vcs_context,
            build_worker_url=build_worker_url,
            build_worker_token=build_worker_token,
            require_build_worker=require_build_worker,
            cache_registry=cache_registry,
            cache_key=cache_key,
            prewarmed_tag=prewarmed_tag or "",
            telemetry_out=telemetry_out,
            export_cache=export_cache,
            export_cache_mode=export_cache_mode,
            project_cache_id=project_cache_id,
            export_static=export_static,
            static_dest_dir=static_dest_dir,
        )
        if export_static and static_dest_dir is not None and static_dest_dir.is_dir():
            os.chmod(static_dest_dir, 0o775)
            for root_p, dirs, files in os.walk(static_dest_dir):
                for d_name in dirs:
                    try:
                        os.chmod(os.path.join(root_p, d_name), 0o775)
                    except OSError:
                        pass
                for f_name in files:
                    try:
                        os.chmod(os.path.join(root_p, f_name), 0o664)
                    except OSError:
                        pass

    try:
        await _run_attempt(force_cold=False)
    except BuildError as exc:
        err_l = str(exc).lower()
        prewarmed_tag = MANUAL_RUNTIME_BASE_TAGS.get(runtime, "")
        missing_base = (
            "branchbox-base-" in err_l
            and any(tok in err_l for tok in ("not found", "manifest unknown", "pull access", "no such image", "failed to resolve"))
        )
        if not missing_base:
            raise
        if cache_registry.strip() and prewarmed_tag:
            mark_worker_prewarmed_unavailable(cache_registry, prewarmed_tag)
        await log_cb(
            f"[manual:{runtime}] Pre-warmed base image {prewarmed_tag} unavailable; retrying with standard base..."
        )
        await _run_attempt(force_cold=True)
