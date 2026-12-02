import ast
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tomllib
from typing import Literal

from pydantic import BaseModel, Field
import yaml

from app.schemas import (
    BuildMode,
    DetectedStack,
    ResourceProfile,
    ServiceKind,
    ServiceSpec,
)
from app.services.env_hydrator import ENV_EXAMPLE_CANDIDATES, inspect_writable_needs

SKIP_DIRS = {
    ".git",
    ".github",
    ".next",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".branchbox",
}

SKIP_PYTHON_DIRS = {"tests", "test", "eval", "docs", "scripts", "infra", "migrations"}
SKIP_PYTHON_PREFIXES = ("test_", "train_", "benchmark_", "generate_", "setup")
SKIP_PYTHON_SUFFIXES = ("_test.py",)

ML_PACKAGES = ("tensorflow", "keras", "torch", "pytorch", "transformers")
C_MAIN_RE = re.compile(r"\bint\s+main\s*\(")
PROCFILE_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.+)$")


class BranchboxYmlService(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    cmd: str = Field(..., min_length=1)
    cwd: str = "/app"
    build_cmd: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    secondary_ports: list[int] = Field(default_factory=list)
    priority: int = Field(default=30, ge=1, le=999)
    is_primary_web: bool = False
    requires_broker: bool = False
    resource_profile: ResourceProfile | None = None
    env: dict[str, str] = Field(default_factory=dict)


class BranchboxYmlConfig(BaseModel):
    services: list[BranchboxYmlService] = Field(..., min_length=1)
    resource_profile: ResourceProfile | None = None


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


def _walk_repo_files(repo_dir: Path, max_depth: int = 3) -> list[Path]:
    files: list[Path] = []
    for root, dirs, filenames in os.walk(repo_dir):
        rel_root = Path(root).relative_to(repo_dir)
        depth = 0 if rel_root == Path(".") else len(rel_root.parts)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        if depth >= max_depth:
            dirs[:] = []
        if depth > max_depth:
            continue
        for fname in sorted(filenames):
            candidate = Path(root) / fname
            rel_file = candidate.relative_to(repo_dir)
            if len(rel_file.parts) <= max_depth:
                files.append(candidate)
    return files


def _read_text_safe(path: Path, limit_bytes: int = 256_000) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            return f.read(limit_bytes)
    except OSError:
        return ""


@dataclass
class _RepoCapabilities:
    has_mosquitto: bool = False
    has_c: bool = False
    has_go: bool = False
    has_rust: bool = False
    has_python: bool = False
    has_python_manifest: bool = False
    has_pyproject: bool = False
    has_django: bool = False
    has_streamlit: bool = False
    has_gradio: bool = False
    has_flask: bool = False
    has_fastapi: bool = False
    has_ml: bool = False
    has_node: bool = False
    has_env_example: bool = False
    python_tool: Literal["pip", "uv", "poetry"] = "pip"
    python_deps: set[str] = field(default_factory=set)
    pyproject_scripts: dict[str, str] = field(default_factory=dict)
    pyproject_dirs: set[str] = field(default_factory=set)
    rust_bin_name: str | None = None
    rust_is_web: bool = False
    rust_deps: set[str] = field(default_factory=set)
    req_files: list[str] = field(default_factory=list)
    editable_pkgs: list[str] = field(default_factory=list)
    node_workdir: str = "."
    node_install_dir: str = "."
    node_is_monorepo: bool = False
    node_pm: Literal["npm", "pnpm", "yarn"] = "npm"
    node_has_build: bool = False
    node_root_has_build: bool = False


def _read_package_json_safe(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(_read_text_safe(path) or "{}")
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _detect_node_setup(
    repo_dir: Path,
    pkg_path: Path,
    pkg_data: dict,
) -> tuple[str, str, bool, Literal["npm", "pnpm", "yarn"], bool, bool]:
    pkg_dir = pkg_path.parent
    rel_dir = pkg_dir.relative_to(repo_dir)
    node_workdir = "." if rel_dir == Path(".") else rel_dir.as_posix()

    root_pkg_data = _read_package_json_safe(repo_dir / "package.json")

    search_dirs: list[Path] = []
    cur = pkg_dir
    while True:
        search_dirs.append(cur)
        if cur == repo_dir or cur.parent == cur:
            break
        cur = cur.parent

    node_pm: Literal["npm", "pnpm", "yarn"] | None = None
    for d in search_dirs:
        if (d / "pnpm-lock.yaml").is_file() or (d / "pnpm-workspace.yaml").is_file():
            node_pm = "pnpm"
            break
        if (d / "yarn.lock").is_file():
            node_pm = "yarn"
            break
        if (d / "package-lock.json").is_file():
            node_pm = "npm"
            break

    if node_pm is None:
        for data_candidate in (pkg_data, root_pkg_data):
            pm_field = str(data_candidate.get("packageManager", "")).lower()
            if pm_field.startswith("pnpm"):
                node_pm = "pnpm"
                break
            if pm_field.startswith("yarn"):
                node_pm = "yarn"
                break
            if pm_field.startswith("npm"):
                node_pm = "npm"
                break

    deps = {
        **(pkg_data.get("dependencies") or {}),
        **(pkg_data.get("devDependencies") or {}),
    }
    uses_workspace_protocol = any(
        isinstance(v, str) and v.startswith("workspace:")
        for v in deps.values()
    )

    if node_pm is None:
        node_pm = "pnpm" if uses_workspace_protocol else "npm"
    elif node_pm == "npm" and uses_workspace_protocol:
        node_pm = "pnpm"

    has_pnpm_workspace = (repo_dir / "pnpm-workspace.yaml").is_file()
    has_pkg_workspaces = bool(root_pkg_data.get("workspaces"))
    root_has_lockfile = any(
        (repo_dir / lf).is_file()
        for lf in ("pnpm-lock.yaml", "yarn.lock", "package-lock.json")
    )
    node_is_monorepo = (
        has_pnpm_workspace
        or has_pkg_workspaces
        or uses_workspace_protocol
        or (node_workdir != "." and root_has_lockfile)
    )
    node_install_dir = "." if node_is_monorepo else node_workdir

    scripts = pkg_data.get("scripts") or {}
    node_has_build = isinstance(scripts, dict) and bool(scripts.get("build"))
    root_scripts = root_pkg_data.get("scripts") or {}
    node_root_has_build = isinstance(root_scripts, dict) and bool(root_scripts.get("build"))

    return (
        node_workdir,
        node_install_dir,
        node_is_monorepo,
        node_pm,
        node_has_build,
        node_root_has_build,
    )


def _parse_pep508_name(spec: str) -> str:
    cleaned = spec.strip().split(";", 1)[0].strip()
    m = re.match(r"^([A-Za-z0-9_.-]+)", cleaned)
    return m.group(1).lower().replace("_", "-") if m else ""


def _parse_pyproject_toml(path: Path) -> tuple[set[str], dict[str, str], Literal["pip", "uv", "poetry"], bool]:
    """Return (normalized_dep_names, scripts_map, python_tool_hint, has_pyproject_build)."""
    deps: set[str] = set()
    scripts: dict[str, str] = {}
    tool_hint: Literal["pip", "uv", "poetry"] = "pip"
    has_build = False

    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return deps, scripts, tool_hint, has_build

    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    poetry = tool.get("poetry") if isinstance(tool.get("poetry"), dict) else {}

    for dep in project.get("dependencies") or []:
        if isinstance(dep, str):
            name = _parse_pep508_name(dep)
            if name:
                deps.add(name)

    opt_deps = project.get("optional-dependencies")
    if isinstance(opt_deps, dict):
        for grp in opt_deps.values():
            if isinstance(grp, list):
                for dep in grp:
                    if isinstance(dep, str):
                        name = _parse_pep508_name(dep)
                        if name:
                            deps.add(name)

    proj_scripts = project.get("scripts")
    if isinstance(proj_scripts, dict):
        for k, v in proj_scripts.items():
            if isinstance(k, str) and isinstance(v, str):
                scripts[k.strip()] = v.strip()

    poetry_deps = poetry.get("dependencies")
    if isinstance(poetry_deps, dict):
        for k in poetry_deps.keys():
            norm = str(k).strip().lower().replace("_", "-")
            if norm and norm != "python":
                deps.add(norm)
        if poetry_deps:
            tool_hint = "poetry"

    poetry_scripts = poetry.get("scripts")
    if isinstance(poetry_scripts, dict):
        for k, v in poetry_scripts.items():
            if isinstance(k, str) and isinstance(v, str):
                scripts.setdefault(k.strip(), v.strip())

    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, dict):
        for grp in dep_groups.values():
            if isinstance(grp, list):
                for dep in grp:
                    if isinstance(dep, str):
                        name = _parse_pep508_name(dep)
                        if name:
                            deps.add(name)

    if tool_hint != "poetry":
        if "uv" in tool:
            tool_hint = "uv"

    has_build = bool(project or poetry or data.get("build-system"))
    return deps, scripts, tool_hint, has_build


def _parse_cargo_toml(path: Path) -> tuple[str | None, set[str]]:
    deps: set[str] = set()
    bin_name: str | None = None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return bin_name, deps

    bins = data.get("bin")
    if isinstance(bins, list) and bins:
        first_bin = bins[0]
        if isinstance(first_bin, dict) and isinstance(first_bin.get("name"), str):
            bin_name = first_bin["name"].strip()

    if not bin_name:
        pkg = data.get("package")
        if isinstance(pkg, dict) and isinstance(pkg.get("name"), str):
            bin_name = pkg["name"].strip()

    for section in ("dependencies", "dev-dependencies"):
        sec = data.get(section)
        if isinstance(sec, dict):
            for k in sec.keys():
                deps.add(str(k).strip().lower())

    return bin_name, deps


def _scan_repo_capabilities(
    repo_dir: Path,
    files: list[Path],
) -> _RepoCapabilities:
    caps = _RepoCapabilities()
    package_jsons: list[tuple[Path, dict]] = []
    has_uv_lock = (repo_dir / "uv.lock").is_file()
    has_poetry_lock = (repo_dir / "poetry.lock").is_file()
    caps.has_env_example = any((repo_dir / c).is_file() for c in ENV_EXAMPLE_CANDIDATES)

    for f in files:
        rel = f.relative_to(repo_dir)
        rel_posix = rel.as_posix()
        name = f.name

        if name == "mosquitto.conf" or name.endswith(".mosquitto.conf"):
            caps.has_mosquitto = True

        if name == "go.mod":
            caps.has_go = True

        if name == "Cargo.toml":
            caps.has_rust = True
            bin_name, cargo_deps = _parse_cargo_toml(f)
            if rel.parent == Path(".") or caps.rust_bin_name is None:
                caps.rust_bin_name = bin_name
            caps.rust_deps.update(cargo_deps)
            if cargo_deps & {"actix-web", "axum", "rocket", "warp", "tide", "poem", "hyper", "salvo"}:
                caps.rust_is_web = True

        if name == "manage.py":
            txt_l = _read_text_safe(f).lower()
            if "django" in txt_l:
                caps.has_django = True
                caps.has_python = True

        if name == "requirements.txt" or (name.startswith("requirements") and name.endswith(".txt")):
            caps.has_python = True
            caps.has_python_manifest = True
            caps.req_files.append(rel_posix)
            caps.pyproject_dirs.add(rel.parent.as_posix())
            content_lower = _read_text_safe(f).lower()
            for raw_line in content_lower.splitlines():
                line = raw_line.strip()
                if line and not line.startswith(("#", "-")):
                    dep_name = _parse_pep508_name(line)
                    if dep_name:
                        caps.python_deps.add(dep_name)
            if any(pkg in content_lower for pkg in ML_PACKAGES):
                caps.has_ml = True
            if "paho-mqtt" in content_lower or "paho_mqtt" in content_lower:
                caps.has_mosquitto = True

        elif name in {"pyproject.toml", "setup.py", "Pipfile", "environment.yml"}:
            caps.has_python = True
            caps.has_python_manifest = True
            caps.pyproject_dirs.add(rel.parent.as_posix())
            if name == "pyproject.toml":
                caps.has_pyproject = True
                pp_deps, pp_scripts, pp_tool, pp_build = _parse_pyproject_toml(f)
                caps.python_deps.update(pp_deps)
                caps.pyproject_scripts.update(pp_scripts)
                if pp_tool == "poetry" or has_poetry_lock:
                    caps.python_tool = "poetry"
                elif pp_tool == "uv" or has_uv_lock:
                    caps.python_tool = "uv"
                content_lower = _read_text_safe(f).lower()
                if any(pkg in content_lower for pkg in ML_PACKAGES) or bool(
                    pp_deps & {"tensorflow", "keras", "torch", "pytorch", "transformers"}
                ):
                    caps.has_ml = True
                if "paho-mqtt" in content_lower or "paho_mqtt" in content_lower:
                    caps.has_mosquitto = True
                if rel.parent != Path(".") and (pp_build or "setuptools" in content_lower):
                    caps.editable_pkgs.append(rel.parent.as_posix())

        elif name == "package.json":
            try:
                pkg_data = json.loads(_read_text_safe(f) or "{}")
                if isinstance(pkg_data, dict):
                    package_jsons.append((f, pkg_data))
            except json.JSONDecodeError:
                pass

        elif f.suffix in {".c", ".h"}:
            txt = _read_text_safe(f)
            if f.suffix == ".c" and C_MAIN_RE.search(txt):
                caps.has_c = True
            if "MQTTClient.h" in txt or "mosquitto.h" in txt:
                caps.has_mosquitto = True

        elif f.suffix == ".py":
            caps.has_python = True
            txt = _read_text_safe(f)
            if "paho.mqtt" in txt:
                caps.has_mosquitto = True
            if re.search(r"^\s*(import|from)\s+(tensorflow|keras|torch|transformers)\b", txt, re.M):
                caps.has_ml = True
            if re.search(r"^\s*(import|from)\s+streamlit\b", txt, re.M):
                caps.has_streamlit = True
            if re.search(r"^\s*(import|from)\s+gradio\b", txt, re.M):
                caps.has_gradio = True
            if "FastAPI(" in txt:
                caps.has_fastapi = True
            if "Flask(" in txt:
                caps.has_flask = True
            if "django." in txt:
                caps.has_django = True

        elif f.suffix == ".rs":
            txt = _read_text_safe(f)
            if any(tok in txt for tok in ("HttpServer::new", "axum::Router", "rocket::build", "warp::serve")):
                caps.rust_is_web = True

        elif f.suffix in {".js", ".ts", ".jsx", ".tsx", ".mjs"}:
            txt = _read_text_safe(f)
            if re.search(r"""(require\(['"]mqtt['"]\)|from\s+['"]mqtt['"])""", txt):
                caps.has_mosquitto = True

    if caps.python_deps & {"tensorflow", "keras", "torch", "pytorch", "transformers"}:
        caps.has_ml = True
    if "django" in caps.python_deps:
        caps.has_django = True
    if "streamlit" in caps.python_deps:
        caps.has_streamlit = True
    if "gradio" in caps.python_deps:
        caps.has_gradio = True
    if "flask" in caps.python_deps:
        caps.has_flask = True
    if "fastapi" in caps.python_deps:
        caps.has_fastapi = True
    if caps.has_pyproject and has_poetry_lock:
        caps.python_tool = "poetry"
    elif caps.has_pyproject and has_uv_lock and caps.python_tool != "poetry":
        caps.python_tool = "uv"

    selected_pkg = _select_primary_package_json(repo_dir, package_jsons)
    if selected_pkg is not None:
        pkg_path, pkg_data = selected_pkg
        caps.has_node = True
        (
            caps.node_workdir,
            caps.node_install_dir,
            caps.node_is_monorepo,
            caps.node_pm,
            caps.node_has_build,
            caps.node_root_has_build,
        ) = _detect_node_setup(repo_dir, pkg_path, pkg_data)

    return caps


def _select_primary_package_json(
    repo_dir: Path,
    package_jsons: list[tuple[Path, dict]],
) -> tuple[Path, dict] | None:
    if not package_jsons:
        return None

    scored: list[tuple[int, Path, dict]] = []
    for pkg_path, data in package_jsons:
        scripts = data.get("scripts") or {}
        if not isinstance(scripts, dict):
            scripts = {}
        deps: dict[str, str] = {}
        for section in ("dependencies", "devDependencies"):
            sec = data.get(section)
            if isinstance(sec, dict):
                deps.update({str(k): str(v) for k, v in sec.items()})

        has_runnable_script = any(k in scripts for k in ("start", "dev", "build", "preview"))
        if not has_runnable_script:
            continue

        score = 0
        if "next" in deps:
            score += 50
        elif "vite" in deps or "react-scripts" in deps:
            score += 40
        elif any(fw in deps for fw in ("express", "fastify", "@nestjs/core", "koa", "hono")):
            score += 30
        if "start" in scripts:
            score += 15
        if "build" in scripts:
            score += 10
        rel_dir = pkg_path.parent.relative_to(repo_dir).as_posix()
        if rel_dir in {".", "frontend", "web", "client", "apps/web"}:
            score += 10
        scored.append((score, pkg_path, data))

    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], len(item[1].as_posix())))
    _, best_path, best_data = scored[0]
    return best_path, best_data


