import ast
import json
import re
from pathlib import Path
from typing import Literal

from app.schemas import (
    BuildMode,
    DetectedStack,
    ResourceProfile,
    ServiceKind,
    ServiceSpec,
)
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
    _read_text_safe,
    _RepoCapabilities,
    _scan_repo_capabilities,
    _select_primary_package_json,
    _walk_repo_files,
)
from app.services.env_hydrator import inspect_writable_needs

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


def _finalize_stack(
    *,
    repo_dir: Path,
    source: Literal[
        "branchbox_yml",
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
    dockerfile_path: str | None = None,
    dockerfile_exposed_ports: list[int] | None = None,
    static_root: str = ".",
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
            elif p in {8000, 8001, 8080, 8766, 5000} and secondary_http_port is None:
                secondary_http_port = p
            elif secondary_http_port is None:
                secondary_http_port = p
            elif secondary_ws_port is None:
                secondary_ws_port = p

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
        multi_or_polyglot = (
            len(services_sorted) > 1
            or caps.has_mosquitto
            or caps.has_c
            or (caps.has_python and caps.has_node)
            or (caps.has_go and caps.has_node)
            or (caps.has_rust and caps.has_node)
            or (caps.has_go and has_python_service)
            or (caps.has_rust and has_python_service)
            or caps.node_is_monorepo
            or (caps.has_node and caps.node_workdir != ".")
        )
        if multi_or_polyglot:
            mode = "polyglot_supervisor"
        elif has_nixpacks_cfg:
            mode = "nixpacks"
        elif caps.has_rust or caps.has_go:
            mode = "recipe"
        elif has_python_service and not caps.has_node and (
            caps.has_pyproject
            or caps.has_django
            or caps.has_streamlit
            or caps.has_gradio
            or caps.has_flask
            or caps.has_fastapi
            or not caps.has_python_manifest
        ):
            mode = "recipe"
        else:
            mode = "nixpacks"

    if mode in {"nixpacks", "static_html"}:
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
    )
    if mode == "static_html" and "Static HTML" not in languages:
        languages.append("Static HTML")
    elif mode == "native_dockerfile" and not languages:
        languages.append("Dockerfile")

    writable = inspect_writable_needs(repo_dir, has_env_example=caps.has_env_example)

    effective_source = source
    if source == "heuristic" and mode == "recipe":
        if caps.has_rust:
            effective_source = "cargo"
        elif caps.has_go:
            effective_source = "go_mod"
        elif caps.has_pyproject:
            effective_source = "pyproject"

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
        node_package_manager=caps.node_pm,
        node_workdir=caps.node_workdir,
        node_install_dir=caps.node_install_dir,
        node_is_monorepo=caps.node_is_monorepo,
        node_has_build_script=caps.node_has_build,
        node_root_has_build_script=caps.node_root_has_build,
        python_tool=caps.python_tool,
        python_version_hint=caps.python_version_hint,
        python_requirements_files=caps.req_files,
        python_editable_packages=caps.editable_pkgs,
        inferred_python_packages=caps.inferred_python_packages,
        has_compose_file=caps.has_compose_file,
        compose_services_count=caps.compose_services_count,
        static_root=static_root,
        dockerfile_path=dockerfile_path,
        dockerfile_exposed_ports=dockerfile_exposed_ports or [],
        needs_writable_workspace=writable.needs_writable_workspace,
        use_workspace_copy=writable.use_workspace_copy and mode != "native_dockerfile",
        writable_paths=writable.writable_paths,
        has_env_example=caps.has_env_example,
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


def _detect_from_branchbox_yml(
    yml_path: Path,
    repo_dir: Path,
    files: list[Path],
) -> DetectedStack:
    cfg = load_branchbox_yml_config(yml_path)

    caps = _scan_repo_capabilities(repo_dir, files)

    seen_names: set[str] = set()
    services: list[ServiceSpec] = []
    forced_profile: ResourceProfile | None = cfg.resource_profile

    for item in cfg.services:
        name = _sanitize_service_name(item.name, seen_names)
        if item.resource_profile == "polyglot_ml":
            forced_profile = "polyglot_ml"
        if item.requires_broker:
            caps.has_mosquitto = True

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
            caps.has_python = True
            kind = "python_web" if (item.is_primary_web or "uvicorn" in cmd_lower or "gunicorn" in cmd_lower) else "python_worker"

        services.append(
            ServiceSpec(
                name=name,
                cmd=item.cmd,
                cwd=_normalize_container_cwd(item.cwd),
                build_cmd=item.build_cmd,
                port=item.port,
                secondary_ports=item.secondary_ports,
                priority=item.priority,
                is_primary_web=item.is_primary_web,
                requires_broker=item.requires_broker,
                kind=kind,
                env=item.env,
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
        source="branchbox_yml",
        services=services,
        caps=caps,
        forced_profile=forced_profile,
    )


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
    if not has_main_rs and not caps.rust_bin_name:
        return None
    bin_name = _sanitize_service_name(caps.rust_bin_name or "app", seen_names)
    is_web = caps.rust_is_web or True
    return ServiceSpec(
        name=bin_name,
        cmd="/usr/local/bin/bb-rust-app",
        cwd="/app",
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
        dockerfile_path=dockerfile_path.name,
        dockerfile_exposed_ports=exposed_ports,
    )


def _detect_static_html(
    repo_dir: Path,
    files: list[Path],
    caps: _RepoCapabilities | None = None,
) -> DetectedStack | None:
    caps = caps or _scan_repo_capabilities(repo_dir, files)
    if caps.has_node or caps.has_python or caps.has_python_manifest or caps.has_go or caps.has_rust or caps.has_c:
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


def _detect_heuristic(
    repo_dir: Path,
    files: list[Path],
    caps: _RepoCapabilities | None = None,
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
        is_web_app = is_streamlit or is_gradio or is_django or any(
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
    filtered_py: list[tuple[Path, str, bool]] = []
    for f, txt, _imports, is_web_app in py_candidates:
        if f.stem in all_imported_stems and len(py_candidates) > 1:
            # e.g. api_server.py imported by inference.py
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
            port = port or 3000
            cmd = (
                f"python3 -u {exec_target} migrate --noinput && "
                f"python3 -u {exec_target} runserver 0.0.0.0:${{PORT:-{port}}}"
            )
        elif is_streamlit:
            port = port or 3000
            cmd = (
                f"streamlit run {exec_target} --server.address 0.0.0.0 "
                f"--server.port ${{PORT:-{port}}} --server.headless true"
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
            port = port or 3000
            cmd = f"uvicorn {mod}:{var_name} --host 0.0.0.0 --port ${{PORT:-{port}}}"
        elif "Flask(" in txt or "Quart(" in txt:
            mod = exec_target[:-3].replace("/", ".")
            app_m = re.search(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:Flask|Quart)\(", txt, re.M)
            var_name = app_m.group(1) if app_m else "app"
            port = port or 3000
            if "Quart(" in txt and "uvicorn" in caps.python_deps:
                cmd = f"uvicorn {mod}:{var_name} --host 0.0.0.0 --port ${{PORT:-{port}}}"
            elif "gunicorn" in caps.python_deps:
                cmd = f"gunicorn -w 2 -b 0.0.0.0:${{PORT:-{port}}} {mod}:{var_name}"
            else:
                cmd = f"flask --app {mod}:{var_name} run --host 0.0.0.0 --port ${{PORT:-{port}}}"
        else:
            cmd = f"python3 -u {exec_target}"

        priority = 35 if (is_web_app and "paho.mqtt" not in txt and "websockets.serve" not in txt) else 30
        kind: ServiceKind = "python_web" if priority == 35 else "python_worker"
        env = {
            "PYTHONUNBUFFERED": "1",
            "MQTT_HOST": "127.0.0.1",
            "MQTT_PORT": "1883",
            "HOST": "0.0.0.0",
            "FLASK_RUN_HOST": "0.0.0.0",
            "STREAMLIT_SERVER_ADDRESS": "0.0.0.0",
            "GRADIO_SERVER_NAME": "0.0.0.0",
            "GRADIO_SERVER_PORT": str(port or 3000),
            "UAV_TWIN_WS_HOST": "0.0.0.0",
        }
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
    package_jsons: list[tuple[Path, dict]] = []
    for f in files:
        if f.name == "package.json":
            try:
                data = json.loads(_read_text_safe(f) or "{}")
                if isinstance(data, dict):
                    package_jsons.append((f, data))
            except json.JSONDecodeError:
                pass

    selected_pkg = _select_primary_package_json(repo_dir, package_jsons)
    if selected_pkg is not None:
        caps.has_node = True
        pkg_path, pkg_data = selected_pkg
        deps = {**(pkg_data.get("dependencies") or {}), **(pkg_data.get("devDependencies") or {})}
        scripts = pkg_data.get("scripts") or {}
        cwd = _normalize_container_cwd(caps.node_workdir)

        if caps.node_pm == "pnpm":
            exec_prefix = "pnpm exec "
        elif caps.node_pm == "yarn":
            exec_prefix = "yarn "
        else:
            exec_prefix = "npx --no-install "

        if "next" in deps:
            cmd = (
                "if [ -f .next/BUILD_ID ]; then "
                f"NODE_ENV=production {exec_prefix}next start -H 0.0.0.0 -p 3000; "
                f"else NODE_ENV=development {exec_prefix}next dev -H 0.0.0.0 -p 3000; fi"
            )
            node_env: dict[str, str] = {
                "PORT": "3000",
                "HOST": "0.0.0.0",
                "HOSTNAME": "0.0.0.0",
            }
        elif "vite" in deps and "start" not in scripts:
            cmd = (
                f"if [ -d dist ]; then {exec_prefix}vite preview --host 0.0.0.0 --port 3000; "
                f"elif [ -d build ]; then {exec_prefix}vite preview --outDir build --host 0.0.0.0 --port 3000; "
                f"else {exec_prefix}vite --host 0.0.0.0 --port 3000; fi"
            )
            node_env = {
                "PORT": "3000",
                "HOST": "0.0.0.0",
                "HOSTNAME": "0.0.0.0",
                "NODE_ENV": "production",
            }
        elif "astro" in deps and "start" not in scripts:
            cmd = f"{exec_prefix}astro preview --host 0.0.0.0 --port 3000 || {exec_prefix}astro dev --host 0.0.0.0 --port 3000"
            node_env = {
                "PORT": "3000",
                "HOST": "0.0.0.0",
                "HOSTNAME": "0.0.0.0",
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
            uses_host_port_cli = "vite" in deps or "astro" in deps or "vite" in dev_script or "astro" in dev_script
            if caps.node_pm == "pnpm":
                cmd = "pnpm run dev -- --host 0.0.0.0 --port 3000" if uses_host_port_cli else "pnpm run dev"
            elif caps.node_pm == "yarn":
                cmd = "yarn dev --host 0.0.0.0 --port 3000" if uses_host_port_cli else "yarn dev"
            else:
                cmd = "npm run dev -- --host 0.0.0.0 --port 3000" if uses_host_port_cli else "npm run dev"
            node_env = {
                "PORT": "3000",
                "HOST": "0.0.0.0",
                "HOSTNAME": "0.0.0.0",
            }

        svc_name = _sanitize_service_name("web", seen_names)
        services.append(
            ServiceSpec(
                name=svc_name,
                cmd=cmd,
                cwd=cwd,
                port=3000,
                priority=40,
                is_primary_web=True,
                kind="node_web",
                env=node_env,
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
    )


def detect_stack(
    repo_dir: Path,
    *,
    allow_native_dockerfile: bool = True,
) -> DetectedStack:
    """Scan repo with priority: .branchbox.yml -> single-container Dockerfile -> Static HTML -> Procfile -> Heuristic/Recipes."""
    files = _walk_repo_files(repo_dir, max_depth=5)

    for candidate_name in (".branchbox.yml", ".branchbox.yaml"):
        yml_path = repo_dir / candidate_name
        if yml_path.is_file():
            return _detect_from_branchbox_yml(yml_path, repo_dir, files)

    caps = _scan_repo_capabilities(repo_dir, files)

    if allow_native_dockerfile:
        for df_name in ("Dockerfile", "dockerfile"):
            df_path = repo_dir / df_name
            if df_path.is_file() and not _should_prefer_polyglot_over_dockerfile(df_path, caps):
                return _detect_from_dockerfile(df_path, repo_dir, files, caps=caps)

    static_stack = _detect_static_html(repo_dir, files, caps=caps)
    if static_stack is not None:
        return static_stack

    procfile_path = repo_dir / "Procfile"
    if procfile_path.is_file():
        proc_stack = _detect_from_procfile(procfile_path, repo_dir, files)
        if proc_stack is not None:
            return proc_stack

    return _detect_heuristic(repo_dir, files, caps=caps)
