from __future__ import annotations

import ast
import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from app.services.env_hydrator import ENV_EXAMPLE_CANDIDATES

SKIP_DIRS = {
    ".git",
    ".github",
    ".agents",
    ".claude",
    ".cursor",
    ".gemini",
    ".codex",
    ".windsurf",
    ".idea",
    ".vscode",
    ".gradle",
    ".next",
    ".turbo",
    ".parcel-cache",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    "coverage",
    "Pods",
    "DerivedData",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".branchbox",
}

SKIP_PYTHON_DIRS = {"tests", "test", "eval", "docs", "scripts", "infra", "migrations"}
SKIP_PYTHON_PREFIXES = ("test_", "train_", "benchmark_", "generate_", "setup")
SKIP_PYTHON_SUFFIXES = ("_test.py",)

ML_PACKAGES = (
    "tensorflow",
    "keras",
    "torch",
    "pytorch",
    "transformers",
    "scikit-learn",
    "xgboost",
    "lightgbm",
    "geopandas",
    "rasterio",
    "osmnx",
)
C_MAIN_RE = re.compile(r"\bint\s+main\s*\(")
PROCFILE_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.+)$")

IMPORT_TO_PYPI = {
    "PIL": "pillow",
    "cv2": "opencv-python-headless",
    "yaml": "pyyaml",
    "sklearn": "scikit-learn",
    "bs4": "beautifulsoup4",
    "dotenv": "python-dotenv",
    "paho": "paho-mqtt",
    "jwt": "pyjwt",
    "Crypto": "pycryptodome",
    "dateutil": "python-dateutil",
    "flask_cors": "flask-cors",
    "multipart": "python-multipart",
    "uvicorn": "uvicorn",
    "fastapi": "fastapi",
    "starlette": "starlette",
    "litestar": "litestar",
    "flask": "flask",
    "django": "django",
    "streamlit": "streamlit",
    "gradio": "gradio",
    "aiohttp": "aiohttp",
    "tornado": "tornado",
    "sanic": "sanic",
    "bottle": "bottle",
    "dash": "dash",
    "nicegui": "nicegui",
    "httpx": "httpx",
    "requests": "requests",
    "numpy": "numpy",
    "pandas": "pandas",
    "scipy": "scipy",
    "websockets": "websockets",
    "pydantic": "pydantic",
    "sqlalchemy": "sqlalchemy",
    "plotly": "plotly",
    "redis": "redis",
    "pymongo": "pymongo",
    "psycopg2": "psycopg2-binary",
    "psycopg": "psycopg[binary]",
    "socketio": "python-socketio",
}


def _is_build_artifact_dir(parent: Path, name: str) -> bool:
    if name == "target":
        cand = parent / name
        return (
            (parent / "Cargo.toml").is_file()
            or (parent / "pom.xml").is_file()
            or (cand / "CACHEDIR.TAG").is_file()
            or (cand / "debug").is_dir()
            or (cand / "release").is_dir()
        )
    return False


