import ast
import json
import os
import re
from pathlib import Path
from typing import Literal

import yaml

from app.schemas import (
    BackingServiceConfig,
    BuildMode,
    DetectedStack,
    HealthcheckConfig,
    PreviewMode,
    ResourceProfile,
    ServiceKind,
    ServiceSpec,
    SessionOverrides,
    validate_safe_relpath,
)
from app.services.compose_translate import COMPOSE_FILE_NAMES, compose_to_services
from app.services.detectors.branchbox_yml import (
    BranchboxConfigError,
    BranchboxYmlConfig,
    BranchboxYmlService,
    load_branchbox_yml_config,
)
from app.services.detectors.capabilities import (
    C_MAIN_RE,
    IMPORT_TO_PYPI,
    ML_PACKAGES,
    PROCFILE_LINE_RE,
    SKIP_DIRS,
    SKIP_PYTHON_DIRS,
    SKIP_PYTHON_PREFIXES,
    SKIP_PYTHON_SUFFIXES,
    _build_language_badges,
    _read_package_json_safe,
    _read_text_safe,
    _RepoCapabilities,
    _scan_repo_capabilities,
    _select_primary_package_json,
    _walk_repo_files,
)
from app.services.env_hydrator import compute_repo_source_size_mb, inspect_writable_needs

__all__ = [
    "BranchboxConfigError",
    "BranchboxYmlConfig",
    "BranchboxYmlService",
    "C_MAIN_RE",
    "IMPORT_TO_PYPI",
    "ML_PACKAGES",
    "PROCFILE_LINE_RE",
    "SKIP_DIRS",
    "SKIP_PYTHON_DIRS",
    "SKIP_PYTHON_PREFIXES",
    "SKIP_PYTHON_SUFFIXES",
    "detect_stack",
]


def _sanitize_service_name(raw: str, existing: set[str]) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", raw.lower()).strip("_-") or "service"
    if not cleaned[0].isalnum():
        cleaned = f"svc_{cleaned}"
    candidate = cleaned[:56]
    idx = 2
    while candidate in existing:
        candidate = f"{cleaned[:50]}_{idx}"
        idx += 1
    existing.add(candidate)
    return candidate


def _normalize_container_cwd(cwd: str | None) -> str:
    if not cwd or cwd.strip() in {".", "./"}:
        return "/app"
    val = cwd.strip()
    if val.startswith("/app"):
        return val
    return f"/app/{val.lstrip('./')}"


def _default_js_preview_mode(explicit: PreviewMode | None = None) -> PreviewMode:
    if explicit in {"fast", "production"}:
        return explicit
    env_val = os.environ.get("JS_PREVIEW_MODE", "fast").strip().lower()
    return "production" if env_val == "production" else "fast"


def _cmd_is_fast_preview_node(cmd: str) -> bool:
    low = cmd.lower()
    return any(
        tok in low
        for tok in (
            "next dev",
            "next start",
            "vite --host",
            "vite dev",
            "vite preview",
            "astro dev",
            "astro preview",
            "nuxt dev",
            "pnpm run dev",
            "npm run dev",
            "yarn dev",
        )
    )


def _finalize_stack(
    *,
    repo_dir: Path,
    source: Literal[
        "branchbox_yml",
        "compose",
        "dockerfile",
        "static_html",
        "procfile",
        "pyproject",
        "cargo",
        "go_mod",
        "heuristic",
    ],
    services: list[ServiceSpec],
    caps: _RepoCapabilities,
    forced_profile: ResourceProfile | None = None,
    forced_mode: BuildMode | None = None,
    forced_preview_mode: PreviewMode | None = None,
    default_preview_mode: PreviewMode = "fast",
    root_subdir: str = ".",
    dockerfile_path: str | None = None,
    dockerfile_exposed_ports: list[int] | None = None,
    static_root: str = ".",
    apt_pkgs: list[str] | None = None,
    setup_cmd: str | None = None,
    migrate_cmd: str | None = None,
    seed_cmd: str | None = None,
    declared_backing_services: list[BackingServiceConfig] | None = None,
    healthcheck: HealthcheckConfig | None = None,
    startup_timeout_seconds: int | None = None,
    loopback_forwarder: bool = True,
) -> DetectedStack:
    services_sorted = sorted(services, key=lambda s: (s.priority, s.name))

    primary_web_port: int | None = None
    for svc in services_sorted:
        if svc.is_primary_web and svc.port:
            primary_web_port = svc.port
            break

    if primary_web_port is None and dockerfile_exposed_ports:
        primary_web_port = dockerfile_exposed_ports[0]

    if primary_web_port is None:
        # Promote highest-priority HTTP-capable web service if none explicitly flagged
        for svc in reversed(services_sorted):
            if svc.kind in {"node_web", "python_web", "go_web", "rust_web", "static_web"} and svc.port:
                svc.is_primary_web = True
                primary_web_port = svc.port
                break

    if primary_web_port is None:
        for svc in services_sorted:
            if svc.port and svc.port != 1883 and svc.kind != "broker":
                svc.is_primary_web = True
                primary_web_port = svc.port
                break

    secondary_http_port: int | None = None
    secondary_ws_port: int | None = None
    mqtt_ws_port: int | None = None

    candidate_secondary_http: list[int] = []
    for svc in services_sorted:
        if svc.kind == "broker":
            if 9001 in svc.secondary_ports or svc.port == 9001:
                mqtt_ws_port = 9001
            continue
        candidate_ports: list[int] = []
        if svc.port:
            candidate_ports.append(svc.port)
        candidate_ports.extend(svc.secondary_ports)
        for p in candidate_ports:
            if p == primary_web_port or p == 1883:
                continue
            if p == 9001:
                mqtt_ws_port = 9001
            elif p in {8765, 8081, 8082, 4000} and secondary_ws_port is None:
                secondary_ws_port = p
            elif p not in candidate_secondary_http:
                candidate_secondary_http.append(p)

    for p in candidate_secondary_http:
        if p in {8000, 8001, 8080, 8766, 5000}:
            secondary_http_port = p
            break
    if secondary_http_port is None and candidate_secondary_http:
        secondary_http_port = candidate_secondary_http[0]

    if forced_profile is not None:
        resource_profile: ResourceProfile = forced_profile
    elif caps.has_ml or len(services_sorted) >= 3:
        resource_profile = "polyglot_ml"
    else:
        resource_profile = "standard"

    has_nixpacks_cfg = any(
        (repo_dir / cfg).is_file()
        for cfg in ("nixpacks.toml", "nixpacks.json", "railway.toml", "railway.json")
    )

    if forced_mode is not None:
        mode: BuildMode = forced_mode
    elif source == "branchbox_yml":
        mode = "polyglot_supervisor"
    elif source == "dockerfile":
        mode = "native_dockerfile"
    elif source == "static_html":
        mode = "static_html"
    else:
        has_python_service = any(s.kind in {"python_web", "python_worker"} for s in services_sorted)
        has_rust_service = any(s.kind == "rust_web" for s in services_sorted)
        multi_or_polyglot = (
            len(services_sorted) > 1
            or caps.has_mosquitto
            or caps.has_c
            or (caps.has_python and caps.has_node)
            or (caps.has_go and caps.has_node)
            or (has_rust_service and caps.has_node)
            or (caps.has_go and has_python_service)
            or (has_rust_service and has_python_service)
        )
        if multi_or_polyglot:
            mode = "polyglot_supervisor"
        elif has_nixpacks_cfg:
            mode = "nixpacks"
        elif (caps.has_rust and not caps.has_node and not caps.has_python) or has_rust_service or caps.has_go or caps.has_dart:
            mode = "recipe"
        elif (
            has_python_service
            and not caps.has_node
            and (
                caps.has_pyproject
                or caps.has_django
                or caps.has_streamlit
                or caps.has_gradio
                or caps.has_flask
                or caps.has_fastapi
                or not caps.has_python_manifest
            )
        ):
            mode = "recipe"
        elif caps.has_node or caps.has_python or has_python_service:
            mode = "standard"
        else:
            mode = "nixpacks"

    if mode in {"standard", "nixpacks", "static_html"}:
        primary_web_port = 3000
        for svc in services_sorted:
            if svc.is_primary_web:
                svc.port = 3000
    elif primary_web_port is None:
        primary_web_port = 3000

    languages = _build_language_badges(
        has_c=caps.has_c,
        has_go=caps.has_go,
        has_rust=caps.has_rust,
        has_mosquitto=caps.has_mosquitto,
        has_python=caps.has_python,
        has_ml=caps.has_ml,
        has_node=caps.has_node,
        repo_dir=repo_dir,
        node_workdir=caps.node_workdir,
        has_ruby=caps.has_ruby,
        has_php=caps.has_php,
        has_java=caps.has_java,
        has_dotnet=caps.has_dotnet,
        has_elixir=caps.has_elixir,
        has_deno=caps.has_deno,
        has_bun=caps.has_bun,
        has_scala=caps.has_scala,
        has_dart=caps.has_dart,
    )
    if mode == "static_html" and "Static HTML" not in languages:
        languages.append("Static HTML")
    elif mode == "native_dockerfile" and not languages:
        languages.append("Dockerfile")

    if mode in {"native_dockerfile", "static_html"}:
        effective_preview_mode: PreviewMode = "production"
    elif forced_preview_mode is not None:
        effective_preview_mode = forced_preview_mode
    elif caps.has_node and any(s.kind == "node_web" and _cmd_is_fast_preview_node(s.cmd) for s in services_sorted):
        effective_preview_mode = default_preview_mode
    else:
        effective_preview_mode = "production"

    if effective_preview_mode == "fast":
        updated_fast_svcs: list[ServiceSpec] = []
        for s in services_sorted:
            if s.kind == "node_web" and s.env.get("NODE_ENV") == "production" and _cmd_is_fast_preview_node(s.cmd):
                cleaned_env = {k: v for k, v in s.env.items() if k != "NODE_ENV"}
                updated_fast_svcs.append(s.model_copy(update={"env": cleaned_env}))
            else:
                updated_fast_svcs.append(s)
        services_sorted = updated_fast_svcs

    writable = inspect_writable_needs(repo_dir, has_env_example=caps.has_env_example)
    fast_js_writable = effective_preview_mode == "fast" and caps.has_node
    needs_writable = writable.needs_writable_workspace or fast_js_writable
    use_workspace = (writable.use_workspace_copy or (fast_js_writable and writable.repo_size_mb < 64.0)) and mode != "native_dockerfile"

    effective_source = source
    if source == "heuristic" and mode == "recipe":
        if caps.has_rust:
            effective_source = "cargo"
        elif caps.has_go:
            effective_source = "go_mod"
        elif caps.has_pyproject:
            effective_source = "pyproject"

    static_spa_out: str | None = None
    if effective_preview_mode == "production" and mode == "standard" and caps.node_spa_output_dir:
        static_spa_out = caps.node_spa_output_dir

    detected_fw = "static" if mode == "static_html" else (
        "nextjs" if "next" in caps.node_deps
        else "vite" if "vite" in caps.node_deps
        else "react-scripts" if "react-scripts" in caps.node_deps
        else "astro" if "astro" in caps.node_deps
        else "node" if caps.has_node
        else "python" if caps.has_python
        else "dockerfile" if mode == "native_dockerfile"
        else "generic"
    )
    from app.services.preflight_scanner import classify_service_type
    inferred_service_type = classify_service_type(
        framework=detected_fw,
        has_dockerfile=(mode == "native_dockerfile"),
        node_deps=caps.node_deps,
        python_deps=caps.python_deps,
        next_config_text=caps.next_config_text,
        has_astro_ssr=caps.has_astro_ssr,
    )
    if mode == "static_html":
        inferred_service_type = "static"

    return DetectedStack(
        mode=mode,
        resource_profile=resource_profile,
        source=effective_source,
        languages=languages,
        has_mosquitto=caps.has_mosquitto,
        has_c=caps.has_c,
        has_go=caps.has_go,
        has_rust=caps.has_rust,
        has_python=caps.has_python,
        has_ml=caps.has_ml,
        has_node=caps.has_node,
        has_prisma=caps.has_prisma,
        node_package_manager=caps.node_pm,
        node_workdir=caps.node_workdir,
        node_install_dir=caps.node_install_dir,
        node_is_monorepo=caps.node_is_monorepo,
        node_has_build_script=caps.node_has_build,
        node_root_has_build_script=caps.node_root_has_build,
        output_dir=static_spa_out,
        static_spa_output_dir=static_spa_out,
        service_type=inferred_service_type,
        uses_sqlite=caps.uses_sqlite,
        preview_mode=effective_preview_mode,
        python_tool=caps.python_tool,
        python_version_hint=caps.python_version_hint,
        runtime_versions=dict(caps.runtime_versions),
        python_requirements_files=caps.req_files,
        python_editable_packages=caps.editable_pkgs,
        inferred_python_packages=caps.inferred_python_packages,
        has_compose_file=caps.has_compose_file,
        compose_services_count=caps.compose_services_count,
        static_root=static_root,
        root_subdir=root_subdir,
        dockerfile_path=dockerfile_path,
        dockerfile_exposed_ports=dockerfile_exposed_ports or [],
        needs_writable_workspace=needs_writable,
        use_workspace_copy=use_workspace,
        writable_paths=writable.writable_paths,
        has_env_example=caps.has_env_example,
        apt_pkgs=list(apt_pkgs or []),
        setup_cmd=setup_cmd,
        migrate_cmd=migrate_cmd,
        seed_cmd=seed_cmd,
        declared_backing_services=list(declared_backing_services or []),
        healthcheck=healthcheck,
        startup_timeout_seconds=startup_timeout_seconds,
        loopback_forwarder=loopback_forwarder,
        primary_web_port=primary_web_port,
        secondary_http_port=secondary_http_port,
        secondary_ws_port=secondary_ws_port,
        mqtt_ws_port=mqtt_ws_port,
        services=services_sorted,
    )