def _build_language_badges(
    *,
    has_c: bool,
    has_go: bool = False,
    has_rust: bool = False,
    has_mosquitto: bool,
    has_python: bool,
    has_ml: bool,
    has_node: bool,
    repo_dir: Path,
    node_workdir: str,
) -> list[str]:
    badges: list[str] = []
    if has_c:
        badges.append("C")
    if has_go:
        badges.append("Go")
    if has_rust:
        badges.append("Rust")
    if has_mosquitto:
        badges.append("MQTT")
    if has_python:
        badges.append("Python ML" if has_ml else "Python")
    if has_node:
        pkg_file = repo_dir / node_workdir / "package.json"
        try:
            data = json.loads(pkg_file.read_text(encoding="utf-8"))
            deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
        except Exception:
            deps = {}
        if "next" in deps:
            badges.append("Next.js")
        elif "vite" in deps:
            badges.append("Vite")
        elif "express" in deps:
            badges.append("Express")
        else:
            badges.append("Node.js")
    return badges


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
        python_requirements_files=caps.req_files,
        python_editable_packages=caps.editable_pkgs,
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
    raw = yaml.safe_load(_read_text_safe(yml_path))
    if not isinstance(raw, dict):
        raise ValueError(".branchbox.yml must be a YAML mapping containing 'services'.")
    cfg = BranchboxYmlConfig.model_validate(raw)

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