def _walk_repo_files(repo_dir: Path, max_depth: int = 5, max_files: int = 3000) -> list[Path]:
    files: list[Path] = []
    for root, dirs, filenames in os.walk(repo_dir):
        root_path = Path(root)
        rel_root = root_path.relative_to(repo_dir)
        depth = 0 if rel_root == Path(".") else len(rel_root.parts)
        dirs[:] = sorted(
            d for d in dirs if d not in SKIP_DIRS and not _is_build_artifact_dir(root_path, d)
        )
        if depth >= max_depth:
            dirs[:] = []
        if depth > max_depth:
            continue
        for fname in sorted(filenames):
            candidate = Path(root) / fname
            rel_file = candidate.relative_to(repo_dir)
            if len(rel_file.parts) <= max_depth:
                files.append(candidate)
                if len(files) >= max_files:
                    return files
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
    has_ruby: bool = False
    has_php: bool = False
    has_java: bool = False
    has_dotnet: bool = False
    has_elixir: bool = False
    has_deno: bool = False
    has_bun: bool = False
    has_scala: bool = False
    has_dart: bool = False
    runtime_versions: dict[str, str] = field(default_factory=dict)
    has_env_example: bool = False
    python_tool: Literal["pip", "uv", "poetry"] = "pip"
    python_version_hint: str = "3.12"
    python_requires_raw: str = ""
    python_deps: set[str] = field(default_factory=set)
    python_top_imports: set[str] = field(default_factory=set)
    inferred_python_packages: list[str] = field(default_factory=list)
    has_compose_file: bool = False
    compose_services_count: int = 0
    compose_app_services_count: int = 0
    pyproject_scripts: dict[str, str] = field(default_factory=dict)
    pyproject_dirs: set[str] = field(default_factory=set)
    rust_bin_name: str | None = None
    rust_has_bin: bool = False
    rust_workdir: str = "."
    rust_is_web: bool = False
    rust_deps: set[str] = field(default_factory=set)
    req_files: list[str] = field(default_factory=list)
    req_texts: list[str] = field(default_factory=list)
    editable_pkgs: list[str] = field(default_factory=list)
    node_workdir: str = "."
    node_install_dir: str = "."
    node_is_monorepo: bool = False
    node_pm: Literal["npm", "pnpm", "yarn"] = "npm"
    node_has_build: bool = False
    node_root_has_build: bool = False
    node_spa_output_dir: str | None = None
    uses_sqlite: bool = False
    has_prisma: bool = False
    node_deps: dict[str, str] = field(default_factory=dict)
    next_config_text: str = ""
    has_astro_ssr: bool = False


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
    if (pkg_dir / "pnpm-lock.yaml").is_file() or (pkg_dir / "pnpm-workspace.yaml").is_file():
        node_pm = "pnpm"
    elif (pkg_dir / "yarn.lock").is_file():
        node_pm = "yarn"
    elif (pkg_dir / "package-lock.json").is_file():
        node_pm = "npm"

    if node_pm is None:
        pm_field = str(pkg_data.get("packageManager", "")).lower()
        if pm_field.startswith("pnpm"):
            node_pm = "pnpm"
        elif pm_field.startswith("yarn"):
            node_pm = "yarn"
        elif pm_field.startswith("npm"):
            node_pm = "npm"

    if node_pm is None:
        for d in search_dirs[1:]:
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
        pm_field = str(root_pkg_data.get("packageManager", "")).lower()
        if pm_field.startswith("pnpm"):
            node_pm = "pnpm"
        elif pm_field.startswith("yarn"):
            node_pm = "yarn"
        elif pm_field.startswith("npm"):
            node_pm = "npm"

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
    node_is_monorepo = (
        has_pnpm_workspace
        or has_pkg_workspaces
        or uses_workspace_protocol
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


def _is_dev_or_test_req(rel_posix: str) -> bool:
    low = rel_posix.lower()
    fname = low.rsplit("/", 1)[-1]
    return any(
        tok in fname
        for tok in ("-dev", "_dev", "-test", "_test", "-lint", "_lint", "-doc", "_doc", "dev-", "test-")
    ) or any(part in {"tests", "test", "docs", "dev"} for part in low.split("/")[:-1])


def _extract_top_level_python_imports(source: str) -> set[str]:
    mods: set[str] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return mods
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0].strip()
                if top:
                    mods.add(top)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".", 1)[0].strip()
            if top:
                mods.add(top)
    return mods


def _infer_python_packages(
    repo_dir: Path,
    files: list[Path],
    top_imports: set[str],
) -> list[str]:
    if not top_imports:
        return []
    stdlib: frozenset[str] = getattr(sys, "stdlib_module_names", frozenset())
    local_names: set[str] = set()
    for f in files:
        rel = f.relative_to(repo_dir)
        if rel.parts:
            local_names.add(rel.parts[0].removesuffix(".py"))
        if f.suffix == ".py":
            local_names.add(f.stem)
        if f.name == "__init__.py" and f.parent != repo_dir:
            local_names.add(f.parent.name)

    pkgs: list[str] = []
    seen: set[str] = set()
    for mod in sorted(top_imports):
        if mod in stdlib or mod in local_names or mod.startswith("_"):
            continue
        pkg = IMPORT_TO_PYPI.get(mod)
        if pkg is None and re.fullmatch(r"[a-z][a-z0-9_-]{1,32}", mod):
            pkg = mod
        if pkg and pkg not in seen:
            seen.add(pkg)
            pkgs.append(pkg)
            if pkg == "fastapi" and "uvicorn" not in seen:
                seen.add("uvicorn")
                pkgs.append("uvicorn")
    return pkgs[:25]