def _extract_python_imported_stems(source: str) -> set[str]:
    stems: set[str] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return stems
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                stems.add(parts[-1])
        elif isinstance(node, ast.ImportFrom) and node.module:
            parts = node.module.split(".")
            stems.add(parts[-1])
            for alias in node.names:
                if alias.name != "*":
                    stems.add(alias.name.split(".")[-1])
    return stems


def _extract_python_ports(source: str) -> tuple[int | None, list[int]]:
    primary: int | None = None
    extra: list[int] = []

    ws_match = re.search(r"WS_PORT\b[^\n]*?(\d{4,5})", source)
    api_match = re.search(r"API_PORT\b[^\n]*?(\d{4,5})", source)
    if ws_match:
        p = int(ws_match.group(1))
        if 1024 <= p <= 65535:
            primary = p
    if api_match:
        p = int(api_match.group(1))
        if 1024 <= p <= 65535:
            if primary is None:
                primary = p
            elif p != primary:
                extra.append(p)

    if primary is None:
        port_match = re.search(
            r"(?:port\s*=\s*(?:int\([^)]*?)?(\d{4,5})|PORT[\"']?\s*,\s*[\"']?(\d{4,5}))",
            source,
        )
        if port_match:
            val = port_match.group(1) or port_match.group(2)
            p = int(val)
            if 1024 <= p <= 65535:
                primary = p

    if primary is None and any(fw in source for fw in ("FastAPI(", "Flask(", "uvicorn.run(")):
        primary = 8000

    return primary, extra


def _resolve_contained_path(
    repo_dir: Path,
    rel_path: str | None,
    *,
    expect_dir: bool = False,
    expect_file: bool = False,
) -> tuple[Path, str]:
    """Resolve a user/config path safely inside repo_dir, blocking traversal & symlink escapes."""
    root_res = repo_dir.resolve()
    if not rel_path or rel_path.strip() in {".", "./"}:
        return root_res, "."
    cleaned = validate_safe_relpath(rel_path, field_name="path", allow_dot=True) or "."
    if cleaned == ".":
        return root_res, "."
    candidate = (root_res / cleaned).resolve()
    if not candidate.is_relative_to(root_res):
        raise BranchboxConfigError(f"Path '{rel_path}' escapes repository clone root.")
    if expect_dir and not candidate.is_dir():
        raise BranchboxConfigError(f"Configured directory '{cleaned}' does not exist in repository.")
    if expect_file and not candidate.is_file():
        raise BranchboxConfigError(f"Configured file '{cleaned}' does not exist in repository.")
    return candidate, cleaned


def _normalize_backing_specs(
    raw_items: list[str | BackingServiceConfig],
) -> list[BackingServiceConfig]:
    out: list[BackingServiceConfig] = []
    seen: set[str] = set()
    for item in raw_items:
        cfg = item if isinstance(item, BackingServiceConfig) else BackingServiceConfig(kind=item)  # type: ignore[arg-type]
        if cfg.kind not in seen:
            seen.add(cfg.kind)
            out.append(cfg)
    return out


def _detect_from_branchbox_yml(
    yml_path: Path,
    repo_dir: Path,
    files: list[Path],
    *,
    allow_native_dockerfile: bool = True,
    default_preview_mode: PreviewMode = "fast",
) -> DetectedStack:
    cfg = load_branchbox_yml_config(yml_path)
    effective_subdir = (
        (cfg.build.root_subdir if cfg.build else None)
        or cfg.root_subdir
        or "."
    )
    scan_dir, norm_subdir = _resolve_contained_path(repo_dir, effective_subdir, expect_dir=True)
    scan_files = files if norm_subdir == "." else _walk_repo_files(scan_dir, max_depth=5)
    caps = _scan_repo_capabilities(scan_dir, scan_files)

    seen_names: set[str] = set()
    services: list[ServiceSpec] = []
    forced_profile: ResourceProfile | None = cfg.resource_profile

    apt_pkgs = list(cfg.apt_pkgs)
    if cfg.build and cfg.build.apt_pkgs:
        for pkg in cfg.build.apt_pkgs:
            if pkg not in apt_pkgs:
                apt_pkgs.append(pkg)

    setup_cmd = (cfg.build.setup_cmd if cfg.build else None) or cfg.setup_cmd
    top_build_cmd = (cfg.build.build_cmd if cfg.build else None) or cfg.build_cmd
    top_start_cmd = (cfg.build.start_cmd if cfg.build else None) or cfg.start_cmd
    df_rel = cfg.build.dockerfile if cfg.build else None
    declared_backing = _normalize_backing_specs(list(cfg.backing_services))

    if df_rel and allow_native_dockerfile:
        df_abs, df_norm = _resolve_contained_path(repo_dir, df_rel, expect_file=True)
        stack = _detect_from_dockerfile(df_abs, repo_dir, files, caps=caps, relative_name=df_norm)
        if cfg.port:
            updated_svcs = [
                s.model_copy(update={"port": cfg.port}) if s.is_primary_web else s
                for s in stack.services
            ]
            stack = stack.model_copy(update={"services": updated_svcs, "primary_web_port": cfg.port})
        return stack.model_copy(
            update={
                "source": "branchbox_yml",
                "resource_profile": forced_profile or stack.resource_profile,
                "root_subdir": norm_subdir,
                "apt_pkgs": apt_pkgs,
                "setup_cmd": setup_cmd,
                "migrate_cmd": cfg.migrate_cmd,
                "seed_cmd": cfg.seed_cmd,
                "declared_backing_services": declared_backing,
                "healthcheck": cfg.healthcheck,
                "startup_timeout_seconds": cfg.startup_timeout_seconds,
                "loopback_forwarder": cfg.loopback_forwarder,
            }
        )

    if cfg.services:
        for item in cfg.services:
            name = _sanitize_service_name(item.name, seen_names)
            if item.resource_profile in {"polyglot_ml", "ml"}:
                forced_profile = item.resource_profile
            if item.requires_broker:
                caps.has_mosquitto = True

            # Verify cwd containment inside repo_dir even if /app-prefixed
            cwd_rel = item.cwd.removeprefix("/app").lstrip("/") or "."
            _resolve_contained_path(repo_dir, cwd_rel, expect_dir=False)

            cmd_lower = item.cmd.lower()
            kind: ServiceKind = "custom"
            if "mosquitto" in cmd_lower or name in {"mosquitto", "broker", "mqtt"}:
                kind = "broker"
                caps.has_mosquitto = True
            elif item.build_cmd and "gcc" in item.build_cmd.lower():
                kind = "c_binary"
                caps.has_c = True
            elif "next" in cmd_lower or "node" in cmd_lower or "vite" in cmd_lower or "npm" in cmd_lower or "pnpm" in cmd_lower:
                kind = "node_web"
                caps.has_node = True
            elif "python" in cmd_lower or "uvicorn" in cmd_lower or "gunicorn" in cmd_lower:
                kind = "python_web" if (item.is_primary_web or "uvicorn" in cmd_lower or "gunicorn" in cmd_lower) else "python_worker"
                caps.has_python = True

            merged_env = {**cfg.env, **item.env}
            services.append(
                ServiceSpec(
                    name=name,
                    cmd=item.cmd,
                    cwd=_normalize_container_cwd(item.cwd),
                    build_cmd=item.build_cmd or top_build_cmd,
                    port=item.port or (cfg.port if item.is_primary_web else None),
                    secondary_ports=item.secondary_ports,
                    priority=item.priority,
                    is_primary_web=item.is_primary_web,
                    requires_broker=item.requires_broker,
                    kind=kind,
                    env=merged_env,
                )
            )
    else:
        # v2 config without explicit `services`: infer stack inside scan_dir and apply build/start overrides
        base_stack = detect_stack(
            scan_dir,
            allow_native_dockerfile=allow_native_dockerfile,
            default_preview_mode=default_preview_mode,
            _ignore_branchbox_yml=True,
        )
        services = list(base_stack.services)
        if norm_subdir != ".":
            services = [
                s.model_copy(update={"cwd": _normalize_container_cwd(norm_subdir if s.cwd == "/app" else f"{norm_subdir}/{s.cwd.removeprefix('/app/')}")})
                for s in services
            ]
        if top_start_cmd or top_build_cmd or cfg.port:
            services = _apply_primary_command_override(
                services,
                start_cmd=top_start_cmd,
                build_cmd=top_build_cmd,
                port=cfg.port,
                cwd=_normalize_container_cwd(norm_subdir),
            )

    has_yml_cmd_override = bool(cfg.services or top_start_cmd or top_build_cmd or df_rel)
    yml_preview_mode: PreviewMode | None = cfg.preview_mode
    if yml_preview_mode is None and has_yml_cmd_override:
        yml_preview_mode = "production"

    if caps.has_mosquitto and not any(s.kind == "broker" for s in services):
        broker_name = _sanitize_service_name("mosquitto", seen_names)
        services.append(
            ServiceSpec(
                name=broker_name,
                cmd="/usr/sbin/mosquitto -c /etc/mosquitto/branchbox.conf",
                cwd="/app",
                port=1883,
                secondary_ports=[9001],
                priority=10,
                kind="broker",
            )
        )

    eff_hc = cfg.healthcheck or next((s.healthcheck for s in cfg.services if s.healthcheck), None)
    return _finalize_stack(
        repo_dir=scan_dir,
        source="branchbox_yml",
        services=services,
        caps=caps,
        forced_profile=forced_profile,
        forced_preview_mode=yml_preview_mode,
        default_preview_mode=default_preview_mode,
        root_subdir=norm_subdir,
        apt_pkgs=apt_pkgs,
        setup_cmd=setup_cmd,
        migrate_cmd=cfg.migrate_cmd,
        seed_cmd=cfg.seed_cmd,
        declared_backing_services=declared_backing,
        healthcheck=eff_hc,
        startup_timeout_seconds=cfg.startup_timeout_seconds,
        loopback_forwarder=cfg.loopback_forwarder,
    )