def _detect_from_dockerfile(
    dockerfile_path: Path,
    repo_dir: Path,
    files: list[Path],
) -> DetectedStack:
    caps = _scan_repo_capabilities(repo_dir, files)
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
) -> DetectedStack | None:
    caps = _scan_repo_capabilities(repo_dir, files)
    if caps.has_node or caps.has_python or caps.has_python_manifest or caps.has_go or caps.has_rust or caps.has_c:
        return None
    if (repo_dir / "Procfile").is_file():
        return None

    static_root: str | None = None
    for candidate in (".", "public", "dist"):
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


def _detect_heuristic(repo_dir: Path, files: list[Path]) -> DetectedStack:
    caps = _scan_repo_capabilities(repo_dir, files)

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
                "Flask(",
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
        }

        if (has_main and (is_long_running or is_web_app or known_daemon_name)) or (
            is_web_app
            and (
                f.stem in {"app", "main", "server", "api", "wsgi", "asgi", "index", "streamlit_app", "manage"}
                or "FastAPI(" in txt
                or "Flask(" in txt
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
        subdir_manifest = rel_dir_posix != "." and rel_dir_posix in caps.pyproject_dirs
        svc_cwd = f"/app/{rel_dir_posix}" if subdir_manifest else "/app"
        exec_target = f.name if subdir_manifest else rel_posix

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
        elif "FastAPI(" in txt:
            mod = exec_target[:-3].replace("/", ".")
            app_m = re.search(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*FastAPI\(", txt, re.M)
            var_name = app_m.group(1) if app_m else "app"
            port = port or 3000
            cmd = f"uvicorn {mod}:{var_name} --host 0.0.0.0 --port ${{PORT:-{port}}}"
        elif "Flask(" in txt:
            mod = exec_target[:-3].replace("/", ".")
            app_m = re.search(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*Flask\(", txt, re.M)
            var_name = app_m.group(1) if app_m else "app"
            port = port or 3000
            if "gunicorn" in caps.python_deps:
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
            cmd = f"{exec_prefix}vite preview --host 0.0.0.0 --port 3000"
            node_env = {
                "PORT": "3000",
                "HOST": "0.0.0.0",
                "HOSTNAME": "0.0.0.0",
                "NODE_ENV": "production",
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
            if caps.node_pm == "pnpm":
                cmd = "pnpm run dev -- --host 0.0.0.0 --port 3000"
            elif caps.node_pm == "yarn":
                cmd = "yarn dev --host 0.0.0.0 --port 3000"
            else:
                cmd = "npm run dev -- --host 0.0.0.0 --port 3000"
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

    return _finalize_stack(
        repo_dir=repo_dir,
        source="heuristic",
        services=services,
        caps=caps,
    )


def detect_stack(repo_dir: Path) -> DetectedStack:
    """Scan repo with priority: .branchbox.yml -> Dockerfile -> Static HTML -> Procfile -> Heuristic/Recipes."""
    files = _walk_repo_files(repo_dir, max_depth=3)

    for candidate_name in (".branchbox.yml", ".branchbox.yaml"):
        yml_path = repo_dir / candidate_name
        if yml_path.is_file():
            return _detect_from_branchbox_yml(yml_path, repo_dir, files)

    for df_name in ("Dockerfile", "dockerfile"):
        df_path = repo_dir / df_name
        if df_path.is_file():
            return _detect_from_dockerfile(df_path, repo_dir, files)

    static_stack = _detect_static_html(repo_dir, files)
    if static_stack is not None:
        return static_stack

    procfile_path = repo_dir / "Procfile"
    if procfile_path.is_file():
        proc_stack = _detect_from_procfile(procfile_path, repo_dir, files)
        if proc_stack is not None:
            return proc_stack

    return _detect_heuristic(repo_dir, files)