def _inspect_compose_file(repo_dir: Path) -> tuple[bool, int, int, bool]:
    """Return (has_compose, total_services, app_services, has_mosquitto)."""
    compose_path: Path | None = None
    for cand in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        p = repo_dir / cand
        if p.is_file():
            compose_path = p
            break
    if compose_path is None:
        return False, 0, 0, False

    try:
        parsed = yaml.safe_load(_read_text_safe(compose_path))
    except Exception:
        return True, 0, 0, False
    if not isinstance(parsed, dict):
        return True, 0, 0, False
    services = parsed.get("services")
    if not isinstance(services, dict) or not services:
        return True, 0, 0, False

    infra_tokens = ("postgres", "mysql", "mariadb", "redis", "mongo", "mosquitto", "rabbitmq", "kafka", "zookeeper", "minio", "traefik", "caddy")
    total = 0
    app_count = 0
    has_mosq = False
    for svc_name, svc_cfg in services.items():
        if not isinstance(svc_cfg, dict):
            continue
        total += 1
        img = str(svc_cfg.get("image") or "").lower()
        name_l = str(svc_name).lower()
        if "mosquitto" in img or "mosquitto" in name_l or "mqtt" in name_l:
            has_mosq = True
        has_build = "build" in svc_cfg
        is_pure_infra = (not has_build) and any(tok in img or tok == name_l for tok in infra_tokens)
        if not is_pure_infra:
            app_count += 1
    return True, total, app_count, has_mosq


def _detect_python_version_hint(
    repo_dir: Path,
    req_texts: list[str],
    requires_python: str,
) -> str:
    for fname in (".python-version", "runtime.txt"):
        p = repo_dir / fname
        if p.is_file():
            txt = _read_text_safe(p, 256).strip().lower()
            m = re.search(r"3\.(9|10|11|12|13)", txt)
            if m:
                minor = int(m.group(1))
                if minor <= 10:
                    return "3.10"
                if minor == 11:
                    return "3.11"
                return "3.12"

    rp = (requires_python or "").replace(" ", "")
    if rp:
        if "<3.12" in rp or "==3.11" in rp or "~=3.11" in rp:
            return "3.11"
        if "<3.11" in rp or "==3.10" in rp or "~=3.10" in rp:
            return "3.10"
        if ">=3.12" in rp or ">=3.13" in rp:
            return "3.12"

    combined = "\n".join(req_texts).lower()
    if re.search(r"numpy\s*(?:==|>=)\s*2\.[456]", combined):
        return "3.12"
    if re.search(r"tensorflow\s*(?:==|<=)\s*2\.1[0-5]\b", combined):
        return "3.11"
    return "3.12"


def _parse_pep508_name(spec: str) -> str:
    cleaned = spec.strip().split(";", 1)[0].strip()
    m = re.match(r"^([A-Za-z0-9_.-]+)", cleaned)
    return m.group(1).lower().replace("_", "-") if m else ""


def _parse_pyproject_toml(path: Path) -> tuple[set[str], dict[str, str], Literal["pip", "uv", "poetry"], bool, str]:
    deps: set[str] = set()
    scripts: dict[str, str] = {}
    tool_hint: Literal["pip", "uv", "poetry"] = "pip"
    has_build = False
    requires_python = ""

    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return deps, scripts, tool_hint, has_build, requires_python

    raw_proj = data.get("project")
    project: dict[str, Any] = raw_proj if isinstance(raw_proj, dict) else {}
    if isinstance(project.get("requires-python"), str):
        requires_python = project["requires-python"].strip()
    raw_tool = data.get("tool")
    tool: dict[str, Any] = raw_tool if isinstance(raw_tool, dict) else {}
    raw_poetry = tool.get("poetry")
    poetry: dict[str, Any] = raw_poetry if isinstance(raw_poetry, dict) else {}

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

    if tool_hint != "poetry" and "uv" in tool:
        tool_hint = "uv"

    has_build = bool(project or poetry or data.get("build-system"))
    return deps, scripts, tool_hint, has_build, requires_python