def _resolve_python_wrapper_target(cmd: str, repo_dir: Path) -> str:
    """Resolve a thin sys.path wrapper that otherwise imports its own module.

    Only handle an explicit, literal sibling directory and a matching app
    definition. Never import repository code during detection.
    """
    if not re.search(r"\b(?:gunicorn|uvicorn)\b", cmd):
        return cmd
    target = re.search(r"(?<![\w./])([A-Za-z_]\w*):([A-Za-z_]\w*)(?![\w.(])", cmd)
    if target is None:
        return cmd
    module, app_name = target.groups()
    try:
        tree = ast.parse(_read_text_safe(repo_dir / f"{module}.py"))
    except (SyntaxError, ValueError):
        return cmd
    if not any(isinstance(n, ast.ImportFrom) and n.level == 0 and n.module == module
               and any(a.name == app_name for a in n.names) for n in tree.body):
        return cmd
    directories = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if not isinstance(node, ast.Expr):
            return cmd
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        call = node.value
        if not (isinstance(call, ast.Call) and ast.unparse(call.func) == "sys.path.insert"
                and len(call.args) == 2 and not call.keywords
                and isinstance(call.args[0], ast.Constant) and call.args[0].value == 0):
            return cmd
        join = call.args[1]
        if not (isinstance(join, ast.Call) and ast.unparse(join.func) == "os.path.join"
                and len(join.args) == 2 and not join.keywords
                and ast.unparse(join.args[0]) == "os.path.dirname(__file__)"
                and isinstance(join.args[1], ast.Constant) and isinstance(join.args[1].value, str)):
            return cmd
        directory = join.args[1].value
        if not directory.isidentifier():
            return cmd
        directories.append(directory)
    if len(directories) != 1:
        return cmd
    candidate = repo_dir / directories[0] / f"{module}.py"
    if not candidate.resolve().is_relative_to(repo_dir.resolve()):
        return cmd
    try:
        nested = ast.parse(_read_text_safe(candidate))
    except (SyntaxError, ValueError):
        return cmd
    if not any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == app_name for t in n.targets)
               and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
               and n.value.func.id in {"Flask", "Quart", "FastAPI", "Starlette"} for n in nested.body):
        return cmd
    replacement = f"{directories[0]}.{module}:{app_name}"
    return cmd[:target.start()] + replacement + cmd[target.end():]


def _detect_from_procfile(
    procfile_path: Path,
    repo_dir: Path,
    files: list[Path],
) -> DetectedStack | None:
    lines = _read_text_safe(procfile_path).splitlines()
    entries: list[tuple[str, str]] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = PROCFILE_LINE_RE.match(line)
        if match:
            entries.append((match.group(1), match.group(2).strip()))

    if not entries:
        return None

    caps = _scan_repo_capabilities(repo_dir, files)

    seen_names: set[str] = set()
    services: list[ServiceSpec] = []

    for raw_name, cmd in entries:
        cmd = _resolve_python_wrapper_target(cmd, repo_dir)
        name = _sanitize_service_name(raw_name, seen_names)
        lower_name = name.lower()
        lower_cmd = cmd.lower()

        if "mosquitto" in lower_cmd or lower_name in {"mosquitto", "broker", "mqtt"}:
            caps.has_mosquitto = True
            services.append(
                ServiceSpec(
                    name=name,
                    cmd=cmd,
                    cwd="/app",
                    port=1883,
                    secondary_ports=[9001],
                    priority=10,
                    kind="broker",
                )
            )
        elif lower_name == "web" or any(tok in lower_cmd for tok in ("next ", "vite ", "node ", "npm ", "pnpm ", "uvicorn", "gunicorn")):
            is_node = any(tok in lower_cmd for tok in ("next", "vite", "node", "npm", "pnpm"))
            if is_node:
                caps.has_node = True
            else:
                caps.has_python = True
            services.append(
                ServiceSpec(
                    name=name,
                    cmd=cmd,
                    cwd=_normalize_container_cwd(caps.node_workdir if is_node else "."),
                    port=3000,
                    priority=40,
                    is_primary_web=True,
                    kind="node_web" if is_node else "python_web",
                )
            )
        elif any(tok in lower_name for tok in ("sim", "ecu")) and "/bin/" in lower_cmd:
            caps.has_c = True
            services.append(
                ServiceSpec(
                    name=name,
                    cmd=cmd,
                    cwd="/app",
                    priority=20,
                    kind="c_binary",
                )
            )
        else:
            caps.has_python = True
            services.append(
                ServiceSpec(
                    name=name,
                    cmd=cmd,
                    cwd="/app",
                    priority=30,
                    kind="python_worker",
                )
            )

    if caps.has_mosquitto and not any(s.kind == "broker" for s in services):
        broker_name = _sanitize_service_name("mosquitto", seen_names)
        services.append(
            ServiceSpec(
                name=broker_name,
                cmd="/usr/sbin/mosquitto -c /etc/mosquitto/branchbox.conf",
                cwd="/app",
                port=1883,
                secondary_ports=[9001],
                priority=10,
                kind="broker",
            )
        )

    return _finalize_stack(
        repo_dir=repo_dir,
        source="procfile",
        services=services,
        caps=caps,
    )


def _detect_go_service(
    repo_dir: Path,
    files: list[Path],
    seen_names: set[str],
) -> ServiceSpec | None:
    candidates: list[tuple[int, int, Path, str]] = []
    for f in files:
        if f.suffix != ".go" or f.name.endswith("_test.go"):
            continue
        rel = f.relative_to(repo_dir)
        if any(part.lower() in SKIP_PYTHON_DIRS for part in rel.parts[:-1]):
            continue
        txt = _read_text_safe(f)
        if not re.search(r"^\s*package\s+main\b", txt, re.M):
            continue
        if not re.search(r"\bfunc\s+main\s*\(", txt):
            continue

        rel_dir = rel.parent
        if rel_dir == Path("."):
            rank = 0
        elif rel_dir.parts[0] == "cmd":
            rank = 1 if rel_dir.name in {"server", "app", "api", "web"} else 2
        else:
            rank = 3
        candidates.append((rank, len(rel.parts), f, txt))

    if not candidates:
        return None

    candidates.sort(key=lambda item: (item[0], item[1], item[2].as_posix()))
    _, _, main_file, go_txt = candidates[0]
    rel_dir = main_file.relative_to(repo_dir).parent
    pkg_target = "." if rel_dir == Path(".") else f"./{rel_dir.as_posix()}"
    build_cmd = f"go build -o /usr/local/bin/bb-go-app {pkg_target}"

    uses_port_flag = bool(re.search(r'flag\.\w+\(\s*"port"', go_txt))
    cmd = "/usr/local/bin/bb-go-app -port ${PORT:-3000}" if uses_port_flag else "/usr/local/bin/bb-go-app"

    is_web = any(
        tok in go_txt
        for tok in ("http.ListenAndServe", "http.Server", "net/http", "gin.", "fiber.", "echo.", "chi.")
    )
    raw_name = "server" if rel_dir == Path(".") else rel_dir.name
    svc_name = _sanitize_service_name(raw_name, seen_names)
    return ServiceSpec(
        name=svc_name,
        cmd=cmd,
        cwd="/app",
        build_cmd=build_cmd,
        port=3000 if is_web else None,
        priority=35 if is_web else 30,
        is_primary_web=is_web,
        kind="go_web" if is_web else "custom",
        env={"PORT": "3000", "HOST": "0.0.0.0"},
    )


def _detect_rust_service(
    repo_dir: Path,
    files: list[Path],
    caps: _RepoCapabilities,
    seen_names: set[str],
) -> ServiceSpec | None:
    if not caps.has_rust:
        return None
    has_main_rs = any(
        f.suffix == ".rs" and (f.name == "main.rs" or "bin" in f.relative_to(repo_dir).parts)
        for f in files
    )
    if not has_main_rs and not caps.rust_has_bin:
        return None
    # Library / WASM / desktop helper crates alongside a Node/Python web app are not web servers
    if (caps.has_node or caps.has_python) and not caps.rust_is_web:
        return None
    bin_name = _sanitize_service_name(caps.rust_bin_name or "app", seen_names)
    is_web = caps.rust_is_web or not (caps.has_node or caps.has_python)
    return ServiceSpec(
        name=bin_name,
        cmd="/usr/local/bin/bb-rust-app",
        cwd=_normalize_container_cwd(caps.rust_workdir),
        build_cmd="cargo build --release",
        port=3000 if is_web else None,
        priority=35,
        is_primary_web=is_web,
        kind="rust_web",
        env={
            "PORT": "3000",
            "HOST": "0.0.0.0",
            "BIND": "0.0.0.0:3000",
            "ROCKET_ADDRESS": "0.0.0.0",
            "ROCKET_PORT": "3000",
            "RUST_LOG": "info",
        },
    )


def _should_prefer_polyglot_over_dockerfile(
    df_path: Path,
    caps: _RepoCapabilities,
) -> bool:
    """Return True when a root Dockerfile covers only one service in a multi-service/polyglot repo."""
    raw = _read_text_safe(df_path).lower()
    manages_multi = any(
        tok in raw
        for tok in ("supervisord", "supervisorctl", "s6-overlay", "foreman", "honcho", "pm2-runtime")
    )
    if manages_multi:
        return False

    has_node_in_df = any(tok in raw for tok in ("node", "npm ", "pnpm ", "yarn ", "bun "))
    has_py_backend = caps.has_python or caps.has_c or caps.has_mosquitto or caps.has_go or caps.has_rust

    # Compose file defines 2+ runnable services (or app + broker), while root Dockerfile isn't multi-process
    if caps.has_compose_file and (
        caps.compose_app_services_count >= 2
        or (caps.compose_services_count >= 2 and caps.has_mosquitto)
    ):
        return True

    # Separate Node frontend + non-Node backend where root Dockerfile omits Node entirely
    if caps.has_node and has_py_backend and not has_node_in_df:
        return True

    return False


def _detect_from_dockerfile(
    dockerfile_path: Path,
    repo_dir: Path,
    files: list[Path],
    caps: _RepoCapabilities | None = None,
    *,
    relative_name: str | None = None,
) -> DetectedStack:
    caps = caps or _scan_repo_capabilities(repo_dir, files)
    raw = _read_text_safe(dockerfile_path)
    exposed_ports: list[int] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = re.match(r"^EXPOSE\s+(.+)$", stripped, re.IGNORECASE)
        if not m:
            continue
        for token in m.group(1).split():
            cleaned = token.split("/", 1)[0].strip()
            if cleaned in {"$PORT", "${PORT}"}:
                port_val = 3000
            elif cleaned.isdigit():
                port_val = int(cleaned)
            else:
                continue
            if 1 <= port_val <= 65535 and port_val not in exposed_ports:
                exposed_ports.append(port_val)

    primary_port = exposed_ports[0] if exposed_ports else 3000
    svc = ServiceSpec(
        name="app",
        cmd="native-dockerfile-entrypoint",
        cwd="/app",
        port=primary_port,
        priority=40,
        is_primary_web=True,
        kind="custom",
    )
    return _finalize_stack(
        repo_dir=repo_dir,
        source="dockerfile",
        services=[svc],
        caps=caps,
        forced_mode="native_dockerfile",
        dockerfile_path=relative_name or dockerfile_path.name,
        dockerfile_exposed_ports=exposed_ports,
    )


def _detect_static_html(
    repo_dir: Path,
    files: list[Path],
    caps: _RepoCapabilities | None = None,
) -> DetectedStack | None:
    caps = caps or _scan_repo_capabilities(repo_dir, files)
    if (
        caps.has_node
        or caps.has_python
        or caps.has_python_manifest
        or caps.has_go
        or caps.has_rust
        or caps.has_c
        or caps.has_ruby
        or caps.has_php
        or caps.has_java
        or caps.has_dotnet
        or caps.has_elixir
        or caps.has_deno
        or caps.has_bun
        or caps.has_scala
        or caps.has_dart
    ):
        return None
    if (repo_dir / "Procfile").is_file():
        return None

    static_root: str | None = None
    for candidate in (".", "public", "dist", "build", "out", "docs", "www", "web"):
        target = repo_dir / candidate / "index.html" if candidate != "." else repo_dir / "index.html"
        if target.is_file():
            static_root = candidate
            break

    if static_root is None:
        return None

    svc = ServiceSpec(
        name="nginx",
        cmd="nginx -g 'daemon off;'",
        cwd="/app",
        port=3000,
        priority=40,
        is_primary_web=True,
        kind="static_web",
    )
    return _finalize_stack(
        repo_dir=repo_dir,
        source="static_html",
        services=[svc],
        caps=caps,
        forced_mode="static_html",
        static_root=static_root,
    )


def _collect_package_jsons(files: list[Path]) -> list[tuple[Path, dict]]:
    package_jsons: list[tuple[Path, dict]] = []
    for f in files:
        if f.name == "package.json":
            try:
                data = json.loads(_read_text_safe(f) or "{}")
                if isinstance(data, dict):
                    package_jsons.append((f, data))
            except json.JSONDecodeError:
                pass
    return package_jsons


def _detect_primary_node_service(
    repo_dir: Path,
    files: list[Path],
    caps: _RepoCapabilities,
    seen_names: set[str],
    package_jsons: list[tuple[Path, dict]] | None = None,
) -> ServiceSpec | None:
    """Detect the primary Node.js / Vite / Next.js web service across repo package manifests."""
    package_jsons = _collect_package_jsons(files) if package_jsons is None else package_jsons

    selected_pkg = _select_primary_package_json(repo_dir, package_jsons)
    if selected_pkg is None:
        return None

    caps.has_node = True
    _pkg_path, pkg_data = selected_pkg
    deps = {**(pkg_data.get("dependencies") or {}), **(pkg_data.get("devDependencies") or {})}
    scripts = pkg_data.get("scripts") or {}
    cwd = _normalize_container_cwd(caps.node_workdir)

    if caps.node_pm == "pnpm":
        exec_prefix = "pnpm exec "
    elif caps.node_pm == "yarn":
        exec_prefix = "yarn "
    else:
        exec_prefix = "npx --no-install "

    start_script = str(scripts.get("start") or "").strip().lower()
    bin_path = 'PATH="./node_modules/.bin:../node_modules/.bin:../../node_modules/.bin:$PATH"; '

    if "next" in deps and (not start_script or "next" in start_script):
        if caps.next_config_text and re.search(r"""output\s*:\s*["']export["']""", caps.next_config_text):
            caps.node_spa_output_dir = "out"
        next_bin = (
            f"{bin_path}"
            'NEXT_CMD=$(command -v next || true); '
            'NEXT_DEV_FLAGS=""; '
            'if ( [ -L node_modules ] || [ -L ../node_modules ] || [ -L ../../node_modules ] ) && [ -n "$NEXT_CMD" ] && '
            '"$NEXT_CMD" dev --help 2>&1 | grep -q -- "--webpack"; then '
            'NEXT_DEV_FLAGS="--webpack"; fi; '
        )
        cmd = (
            f"{next_bin}"
            'if [ "${BRANCHBOX_PREVIEW_MODE:-}" != "fast" ] && [ -f .next/BUILD_ID ]; then '
            'if [ -n "$NEXT_CMD" ]; then NODE_ENV=production "$NEXT_CMD" start -H 0.0.0.0 -p ${PORT:-3000}; '
            f"else NODE_ENV=production {exec_prefix}next start -H 0.0.0.0 -p ${{PORT:-3000}}; fi; "
            "else "
            'if [ -n "$NEXT_CMD" ]; then NODE_ENV=development "$NEXT_CMD" dev $NEXT_DEV_FLAGS -H 0.0.0.0 -p ${PORT:-3000}; '
            f"else NODE_ENV=development {exec_prefix}next dev $NEXT_DEV_FLAGS -H 0.0.0.0 -p ${{PORT:-3000}}; fi; "
            "fi"
        )
        node_env: dict[str, str] = {
            "PORT": "3000",
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
        }
    elif "vite" in deps and (not start_script or "vite" in start_script):
        if not any(ssr in deps for ssr in ("express", "fastify", "hono", "koa", "@nestjs/core")):
            build_script_str = str(scripts.get("build") or "")
            caps.node_spa_output_dir = "build" if "--outDir build" in build_script_str else "dist"
        cmd = (
            f"{bin_path}"
            'VITE_CMD=$(command -v vite || true); '
            'if [ "${BRANCHBOX_PREVIEW_MODE:-}" != "fast" ] && [ -d dist ]; then '
            'if [ -n "$VITE_CMD" ]; then NODE_ENV=production "$VITE_CMD" preview --host 0.0.0.0 --port ${PORT:-3000}; '
            f'else NODE_ENV=production {exec_prefix}vite preview --host 0.0.0.0 --port ${{PORT:-3000}}; fi; '
            'elif [ "${BRANCHBOX_PREVIEW_MODE:-}" != "fast" ] && [ -d build ]; then '
            'if [ -n "$VITE_CMD" ]; then NODE_ENV=production "$VITE_CMD" preview --outDir build --host 0.0.0.0 --port ${PORT:-3000}; '
            f'else NODE_ENV=production {exec_prefix}vite preview --outDir build --host 0.0.0.0 --port ${{PORT:-3000}}; fi; '
            'else '
            'if [ -n "$VITE_CMD" ]; then NODE_ENV=development "$VITE_CMD" --host 0.0.0.0 --port ${PORT:-3000}; '
            f'else NODE_ENV=development {exec_prefix}vite --host 0.0.0.0 --port ${{PORT:-3000}}; fi; '
            'fi'
        )
        node_env = {
            "PORT": "3000",
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
        }
    elif "@sveltejs/kit" in deps and (not start_script or "vite" in start_script or "svelte" in start_script):
        cmd = (
            f"{bin_path}"
            'VITE_CMD=$(command -v vite || true); '
            'if [ "${BRANCHBOX_PREVIEW_MODE:-}" != "fast" ] && { [ -d build ] || [ -d .svelte-kit/output ]; }; then '
            'if [ -n "$VITE_CMD" ]; then NODE_ENV=production "$VITE_CMD" preview --host 0.0.0.0 --port ${PORT:-3000}; '
            f'else NODE_ENV=production {exec_prefix}vite preview --host 0.0.0.0 --port ${{PORT:-3000}}; fi; '
            'else '
            'if [ -n "$VITE_CMD" ]; then NODE_ENV=development "$VITE_CMD" dev --host 0.0.0.0 --port ${PORT:-3000}; '
            f'else NODE_ENV=development {exec_prefix}vite dev --host 0.0.0.0 --port ${{PORT:-3000}}; fi; '
            'fi'
        )
        node_env = {
            "PORT": "3000",
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
        }
    elif "nuxt" in deps and (not start_script or "nuxt" in start_script):
        cmd = (
            f"{bin_path}"
            'NUXT_CMD=$(command -v nuxt || true); '
            'if [ "${BRANCHBOX_PREVIEW_MODE:-}" != "fast" ] && [ -f .output/server/index.mjs ]; then '
            'NODE_ENV=production node .output/server/index.mjs; '
            'else '
            'if [ -n "$NUXT_CMD" ]; then NODE_ENV=development "$NUXT_CMD" dev --host 0.0.0.0 --port ${PORT:-3000}; '
            f'else NODE_ENV=development {exec_prefix}nuxt dev --host 0.0.0.0 --port ${{PORT:-3000}}; fi; '
            'fi'
        )
        node_env = {
            "PORT": "3000",
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
        }
    elif "astro" in deps and (not start_script or "astro" in start_script):
        ssr_adapters = ("@astrojs/node", "@astrojs/vercel", "@astrojs/cloudflare", "@astrojs/netlify")
        if not any(ad in deps for ad in ssr_adapters):
            caps.node_spa_output_dir = "dist"
        cmd = (
            f"{bin_path}"
            'ASTRO_CMD=$(command -v astro || true); '
            'if [ "${BRANCHBOX_PREVIEW_MODE:-}" != "fast" ] && [ -d dist ]; then '
            'if [ -n "$ASTRO_CMD" ]; then NODE_ENV=production "$ASTRO_CMD" preview --host 0.0.0.0 --port ${PORT:-3000}; '
            f'else NODE_ENV=production {exec_prefix}astro preview --host 0.0.0.0 --port ${{PORT:-3000}}; fi; '
            'else '
            'if [ -n "$ASTRO_CMD" ]; then NODE_ENV=development "$ASTRO_CMD" dev --host 0.0.0.0 --port ${PORT:-3000}; '
            f'else NODE_ENV=development {exec_prefix}astro dev --host 0.0.0.0 --port ${{PORT:-3000}}; fi; '
            'fi'
        )
        node_env = {
            "PORT": "3000",
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
        }
    elif "react-scripts" in deps:
        caps.node_spa_output_dir = "build"
        cmd = f"{bin_path}BROWSER=none HOST=0.0.0.0 PORT=${{PORT:-3000}} {exec_prefix}react-scripts start"
        node_env = {
            "PORT": "3000",
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
            "BROWSER": "none",
        }
    elif "start" in scripts:
        if caps.node_pm == "pnpm":
            cmd = "pnpm start"
        elif caps.node_pm == "yarn":
            cmd = "yarn start"
        else:
            cmd = "npm start"
        node_env = {
            "PORT": "3000",
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
            "NODE_ENV": "production",
        }
    else:
        dev_script = str(scripts.get("dev") or "")
        main_entry = pkg_data.get("main") if isinstance(pkg_data.get("main"), str) else ""
        if "dev" not in scripts and main_entry.strip():
            cmd = f"node {main_entry.strip()}"
        else:
            uses_host_port_cli = "vite" in deps or "astro" in deps or "vite" in dev_script or "astro" in dev_script
            if caps.node_pm == "pnpm":
                cmd = "pnpm run dev -- --host 0.0.0.0 --port ${PORT:-3000}" if uses_host_port_cli else "pnpm run dev"
            elif caps.node_pm == "yarn":
                cmd = "yarn dev --host 0.0.0.0 --port ${PORT:-3000}" if uses_host_port_cli else "yarn dev"
            else:
                cmd = "npm run dev -- --host 0.0.0.0 --port ${PORT:-3000}" if uses_host_port_cli else "npm run dev"
        node_env = {
            "PORT": "3000",
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
        }

    svc_name = _sanitize_service_name("web", seen_names)
    return ServiceSpec(
        name=svc_name,
        cmd=cmd,
        cwd=cwd,
        port=3000,
        priority=40,
        is_primary_web=True,
        kind="node_web",
        env=node_env,
    )