def _parse_cargo_toml(path: Path) -> tuple[str | None, bool, set[str]]:
    deps: set[str] = set()
    bin_name: str | None = None
    has_bin = False
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return bin_name, has_bin, deps

    bins = data.get("bin")
    if isinstance(bins, list) and bins:
        has_bin = True
        first_bin = bins[0]
        if isinstance(first_bin, dict) and isinstance(first_bin.get("name"), str):
            bin_name = first_bin["name"].strip()

    if (path.parent / "src" / "main.rs").is_file() or (path.parent / "src" / "bin").is_dir():
        has_bin = True

    if not bin_name:
        pkg = data.get("package")
        if isinstance(pkg, dict) and isinstance(pkg.get("name"), str):
            bin_name = pkg["name"].strip()

    for section in ("dependencies", "dev-dependencies"):
        sec = data.get(section)
        if isinstance(sec, dict):
            for k in sec.keys():
                deps.add(str(k).strip().lower())

    return bin_name, has_bin, deps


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

        has_runnable_script = any(k in scripts for k in ("start", "dev", "build", "preview")) or (
            isinstance(data.get("main"), str)
            and bool(
                {k.lower() for k in deps.keys()}
                & {"discord.js", "telegraf", "grammy", "node-telegram-bot-api", "@slack/bolt", "bullmq", "bull", "agenda", "bree"}
            )
        )
        if not has_runnable_script:
            continue

        score = 0
        if "next" in deps or "nuxt" in deps or "@remix-run/node" in deps or "@sveltejs/kit" in deps:
            score += 50
        elif "vite" in deps or "react-scripts" in deps or "astro" in deps:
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


def _first_line(path: Path) -> str:
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            cleaned = line.strip()
            if cleaned and not cleaned.startswith("#"):
                return cleaned
    except OSError:
        return ""
    return ""


def _detect_runtime_versions(repo_dir: Path) -> dict[str, str]:
    versions: dict[str, str] = {}

    ruby = _first_line(repo_dir / ".ruby-version")
    if ruby:
        versions["ruby"] = ruby.lstrip("ruby-").strip()

    node = _first_line(repo_dir / ".nvmrc") or _first_line(repo_dir / ".node-version")
    if node:
        versions["node"] = node.lstrip("v").strip()

    global_json = repo_dir / "global.json"
    if global_json.is_file():
        try:
            data = json.loads(_read_text_safe(global_json) or "{}")
            sdk = data.get("sdk") if isinstance(data, dict) else None
            if isinstance(sdk, dict) and sdk.get("version"):
                versions["dotnet"] = str(sdk["version"])
        except json.JSONDecodeError:
            pass

    pom = repo_dir / "pom.xml"
    if pom.is_file():
        text = _read_text_safe(pom)
        for pattern in (
            r"<java\.version>\s*([^<\s]+)\s*</java\.version>",
            r"<maven\.compiler\.(?:source|release)>\s*([^<\s]+)\s*</maven\.compiler\.(?:source|release)>",
        ):
            match = re.search(pattern, text)
            if match:
                versions["java"] = match.group(1).strip()
                break

    gradle = repo_dir / "build.gradle"
    gradle_kts = repo_dir / "build.gradle.kts"
    for candidate in (gradle, gradle_kts):
        if not candidate.is_file():
            continue
        text = _read_text_safe(candidate)
        match = re.search(r"JavaLanguageVersion\.of\(\s*['\"]?(\d+)", text)
        if not match:
            match = re.search(r"(?:sourceCompatibility|targetCompatibility)\s*=\s*['\"]?(\d+)", text)
        if match:
            versions["java"] = match.group(1)
            break

    composer = repo_dir / "composer.json"
    if composer.is_file():
        try:
            data = json.loads(_read_text_safe(composer) or "{}")
            php = data.get("require", {}).get("php") if isinstance(data, dict) else None
            if isinstance(php, str):
                versions["php"] = php
        except json.JSONDecodeError:
            pass

    mix = repo_dir / "mix.exs"
    if mix.is_file():
        match = re.search(r"elixir:\s*[\"']([^\"']+)", _read_text_safe(mix))
        if match:
            versions["elixir"] = match.group(1)

    pubspec = repo_dir / "pubspec.yaml"
    if pubspec.is_file():
        match = re.search(r"^\s*sdk:\s*[\"']?([^\"'\n]+)", _read_text_safe(pubspec), re.M)
        if match:
            versions["dart"] = match.group(1).strip()

    deno = repo_dir / "deno.json"
    if not deno.is_file():
        deno = repo_dir / "deno.jsonc"
    if deno.is_file():
        match = re.search(r"[\"']?version[\"']?\s*:\s*[\"']([^\"']+)", _read_text_safe(deno))
        if match:
            versions["deno"] = match.group(1)

    return versions


def _scan_repo_capabilities(
    repo_dir: Path,
    files: list[Path],
) -> _RepoCapabilities:
    caps = _RepoCapabilities()
    package_jsons: list[tuple[Path, dict]] = []
    has_uv_lock = (repo_dir / "uv.lock").is_file()
    has_poetry_lock = (repo_dir / "poetry.lock").is_file()
    caps.has_env_example = any((repo_dir / c).is_file() for c in ENV_EXAMPLE_CANDIDATES)
    has_compose, compose_total, compose_apps, compose_mosq = _inspect_compose_file(repo_dir)
    caps.has_compose_file = has_compose
    caps.compose_services_count = compose_total
    caps.compose_app_services_count = compose_apps
    if compose_mosq:
        caps.has_mosquitto = True

    non_mobile_java = False
    mobile_java = False
    for f in files:
        rel = f.relative_to(repo_dir)
        rel_posix = rel.as_posix()
        name = f.name
        top_part = rel.parts[0].lower() if rel.parts else ""

        if name == "mosquitto.conf" or name.endswith(".mosquitto.conf"):
            caps.has_mosquitto = True

        low_name = name.lower()
        if low_name.endswith((".db", ".sqlite", ".sqlite3")):
            caps.uses_sqlite = True
        if name == "schema.prisma":
            caps.has_prisma = True
            if re.search(r"""provider\s*=\s*["']sqlite["']""", _read_text_safe(f), re.IGNORECASE):
                caps.uses_sqlite = True
        if name in {"next.config.js", "next.config.mjs", "next.config.cjs", "next.config.ts"}:
            caps.next_config_text = _read_text_safe(f)
        if name in {"astro.config.mjs", "astro.config.ts", "astro.config.js"}:
            astro_txt = _read_text_safe(f)
            if "@astrojs/node" in astro_txt or "@astrojs/vercel" in astro_txt or "@astrojs/netlify" in astro_txt or "@astrojs/cloudflare" in astro_txt or re.search(r"""output\s*:\s*["']server["']""", astro_txt):
                caps.has_astro_ssr = True

        if name in {"Gemfile", "Rakefile", "config.ru"} or name == ".ruby-version":
            caps.has_ruby = True
        if name == "composer.json" or name == "artisan":
            caps.has_php = True
        if name in {"pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"} or f.suffix == ".java":
            if top_part in {"android", "ios"} or "android" in rel.parts[:-1]:
                mobile_java = True
            else:
                non_mobile_java = True
        if f.suffix in {".csproj", ".fsproj", ".vbproj"} or name == "global.json" or f.suffix == ".sln":
            caps.has_dotnet = True
        if name == "mix.exs":
            caps.has_elixir = True
        if name in {"deno.json", "deno.jsonc", "deno.lock"}:
            caps.has_deno = True
        if name in {"bun.lockb", "bun.lock"}:
            caps.has_bun = True
        if name == "build.sbt":
            caps.has_scala = True
        if name == "pubspec.yaml":
            caps.has_dart = True

        if name == "go.mod":
            caps.has_go = True

        if name == "Cargo.toml":
            caps.has_rust = True
            bin_name, has_bin, cargo_deps = _parse_cargo_toml(f)
            if has_bin and (rel.parent == Path(".") or not caps.rust_has_bin):
                caps.rust_has_bin = True
                caps.rust_bin_name = bin_name
                caps.rust_workdir = "." if rel.parent == Path(".") else rel.parent.as_posix()
            elif not caps.rust_has_bin and (rel.parent == Path(".") or caps.rust_bin_name is None):
                caps.rust_bin_name = bin_name
            caps.rust_deps.update(cargo_deps)
            if cargo_deps & {"actix-web", "axum", "rocket", "warp", "tide", "poem", "hyper", "salvo"}:
                caps.rust_is_web = True

        if name == "manage.py":
            txt_l = _read_text_safe(f).lower()
            if "django" in txt_l:
                caps.has_django = True
                caps.has_python = True

        is_req_candidate = (
            name == "requirements.txt"
            or (name.startswith("requirements") and name.endswith(".txt"))
            or (rel.parent.name == "requirements" and f.suffix == ".txt")
        )
        if is_req_candidate and not _is_dev_or_test_req(rel_posix):
            caps.has_python = True
            caps.has_python_manifest = True
            caps.req_files.append(rel_posix)
            caps.pyproject_dirs.add(rel.parent.as_posix())
            raw_req = _read_text_safe(f)
            caps.req_texts.append(raw_req)
            content_lower = raw_req.lower()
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
                pp_deps, pp_scripts, pp_tool, pp_build, pp_req_py = _parse_pyproject_toml(f)
                if pp_req_py and not caps.python_requires_raw:
                    caps.python_requires_raw = pp_req_py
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
            if not any(part.lower() in SKIP_PYTHON_DIRS for part in rel.parts[:-1]):
                caps.python_top_imports.update(_extract_top_level_python_imports(txt))
            if "sqlite3.connect(" in txt or "sqlite:///" in txt or "aiosqlite" in txt:
                caps.uses_sqlite = True
            if "paho.mqtt" in txt:
                caps.has_mosquitto = True
            if re.search(r"^\s*(import|from)\s+(tensorflow|keras|torch|transformers)\b", txt, re.M):
                caps.has_ml = True
            if re.search(r"^\s*(import|from)\s+streamlit\b", txt, re.M):
                caps.has_streamlit = True
            if re.search(r"^\s*(import|from)\s+gradio\b", txt, re.M):
                caps.has_gradio = True
            if "FastAPI(" in txt or "Starlette(" in txt or "Litestar(" in txt:
                caps.has_fastapi = True
            if "Flask(" in txt or "Quart(" in txt:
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
            if "better-sqlite3" in txt or "sqlite3" in txt:
                caps.uses_sqlite = True

    if caps.python_deps & {"tensorflow", "keras", "torch", "pytorch", "transformers"}:
        caps.has_ml = True
    if "django" in caps.python_deps:
        caps.has_django = True
    if "streamlit" in caps.python_deps:
        caps.has_streamlit = True
    if "gradio" in caps.python_deps:
        caps.has_gradio = True
    if "flask" in caps.python_deps or "quart" in caps.python_deps:
        caps.has_flask = True
    if "fastapi" in caps.python_deps or "starlette" in caps.python_deps or "litestar" in caps.python_deps:
        caps.has_fastapi = True
    if caps.python_deps & {"aiosqlite", "sqlite-utils"}:
        caps.uses_sqlite = True
    if caps.has_pyproject and has_poetry_lock:
        caps.python_tool = "poetry"
    elif caps.has_pyproject and has_uv_lock and caps.python_tool != "poetry":
        caps.python_tool = "uv"

    caps.python_version_hint = _detect_python_version_hint(
        repo_dir,
        caps.req_texts,
        caps.python_requires_raw,
    )
    if caps.has_python and not caps.has_python_manifest:
        caps.inferred_python_packages = _infer_python_packages(
            repo_dir,
            files,
            caps.python_top_imports,
        )

    selected_pkg = _select_primary_package_json(repo_dir, package_jsons)
    if selected_pkg is not None:
        pkg_path, pkg_data = selected_pkg
        caps.has_node = True
        caps.node_deps = {
            **{str(k): str(v) for k, v in (pkg_data.get("dependencies") or {}).items()},
            **{str(k): str(v) for k, v in (pkg_data.get("devDependencies") or {}).items()},
        }
        if {k.lower() for k in caps.node_deps.keys()} & {"better-sqlite3", "sqlite3", "sql.js", "@libsql/client"}:
            caps.uses_sqlite = True
        (
            caps.node_workdir,
            caps.node_install_dir,
            caps.node_is_monorepo,
            caps.node_pm,
            caps.node_has_build,
            caps.node_root_has_build,
        ) = _detect_node_setup(repo_dir, pkg_path, pkg_data)

    if non_mobile_java or (mobile_java and not caps.has_node and not caps.has_python and not caps.has_go and not caps.has_rust):
        caps.has_java = True

    caps.runtime_versions = _detect_runtime_versions(repo_dir)
    return caps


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
    has_ruby: bool = False,
    has_php: bool = False,
    has_java: bool = False,
    has_dotnet: bool = False,
    has_elixir: bool = False,
    has_deno: bool = False,
    has_bun: bool = False,
    has_scala: bool = False,
    has_dart: bool = False,
) -> list[str]:
    badges: list[str] = []
    if has_c:
        badges.append("C")
    if has_go:
        badges.append("Go")
    if has_rust:
        badges.append("Rust")
    if has_java:
        badges.append("Java")
    if has_dotnet:
        badges.append(".NET")
    if has_ruby:
        badges.append("Ruby")
    if has_php:
        badges.append("PHP")
    if has_elixir:
        badges.append("Elixir")
    if has_scala:
        badges.append("Scala")
    if has_dart:
        badges.append("Dart")
    if has_deno:
        badges.append("Deno")
    if has_bun:
        badges.append("Bun")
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