def _detect_heuristic(
    repo_dir: Path,
    files: list[Path],
    caps: _RepoCapabilities | None = None,
    *,
    default_preview_mode: PreviewMode = "fast",
) -> DetectedStack:
    caps = caps or _scan_repo_capabilities(repo_dir, files)

    seen_names: set[str] = set()
    services: list[ServiceSpec] = []

    # 1. MQTT Broker (priority 10)
    if caps.has_mosquitto:
        services.append(
            ServiceSpec(
                name=_sanitize_service_name("mosquitto", seen_names),
                cmd="/usr/sbin/mosquitto -c /etc/mosquitto/branchbox.conf",
                cwd="/app",
                port=1883,
                secondary_ports=[9001],
                priority=10,
                kind="broker",
            )
        )

    # 2. C / C++ Binaries (priority 20)
    c_files = [f for f in files if f.suffix == ".c" and not any(p in SKIP_PYTHON_DIRS for p in f.relative_to(repo_dir).parts)]
    for c_path in c_files:
        txt = _read_text_safe(c_path)
        if not C_MAIN_RE.search(txt):
            continue
        caps.has_c = True
        rel_posix = c_path.relative_to(repo_dir).as_posix()
        bin_name = _sanitize_service_name(c_path.stem, seen_names)
        uses_paho = "MQTTClient.h" in txt
        uses_libmosq = "mosquitto.h" in txt
        flags = ["-lm"]
        if uses_paho:
            flags.append("-lpaho-mqtt3c")
        if uses_libmosq:
            flags.append("-lmosquitto")
        build_cmd = f"mkdir -p /app/bin && gcc -O2 {rel_posix} -o /app/bin/{bin_name} {' '.join(flags)}"
        services.append(
            ServiceSpec(
                name=bin_name,
                cmd=f"/app/bin/{bin_name}",
                cwd="/app",
                build_cmd=build_cmd,
                priority=20,
                requires_broker=uses_paho or uses_libmosq,
                kind="c_binary",
            )
        )

    # Fallback Makefile check if no standalone C main was found
    if not caps.has_c:
        makefiles = [
            f for f in files
            if f.name == "Makefile" and not any(p in SKIP_PYTHON_DIRS for p in f.relative_to(repo_dir).parts)
        ]
        for mk in makefiles:
            mk_txt = _read_text_safe(mk)
            if "gcc" in mk_txt or "cc" in mk_txt:
                rel_dir = mk.parent.relative_to(repo_dir)
                cwd = "/app" if rel_dir == Path(".") else f"/app/{rel_dir.as_posix()}"
                target_match = re.search(r"^([A-Za-z0-9_-]+)\s*:.*\.c", mk_txt, re.M)
                if target_match:
                    caps.has_c = True
                    target = target_match.group(1)
                    svc_name = _sanitize_service_name(target, seen_names)
                    services.append(
                        ServiceSpec(
                            name=svc_name,
                            cmd=f"./{target}",
                            cwd=cwd,
                            build_cmd="make",
                            priority=20,
                            kind="c_binary",
                        )
                    )

    # 2b. Go Services (go.mod)
    go_svc: ServiceSpec | None = None
    if caps.has_go:
        go_svc = _detect_go_service(repo_dir, files, seen_names)
        if go_svc is not None:
            services.append(go_svc)

    # 2c. Rust Services (Cargo.toml)
    rust_svc: ServiceSpec | None = None
    if caps.has_rust:
        rust_svc = _detect_rust_service(repo_dir, files, caps, seen_names)
        if rust_svc is not None:
            services.append(rust_svc)

    # 3. Python Workers & Services (priority 30 / 35)
    py_candidates: list[tuple[Path, str, set[str], bool]] = []
    for f in files:
        if f.suffix != ".py":
            continue
        rel = f.relative_to(repo_dir)
        if any(part.lower() in SKIP_PYTHON_DIRS for part in rel.parts[:-1]):
            continue
        if f.name.startswith(SKIP_PYTHON_PREFIXES) or f.name.endswith(SKIP_PYTHON_SUFFIXES):
            continue

        txt = _read_text_safe(f)
        has_main = "__main__" in txt
        is_streamlit = "streamlit" in txt and ("st." in txt or caps.has_streamlit)
        is_gradio = "gradio" in txt and (".launch(" in txt or caps.has_gradio)
        is_django = f.name == "manage.py" and ("django" in txt.lower() or caps.has_django)
        is_wsgi_asgi = (
            f.name == "wsgi.py"
            and (caps.has_flask or caps.has_django or "gunicorn" in caps.python_deps or "application" in txt or "app" in txt)
        ) or (
            f.name == "asgi.py"
            and (caps.has_fastapi or "uvicorn" in caps.python_deps or "application" in txt or "app" in txt)
        )
        is_web_app = is_streamlit or is_gradio or is_django or is_wsgi_asgi or any(
            fw in txt
            for fw in (
                "FastAPI(",
                "Starlette(",
                "Litestar(",
                "Flask(",
                "Quart(",
                "Sanic(",
                "Bottle(",
                "Dash(",
                "tornado.web",
                "aiohttp.web",
                "nicegui",
                "uvicorn.run(",
                "app.run(",
                "ThreadingHTTPServer",
                "HTTPServer",
            )
        )
        is_long_running = any(
            sig in txt
            for sig in (
                "loop_forever",
                "while True",
                "while 1",
                "serve_forever",
                "websockets.serve",
                "uvicorn.run",
                "app.run",
                "signal.pause",
                "HTTPServer",
                "asyncio.run",
                ".launch(",
                "ui.run(",
                "web.run_app(",
                "IOLoop",
                "execute_from_command_line",
                "bot.run(",
                "client.run(",
                "run_polling(",
                "start_polling(",
                "Celery(",
            )
        )
        known_daemon_name = f.stem in {
            "physics_engine",
            "inference",
            "mission_sim",
            "app",
            "main",
            "server",
            "worker",
            "bot",
            "api",
            "wsgi",
            "asgi",
            "manage",
            "streamlit_app",
            "run",
        }

        if (has_main and (is_long_running or is_web_app or known_daemon_name)) or (
            is_web_app
            and (
                f.stem in {"app", "main", "server", "api", "wsgi", "asgi", "index", "streamlit_app", "manage", "run"}
                or "FastAPI(" in txt
                or "Starlette(" in txt
                or "Litestar(" in txt
                or "Flask(" in txt
                or "Quart(" in txt
                or is_streamlit
                or is_gradio
            )
        ):
            imports = _extract_python_imported_stems(txt)
            py_candidates.append((f, txt, imports, is_web_app))

    # Deduplicate Python helper modules already imported by another selected entrypoint
    all_imported_stems: set[str] = set()
    for _, _, imports, _ in py_candidates:
        all_imported_stems.update(imports)

    # Only filter a candidate out if another candidate imports it AND the candidate isn't a standalone simulator
    has_root_py_candidate = any(f.parent == repo_dir for f, _txt, _imports, _web in py_candidates)
    filtered_py: list[tuple[Path, str, bool]] = []
    for f, txt, _imports, is_web_app in py_candidates:
        rel_parts = f.relative_to(repo_dir).parts
        if f.stem in all_imported_stems and len(py_candidates) > 1:
            # e.g. api_server.py imported by inference.py
            continue
        if (
            has_root_py_candidate
            and is_web_app
            and len(rel_parts) > 1
            and any(
                part.lower() in {"utils", "helpers", "components", "lib", "pages", "styles", "themes"}
                for part in rel_parts[:-1]
            )
        ):
            continue
        filtered_py.append((f, txt, is_web_app))

    if not filtered_py and py_candidates:
        f, txt, _, is_web_app = py_candidates[0]
        filtered_py.append((f, txt, is_web_app))

    if (
        (go_svc is not None and go_svc.is_primary_web)
        or (rust_svc is not None and rust_svc.is_primary_web)
    ) and not caps.has_mosquitto and not caps.has_c and not caps.has_ml:
        filtered_py = [item for item in filtered_py if not item[2]]

    used_py_ports: set[int] = {s.port for s in services if s.port}

    def _alloc_py_web_port(preferred: int | None) -> int:
        if preferred is not None and preferred not in used_py_ports:
            used_py_ports.add(preferred)
            return preferred
        for cand in (3000, 8000, 8001, 8080, 8501, 5000, 5001, 8081):
            if cand not in used_py_ports:
                used_py_ports.add(cand)
                return cand
        fallback = max(used_py_ports, default=8500) + 1
        used_py_ports.add(fallback)
        return fallback

    for f, txt, is_web_app in filtered_py:
        caps.has_python = True
        rel = f.relative_to(repo_dir)
        rel_posix = rel.as_posix()
        rel_dir_posix = rel.parent.as_posix() if rel.parent != Path(".") else "."
        manifest_dir: str | None = None
        if rel_dir_posix != "." and rel_dir_posix in caps.pyproject_dirs:
            manifest_dir = rel_dir_posix
        else:
            for parent in rel.parents:
                if parent != Path(".") and parent.as_posix() in caps.pyproject_dirs:
                    manifest_dir = parent.as_posix()
                    break
        if manifest_dir is not None:
            svc_cwd = f"/app/{manifest_dir}"
            exec_target = rel.relative_to(manifest_dir).as_posix()
        else:
            svc_cwd = "/app"
            exec_target = rel_posix

        svc_name = _sanitize_service_name(f.stem, seen_names)
        port, sec_ports = _extract_python_ports(txt)

        is_streamlit = "streamlit" in txt and ("st." in txt or caps.has_streamlit)
        is_gradio = "gradio" in txt and (".launch(" in txt or caps.has_gradio)
        is_django = f.name == "manage.py" and ("django" in txt.lower() or caps.has_django)

        if is_django:
            port = _alloc_py_web_port(port)
            cmd = (
                f"python3 -u {exec_target} migrate --noinput && "
                f"python3 -u {exec_target} runserver 0.0.0.0:${{PORT:-{port}}}"
            )
        elif is_streamlit:
            port = _alloc_py_web_port(port)
            cmd = (
                f"streamlit run {exec_target} --server.address 0.0.0.0 "
                f"--server.port ${{PORT:-{port}}} --server.headless true "
                f"--server.enableCORS false --server.enableXsrfProtection false "
                f"--browser.gatherUsageStats false"
            )
        elif "__main__" in txt:
            cmd = f"python3 -u {exec_target}"
        elif any(tok in txt for tok in ("FastAPI(", "Starlette(", "Litestar(")):
            mod = exec_target[:-3].replace("/", ".")
            app_m = re.search(
                r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:FastAPI|Starlette|Litestar)\(",
                txt,
                re.M,
            )
            var_name = app_m.group(1) if app_m else "app"
            port = _alloc_py_web_port(port)
            cmd = f"uvicorn {mod}:{var_name} --host 0.0.0.0 --port ${{PORT:-{port}}}"
        elif "Flask(" in txt or "Quart(" in txt:
            mod = exec_target[:-3].replace("/", ".")
            app_m = re.search(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:Flask|Quart)\(", txt, re.M)
            var_name = app_m.group(1) if app_m else "app"
            port = _alloc_py_web_port(port)
            if "Quart(" in txt and "uvicorn" in caps.python_deps:
                cmd = f"uvicorn {mod}:{var_name} --host 0.0.0.0 --port ${{PORT:-{port}}}"
            elif "gunicorn" in caps.python_deps:
                cmd = f"gunicorn -w 2 -b 0.0.0.0:${{PORT:-{port}}} {mod}:{var_name}"
            else:
                cmd = f"flask --app {mod}:{var_name} run --host 0.0.0.0 --port ${{PORT:-{port}}}"
        elif f.name == "asgi.py" or ("uvicorn" in caps.python_deps and f.name in {"app.py", "main.py"}):
            mod = exec_target[:-3].replace("/", ".")
            app_m = re.search(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=", txt, re.M)
            var_name = app_m.group(1) if app_m and app_m.group(1) in {"app", "application"} else "app"
            port = _alloc_py_web_port(port)
            cmd = f"uvicorn {mod}:{var_name} --host 0.0.0.0 --port ${{PORT:-{port}}}"
        elif f.name == "wsgi.py" or (
            "gunicorn" in caps.python_deps and f.name in {"app.py", "main.py", "wsgi.py"}
        ):
            mod = exec_target[:-3].replace("/", ".")
            app_m = re.search(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=", txt, re.M)
            var_name = (
                app_m.group(1)
                if app_m and app_m.group(1) in {"app", "application"}
                else ("application" if "application" in txt else "app")
            )
            port = _alloc_py_web_port(port)
            cmd = f"gunicorn -w 2 -b 0.0.0.0:${{PORT:-{port}}} {mod}:{var_name}"
        else:
            cmd = f"python3 -u {exec_target}"
            if port is not None:
                used_py_ports.add(port)

        priority = 35 if (is_web_app and "paho.mqtt" not in txt and "websockets.serve" not in txt) else 30
        kind: ServiceKind = "python_web" if priority == 35 else "python_worker"
        env = {
            "PYTHONUNBUFFERED": "1",
            "MQTT_HOST": "127.0.0.1",
            "MQTT_PORT": "1883",
            "HOST": "0.0.0.0",
            "FLASK_RUN_HOST": "0.0.0.0",
            "STREAMLIT_SERVER_ADDRESS": "0.0.0.0",
            "STREAMLIT_SERVER_ENABLE_CORS": "false",
            "STREAMLIT_SERVER_ENABLE_XSRF_PROTECTION": "false",
            "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "false",
            "GRADIO_SERVER_NAME": "0.0.0.0",
            "GRADIO_SERVER_PORT": str(port or 3000),
            "UAV_TWIN_WS_HOST": "0.0.0.0",
        }
        if port is not None:
            env["PORT"] = str(port)
        services.append(
            ServiceSpec(
                name=svc_name,
                cmd=cmd,
                cwd=svc_cwd,
                port=port,
                secondary_ports=sec_ports,
                priority=priority,
                requires_broker=("paho.mqtt" in txt),
                kind=kind,
                env=env,
            )
        )

    if not filtered_py and caps.has_pyproject and caps.pyproject_scripts and not caps.has_go and not caps.has_rust:
        script_name = next(iter(caps.pyproject_scripts.keys()))
        svc_name = _sanitize_service_name(script_name, seen_names)
        services.append(
            ServiceSpec(
                name=svc_name,
                cmd=script_name,
                cwd="/app",
                port=3000,
                priority=35,
                is_primary_web=True,
                kind="python_web",
                env={
                    "PYTHONUNBUFFERED": "1",
                    "HOST": "0.0.0.0",
                    "PORT": "3000",
                    "BIND": "0.0.0.0:3000",
                },
            )
        )

    # 4. Node.js / Frontend Web UI (priority 40)
    package_jsons = _collect_package_jsons(files)
    node_svc = _detect_primary_node_service(repo_dir, files, caps, seen_names, package_jsons=package_jsons)
    if node_svc is not None:
        services.append(node_svc)

    # 4b. Polyglot C3 Ecosystems (Ruby/Rails, PHP/Laravel, Java/Spring, .NET, Elixir, Deno, Bun, Scala, Dart)
    if not services:
        if caps.has_deno:
            deno_cmd = "deno task start"
            for dj in ("deno.json", "deno.jsonc"):
                p = repo_dir / dj
                if p.is_file() and '"start"' not in _read_text_safe(p):
                    for entry in ("main.ts", "server.ts", "app.ts", "mod.ts", "index.ts"):
                        if (repo_dir / entry).is_file():
                            deno_cmd = f"deno run --allow-net --allow-env --allow-read {entry}"
                            break
            services.append(
                ServiceSpec(
                    name=_sanitize_service_name("deno", seen_names),
                    cmd=deno_cmd,
                    cwd="/app",
                    port=3000,
                    priority=40,
                    is_primary_web=True,
                    kind="custom",
                    env={"PORT": "3000", "HOST": "0.0.0.0"},
                )
            )
        elif caps.has_bun:
            bun_cmd = "bun run start"
            pkg_p = repo_dir / "package.json"
            if pkg_p.is_file() and '"start"' not in _read_text_safe(pkg_p):
                for entry in ("index.ts", "src/index.ts", "server.ts", "app.ts"):
                    if (repo_dir / entry).is_file():
                        bun_cmd = f"bun run {entry}"
                        break
            services.append(
                ServiceSpec(
                    name=_sanitize_service_name("bun", seen_names),
                    cmd=bun_cmd,
                    cwd="/app",
                    port=3000,
                    priority=40,
                    is_primary_web=True,
                    kind="custom",
                    env={"PORT": "3000", "HOST": "0.0.0.0"},
                )
            )
        elif caps.has_ruby:
            if (repo_dir / "bin" / "rails").is_file() or "rails" in _read_text_safe(repo_dir / "Gemfile").lower():
                rb_cmd = "bundle exec rails server -b 0.0.0.0 -p ${PORT:-3000}"
            elif (repo_dir / "config.ru").is_file():
                rb_cmd = "bundle exec rackup -o 0.0.0.0 -p ${PORT:-3000}"
            else:
                rb_cmd = "bundle exec ruby app.rb"
            services.append(
                ServiceSpec(
                    name=_sanitize_service_name("ruby", seen_names),
                    cmd=rb_cmd,
                    cwd="/app",
                    port=3000,
                    priority=40,
                    is_primary_web=True,
                    kind="custom",
                    env={"PORT": "3000", "HOST": "0.0.0.0", "RAILS_ENV": "development"},
                )
            )
        elif caps.has_php:
            if (repo_dir / "artisan").is_file():
                php_cmd = "php artisan serve --host=0.0.0.0 --port=${PORT:-3000}"
            elif (repo_dir / "public" / "index.php").is_file():
                php_cmd = "php -S 0.0.0.0:${PORT:-3000} -t public"
            else:
                php_cmd = "php -S 0.0.0.0:${PORT:-3000}"
            services.append(
                ServiceSpec(
                    name=_sanitize_service_name("php", seen_names),
                    cmd=php_cmd,
                    cwd="/app",
                    port=3000,
                    priority=40,
                    is_primary_web=True,
                    kind="custom",
                    env={"PORT": "3000"},
                )
            )
        elif caps.has_java:
            java_cmd = (
                "if [ -x ./mvnw ]; then ./mvnw spring-boot:run -Dspring-boot.run.arguments=--server.port=${PORT:-3000}; "
                "elif [ -x ./gradlew ]; then ./gradlew bootRun --args=--server.port=${PORT:-3000}; "
                "else java -Dserver.port=${PORT:-3000} -jar target/*.jar; fi"
            )
            services.append(
                ServiceSpec(
                    name=_sanitize_service_name("java", seen_names),
                    cmd=java_cmd,
                    cwd="/app",
                    port=3000,
                    priority=40,
                    is_primary_web=True,
                    kind="custom",
                    env={"PORT": "3000", "SERVER_PORT": "3000"},
                )
            )
        elif caps.has_dotnet:
            services.append(
                ServiceSpec(
                    name=_sanitize_service_name("dotnet", seen_names),
                    cmd="dotnet run --urls http://0.0.0.0:${PORT:-3000}",
                    cwd="/app",
                    port=3000,
                    priority=40,
                    is_primary_web=True,
                    kind="custom",
                    env={"PORT": "3000", "ASPNETCORE_URLS": "http://0.0.0.0:3000"},
                )
            )
        elif caps.has_elixir:
            ex_cmd = "mix phx.server" if "phoenix" in _read_text_safe(repo_dir / "mix.exs").lower() else "mix run --no-halt"
            services.append(
                ServiceSpec(
                    name=_sanitize_service_name("elixir", seen_names),
                    cmd=ex_cmd,
                    cwd="/app",
                    port=4000 if ex_cmd == "mix phx.server" else 3000,
                    priority=40,
                    is_primary_web=True,
                    kind="custom",
                    env={"PORT": "4000" if ex_cmd == "mix phx.server" else "3000", "PHX_HOST": "0.0.0.0"},
                )
            )
        elif caps.has_scala:
            services.append(
                ServiceSpec(
                    name=_sanitize_service_name("scala", seen_names),
                    cmd="sbt \"run -Dhttp.port=${PORT:-3000}\"",
                    cwd="/app",
                    port=3000,
                    priority=40,
                    is_primary_web=True,
                    kind="custom",
                    env={"PORT": "3000"},
                )
            )
        elif caps.has_dart:
            dart_cmd = "dart run bin/server.dart" if (repo_dir / "bin" / "server.dart").is_file() else "dart run"
            services.append(
                ServiceSpec(
                    name=_sanitize_service_name("dart", seen_names),
                    cmd=dart_cmd,
                    cwd="/app",
                    port=3000,
                    priority=40,
                    is_primary_web=True,
                    kind="custom",
                    env={"PORT": "3000", "HOST": "0.0.0.0"},
                )
            )

    # 5. Last-resort fallbacks when no explicit service matched
    if not services:
        # 5a. Package.json with "main" entrypoint even without "scripts"
        for pkg_path, pkg_data in package_jsons:
            main_entry = pkg_data.get("main")
            if isinstance(main_entry, str) and main_entry.strip():
                rel_dir = pkg_path.parent.relative_to(repo_dir)
                caps.has_node = True
                caps.node_workdir = "." if rel_dir == Path(".") else rel_dir.as_posix()
                caps.node_install_dir = caps.node_workdir
                services.append(
                    ServiceSpec(
                        name=_sanitize_service_name("web", seen_names),
                        cmd=f"node {main_entry.strip()}",
                        cwd=_normalize_container_cwd(caps.node_workdir),
                        port=3000,
                        priority=40,
                        is_primary_web=True,
                        kind="node_web",
                        env={"PORT": "3000", "HOST": "0.0.0.0", "HOSTNAME": "0.0.0.0"},
                    )
                )
                break

    if not services:
        # 5b. Embedded static index.html (e.g. docs/ or dist/ alongside unrelated scripts)
        for candidate in (".", "public", "dist", "build", "out", "docs", "www", "web"):
            target = repo_dir / candidate / "index.html" if candidate != "." else repo_dir / "index.html"
            if target.is_file():
                return _finalize_stack(
                    repo_dir=repo_dir,
                    source="static_html",
                    services=[
                        ServiceSpec(
                            name="nginx",
                            cmd="nginx -g 'daemon off;'",
                            cwd="/app",
                            port=3000,
                            priority=40,
                            is_primary_web=True,
                            kind="static_web",
                        )
                    ],
                    caps=caps,
                    forced_mode="static_html",
                    static_root=candidate,
                )

    return _finalize_stack(
        repo_dir=repo_dir,
        source="heuristic",
        services=services,
        caps=caps,
        default_preview_mode=default_preview_mode,
    )


def _apply_primary_command_override(
    services: list[ServiceSpec],
    *,
    start_cmd: str | None,
    build_cmd: str | None,
    port: int | None,
    cwd: str = "/app",
) -> list[ServiceSpec]:
    updated = [s.model_copy() for s in services]
    primary_idx = next((idx for idx, s in enumerate(updated) if s.is_primary_web), None)
    if primary_idx is None and updated:
        primary_idx = 0
    if primary_idx is None:
        updated.append(
            ServiceSpec(
                name="app",
                cmd=start_cmd or "sh -c 'sleep infinity'",
                cwd=cwd,
                build_cmd=build_cmd,
                port=port or 3000,
                priority=40,
                is_primary_web=True,
                kind="custom",
                env={"PORT": str(port or 3000), "HOST": "0.0.0.0"},
            )
        )
        return updated

    target = updated[primary_idx]
    patch: dict[str, object] = {"is_primary_web": True}
    if start_cmd:
        patch["cmd"] = start_cmd
    if build_cmd:
        patch["build_cmd"] = build_cmd
    if port:
        patch["port"] = port
        env = dict(target.env)
        env["PORT"] = str(port)
        patch["env"] = env
    updated[primary_idx] = target.model_copy(update=patch)
    return updated


def _apply_session_overrides(
    repo_dir: Path,
    stack: DetectedStack,
    overrides: SessionOverrides,
    *,
    root_subdir: str = ".",
) -> DetectedStack:
    services = [s.model_copy() for s in stack.services]
    mode = stack.mode
    source = stack.source
    dockerfile_path = stack.dockerfile_path
    primary_web_port = stack.primary_web_port

    if overrides.dockerfile_path:
        df_abs, df_rel = _resolve_contained_path(repo_dir, overrides.dockerfile_path, expect_file=True)
        df_stack = _detect_from_dockerfile(df_abs, repo_dir, [], relative_name=df_rel)
        mode = "native_dockerfile"
        dockerfile_path = df_rel
        services = df_stack.services
        primary_web_port = df_stack.primary_web_port

    if overrides.services:
        seen_names: set[str] = set()
        new_svcs: list[ServiceSpec] = []
        for idx, ov in enumerate(overrides.services):
            _resolve_contained_path(repo_dir, ov.cwd, expect_dir=False)
            eff_cwd = _normalize_container_cwd(ov.cwd)
            if root_subdir != "." and ov.cwd == ".":
                eff_cwd = _normalize_container_cwd(root_subdir)
            svc_name = _sanitize_service_name(ov.name, seen_names)
            is_web = ov.is_primary_web or (idx == 0 and not any(x.is_primary_web for x in overrides.services))
            new_svcs.append(
                ServiceSpec(
                    name=svc_name,
                    cmd=ov.cmd,
                    cwd=eff_cwd,
                    build_cmd=ov.build_cmd or overrides.build_cmd,
                    port=ov.port or overrides.port or (3000 if is_web else None),
                    priority=30 + idx,
                    is_primary_web=is_web,
                    kind="custom",
                    env={"PORT": str(ov.port or overrides.port or 3000), "HOST": "0.0.0.0"} if is_web else {},
                )
            )
        services = new_svcs
        if mode == "native_dockerfile" and not overrides.dockerfile_path:
            mode = "polyglot_supervisor"
        elif len(services) > 1:
            mode = "polyglot_supervisor"

    if overrides.start_cmd or overrides.build_cmd or overrides.port:
        services = _apply_primary_command_override(
            services,
            start_cmd=overrides.start_cmd,
            build_cmd=overrides.build_cmd,
            port=overrides.port,
            cwd=_normalize_container_cwd(root_subdir),
        )
        if mode == "static_html" and overrides.start_cmd:
            mode = "standard" if (stack.has_node or stack.has_python) else "nixpacks"
        if overrides.port:
            primary_web_port = overrides.port

    # Force polyglot_supervisor if setup_cmd or extra services or apt_pkgs require supervisor/custom Dockerfile
    merged_apt = list(stack.apt_pkgs)
    for pkg in overrides.apt_pkgs:
        if pkg not in merged_apt:
            merged_apt.append(pkg)

    merged_backing = list(stack.declared_backing_services)
    for bs in _normalize_backing_specs(list(overrides.backing_services)):
        if all(existing.kind != bs.kind for existing in merged_backing):
            merged_backing.append(bs)

    has_explicit_cmd_override = bool(
        overrides.dockerfile_path or overrides.build_cmd or overrides.start_cmd or overrides.services
    )
    if overrides.preview_mode is not None:
        effective_preview_mode: PreviewMode = "production" if mode == "native_dockerfile" else overrides.preview_mode
    elif has_explicit_cmd_override:
        effective_preview_mode = "production"
    else:
        effective_preview_mode = "production" if mode == "native_dockerfile" else stack.preview_mode

    needs_writable = stack.needs_writable_workspace
    use_workspace = stack.use_workspace_copy and mode != "native_dockerfile"
    if effective_preview_mode == "fast" and stack.has_node and mode != "native_dockerfile":
        needs_writable = True
        use_workspace = compute_repo_source_size_mb(repo_dir) < 64.0

    primary_port_resolved = next((s.port for s in services if s.is_primary_web and s.port), primary_web_port)
    static_spa_out: str | None = None
    eff_service_type = overrides.service_type or stack.service_type
    if effective_preview_mode == "production" and mode == "standard" and not overrides.start_cmd:
        preset = (overrides.framework_preset or "").strip().lower()
        if eff_service_type == "static":
            default_out = "out" if preset == "nextjs" else ("build" if preset == "cra" else ("." if preset == "static" else "dist"))
            static_spa_out = overrides.output_dir or stack.static_spa_output_dir or stack.output_dir or default_out
        elif overrides.service_type == "web":
            static_spa_out = None
        elif preset in {"vite", "cra", "astro", "static"}:
            static_spa_out = overrides.output_dir or ("build" if preset == "cra" else "dist")
        elif preset in {"nextjs", "sveltekit", "nuxt", "node", "fastapi", "flask", "django", "streamlit", "python", "dockerfile"}:
            static_spa_out = None
        elif overrides.output_dir and overrides.output_dir not in {".next", ".output"} and stack.has_node:
            static_spa_out = overrides.output_dir
        else:
            static_spa_out = stack.static_spa_output_dir or (
                overrides.output_dir if overrides.output_dir and stack.static_spa_output_dir else stack.static_spa_output_dir
            )
            if overrides.output_dir and static_spa_out is not None:
                static_spa_out = overrides.output_dir

    return stack.model_copy(
        update={
            "mode": mode,
            "source": source,
            "root_subdir": root_subdir,
            "dockerfile_path": dockerfile_path,
            "resource_profile": overrides.resource_profile or stack.resource_profile,
            "preview_mode": effective_preview_mode,
            "needs_writable_workspace": needs_writable,
            "use_workspace_copy": use_workspace,
            "services": services,
            "primary_web_port": primary_port_resolved,
            "apt_pkgs": merged_apt,
            "setup_cmd": overrides.setup_cmd or stack.setup_cmd,
            "install_cmd": overrides.install_cmd or stack.install_cmd,
            "migrate_cmd": overrides.migrate_cmd or stack.migrate_cmd,
            "seed_cmd": overrides.seed_cmd or stack.seed_cmd,
            "output_dir": overrides.output_dir or stack.output_dir,
            "static_spa_output_dir": static_spa_out,
            "service_type": eff_service_type,
            "strip_amd64_platform": (
                overrides.strip_amd64_platform
                if overrides.strip_amd64_platform is not None
                else stack.strip_amd64_platform
            ),
            "declared_backing_services": merged_backing,
            "healthcheck": overrides.healthcheck or stack.healthcheck,
            "startup_timeout_seconds": overrides.startup_timeout_seconds or stack.startup_timeout_seconds,
            "loopback_forwarder": overrides.loopback_forwarder,
        }
    )


def _detect_compose_in_dir(
    scan_dir: Path,
    files: list[Path],
    *,
    caps: _RepoCapabilities,
    default_preview_mode: PreviewMode = "fast",
) -> DetectedStack | None:
    """Translate a security-safe Compose service subset into a supervisor stack."""
    compose_path: Path | None = None
    for name in COMPOSE_FILE_NAMES:
        candidate = scan_dir / name
        if candidate.is_file():
            compose_path = candidate
            break
    if compose_path is None:
        return None
    try:
        data = yaml.safe_load(compose_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception as exc:
        print(f"[branchbox] Skipping unreadable compose file {compose_path}: {exc}")
        return None
    if not isinstance(data, dict):
        return None
    services_map = data.get("services")
    if not isinstance(services_map, dict) or not services_map:
        return None

    services, reasons = compose_to_services(repo_dir=scan_dir, services_map=services_map, caps=caps)
    if not services or not any(s.kind != "broker" for s in services):
        # No runnable app service could be translated; defer to heuristic detection.
        return None
    if reasons and not any(s.kind == "node_web" for s in services):
        # Compose rejected an app service (e.g. dev bind mounts or depends_on) while only leaving
        # helper/webhook services; fall back so heuristic detects the full frontend + backend stack.
        return None

    # Many polyglot repos define backend/db in docker-compose.yml while keeping their
    # Vite/Next.js UI in frontend/package.json; attach the UI service if Compose omitted it.
    if caps.has_node and not any(s.kind in {"node_web", "static_web"} for s in services):
        seen_names = {s.name for s in services}
        node_svc = _detect_primary_node_service(scan_dir, files, caps, seen_names)
        if node_svc is not None:
            for existing in services:
                existing.is_primary_web = False
                if existing.priority >= 40:
                    existing.priority = 35
            services.append(node_svc)

    stack = _finalize_stack(
        repo_dir=scan_dir,
        source="compose",
        services=services,
        caps=caps,
        forced_mode="polyglot_supervisor",
        default_preview_mode=default_preview_mode,
    )
    return stack


def _detect_stack_in_dir(
    scan_dir: Path,
    files: list[Path],
    *,
    allow_native_dockerfile: bool = True,
    ignore_branchbox_yml: bool = False,
    default_preview_mode: PreviewMode = "fast",
) -> DetectedStack:
    if not ignore_branchbox_yml:
        for candidate_name in (".branchbox.yml", ".branchbox.yaml"):
            yml_path = scan_dir / candidate_name
            if yml_path.is_file():
                return _detect_from_branchbox_yml(
                    yml_path,
                    scan_dir,
                    files,
                    allow_native_dockerfile=allow_native_dockerfile,
                    default_preview_mode=default_preview_mode,
                )

    caps = _scan_repo_capabilities(scan_dir, files)

    if allow_native_dockerfile:
        for df_name in ("Dockerfile", "dockerfile"):
            df_path = scan_dir / df_name
            if df_path.is_file() and not _should_prefer_polyglot_over_dockerfile(df_path, caps):
                return _detect_from_dockerfile(df_path, scan_dir, files, caps=caps)

    compose_stack = _detect_compose_in_dir(
        scan_dir,
        files,
        caps=caps,
        default_preview_mode=default_preview_mode,
    )
    if compose_stack is not None:
        return compose_stack

    static_stack = _detect_static_html(scan_dir, files, caps=caps)
    if static_stack is not None:
        return static_stack

    procfile_path = scan_dir / "Procfile"
    if procfile_path.is_file():
        proc_stack = _detect_from_procfile(procfile_path, scan_dir, files)
        if proc_stack is not None:
            return proc_stack

    return _detect_heuristic(scan_dir, files, caps=caps, default_preview_mode=default_preview_mode)


def detect_stack(
    repo_dir: Path,
    *,
    allow_native_dockerfile: bool = True,
    overrides: SessionOverrides | None = None,
    default_preview_mode: PreviewMode | None = None,
    _ignore_branchbox_yml: bool = False,
) -> DetectedStack:
    """Scan repo with precedence: overrides > .branchbox.yml -> Dockerfile -> Static -> Procfile -> Heuristic."""
    eff_default_preview = _default_js_preview_mode(default_preview_mode)
    files = _walk_repo_files(repo_dir, max_depth=5)

    # Multi-app monorepo selection override
    if overrides and len(overrides.selected_apps) >= 2:
        combined_services: list[ServiceSpec] = []
        seen_names: set[str] = set()
        merged_langs: list[str] = []
        next_port = 3000
        has_node = False
        has_py = False
        has_go = False
        has_rust = False
        any_fast_preview = False
        for idx, rel_app in enumerate(overrides.selected_apps):
            app_dir, norm_app = _resolve_contained_path(repo_dir, rel_app, expect_dir=True)
            sub_stack = detect_stack(
                app_dir,
                allow_native_dockerfile=False,
                default_preview_mode=eff_default_preview,
            )
            if sub_stack.preview_mode == "fast":
                any_fast_preview = True
            for lang in sub_stack.languages:
                if lang not in merged_langs:
                    merged_langs.append(lang)
            has_node = has_node or sub_stack.has_node
            has_py = has_py or sub_stack.has_python
            has_go = has_go or sub_stack.has_go
            has_rust = has_rust or sub_stack.has_rust
            for svc in sub_stack.services:
                name = _sanitize_service_name(f"{Path(norm_app).name}_{svc.name}", seen_names)
                is_web = idx == 0 and svc.is_primary_web
                assigned_port = svc.port
                if idx > 0 and assigned_port == 3000:
                    next_port += 1
                    assigned_port = next_port
                rel_cwd = norm_app if svc.cwd == "/app" else f"{norm_app}/{svc.cwd.removeprefix('/app/')}"
                svc_env = dict(svc.env)
                if assigned_port:
                    svc_env["PORT"] = str(assigned_port)
                combined_services.append(
                    svc.model_copy(
                        update={
                            "name": name,
                            "cwd": _normalize_container_cwd(rel_cwd),
                            "is_primary_web": is_web,
                            "port": assigned_port,
                            "env": svc_env,
                        }
                    )
                )
        base = DetectedStack(
            mode="polyglot_supervisor",
            resource_profile=overrides.resource_profile or ("polyglot_ml" if len(combined_services) >= 3 else "standard"),
            source="heuristic",
            languages=merged_langs,
            has_node=has_node,
            has_python=has_py,
            has_go=has_go,
            has_rust=has_rust,
            preview_mode="fast" if any_fast_preview else "production",
            primary_web_port=3000,
            services=combined_services,
        )
        return _apply_session_overrides(repo_dir, base, overrides, root_subdir=".")

    # Single subdir override vs root scan
    selected_subdir = "."
    if overrides:
        if overrides.selected_apps:
            selected_subdir = overrides.selected_apps[0]
        elif overrides.root_subdir:
            selected_subdir = overrides.root_subdir

    if selected_subdir != ".":
        scan_dir, norm_subdir = _resolve_contained_path(repo_dir, selected_subdir, expect_dir=True)
        scan_files = _walk_repo_files(scan_dir, max_depth=5)
        stack = _detect_stack_in_dir(
            scan_dir,
            scan_files,
            allow_native_dockerfile=allow_native_dockerfile,
            ignore_branchbox_yml=_ignore_branchbox_yml,
            default_preview_mode=eff_default_preview,
        )
        rel_cwd = _normalize_container_cwd(norm_subdir)
        rewritten_svcs = [
            s.model_copy(
                update={
                    "cwd": rel_cwd
                    if s.cwd == "/app"
                    else _normalize_container_cwd(f"{norm_subdir}/{s.cwd.removeprefix('/app/')}")
                }
            )
            for s in stack.services
        ]
        df_rel = (
            f"{norm_subdir}/{stack.dockerfile_path}"
            if stack.dockerfile_path and not stack.dockerfile_path.startswith(f"{norm_subdir}/")
            else stack.dockerfile_path
        )
        st_root = (
            norm_subdir
            if stack.static_root == "."
            else f"{norm_subdir}/{stack.static_root}"
        )
        root_pkg = _read_package_json_safe(repo_dir / "package.json")
        workspace_root = (repo_dir / "pnpm-workspace.yaml").is_file() or bool(root_pkg.get("workspaces"))
        stack = stack.model_copy(
            update={
                "python_requirements_files": [f"{norm_subdir}/{p}" for p in stack.python_requirements_files],
                "python_editable_packages": [f"{norm_subdir}/{p}" for p in stack.python_editable_packages],
                "root_subdir": norm_subdir,
                "dockerfile_path": df_rel,
                "static_root": st_root,
                "node_workdir": norm_subdir if stack.node_workdir == "." else f"{norm_subdir}/{stack.node_workdir}",
                "node_install_dir": "." if workspace_root and stack.has_node else (norm_subdir if stack.node_install_dir == "." else f"{norm_subdir}/{stack.node_install_dir}"),
                "node_is_monorepo": workspace_root or stack.node_is_monorepo,
                "node_package_manager": "pnpm" if workspace_root and (repo_dir / "pnpm-lock.yaml").exists() else ("yarn" if workspace_root and (repo_dir / "yarn.lock").exists() else stack.node_package_manager),
                "services": rewritten_svcs,
            }
        )
    else:
        norm_subdir = "."
        stack = _detect_stack_in_dir(
            repo_dir,
            files,
            allow_native_dockerfile=allow_native_dockerfile,
            ignore_branchbox_yml=_ignore_branchbox_yml,
            default_preview_mode=eff_default_preview,
        )
        norm_subdir = stack.root_subdir

    if overrides is not None:
        stack = _apply_session_overrides(repo_dir, stack, overrides, root_subdir=norm_subdir)
    return stack
