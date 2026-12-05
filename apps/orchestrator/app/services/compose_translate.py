"""Safe-subset docker-compose translation into BranchBox service specs.

BranchBox runs one supervisor-managed sandbox per branch. Full Compose
orchestration (depends_on ordering, networks, volumes) is intentionally out
of scope; this module translates only the security-safe subset of Compose
services that can be represented as a single supervisor program list:

* services declared with an ``image`` or a ``build`` context,
* ``command`` (string or list),
* ``environment`` (mapping or ``KEY=VALUE`` list),
* ``ports`` / ``expose`` for container ports,
* ``working_dir`` relative to the build context,
* infra services (databases/brokers) are skipped: they are owned by the
  ephemeral backing-service layer and MQTT brokers.

Anything security-sensitive or orchestration-heavy marks the service
unsupported instead of guessing.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from app.schemas import ServiceKind, ServiceSpec, validate_safe_relpath

COMPOSE_FILE_NAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")

_COMPOSE_INFRA_SERVICE_NAMES = frozenset(
    {
        "postgres",
        "postgresql",
        "mysql",
        "mariadb",
        "mongo",
        "mongodb",
        "redis",
        "cache",
        "db",
        "database",
        "broker",
        "mosquitto",
        "mqtt",
        "rabbitmq",
        "kafka",
        "zookeeper",
        "minio",
        "traefik",
        "caddy",
        "nginx-proxy",
        "proxy",
    }
)

_COMPOSE_UNSAFE_KEYS = frozenset(
    {
        "privileged",
        "cap_add",
        "cap_drop",
        "devices",
        "pid",
        "ipc",
        "network_mode",
        "security_opt",
        "gpus",
        "runtime",
        "userns",
        "secrets",
        "configs",
        "extra_hosts",
        "volumes_from",
    }
)

_WEB_KINDS = frozenset({"node_web", "python_web", "go_web", "rust_web", "static_web"})


def _is_infra_service(svc_name: str, svc_cfg: dict[str, Any]) -> bool:
    if not isinstance(svc_cfg, dict):
        return False
    if str(svc_cfg.get("image") or "").strip():
        image = str(svc_cfg["image"]).lower()
        tokens = (
            "postgres",
            "postgresql",
            "mysql",
            "mariadb",
            "mongo",
            "mongodb",
            "redis",
            "cache",
            "broker",
            "mosquitto",
            "mqtt",
            "rabbitmq",
            "kafka",
            "zookeeper",
            "minio",
            "traefik",
            "caddy",
            "nginx-proxy",
        )
        if any(tok and (tok in image or tok == svc_name) for tok in tokens):
            return True
    return str(svc_name).lower() in _COMPOSE_INFRA_SERVICE_NAMES and not svc_cfg.get("build")


def compose_unsupported_reasons(svc_name: str, svc_cfg: dict[str, Any]) -> list[str]:
    """Return security/orchestration reasons why a compose service cannot run."""
    if not isinstance(svc_cfg, dict):
        return [f"Compose service '{svc_name}' has an invalid definition."]
    reasons: list[str] = []
    for key in sorted(_COMPOSE_UNSAFE_KEYS):
        value = svc_cfg.get(key)
        if value is None or value is False or value == "" or value == [] or value == {} or value == 0:
            continue
        reasons.append(f"Compose service '{svc_name}' uses unsupported security-sensitive '{key}'.")
    if str(svc_cfg.get("network_mode") or "").lower() == "host":
        reasons.append(f"Compose service '{svc_name}' requests disallowed 'network_mode: host'.")
    volumes = svc_cfg.get("volumes")
    if isinstance(volumes, list):
        for vol in volumes:
            if isinstance(vol, str) and ":" in vol:
                host_part = vol.split(":", 1)[0].strip()
                if "/var/run/docker.sock" in vol:
                    reasons.append(f"Compose service '{svc_name}' mounts Docker socket, which is disallowed.")
                elif host_part.startswith(("/", "./", "../", "~", "$")):
                    reasons.append(
                        f"Compose service '{svc_name}' binds host path '{host_part}'; only anonymous/ephemeral volumes run inside sandboxes."
                    )
    depends_on = svc_cfg.get("depends_on")
    if depends_on is not None:
        dep_names: list[str] = []
        if isinstance(depends_on, dict):
            dep_names = [str(k) for k in depends_on.keys()]
        elif isinstance(depends_on, list):
            dep_names = [str(v) for v in depends_on if isinstance(v, str)]
        for dep in dep_names:
            if dep.strip().lower() in _COMPOSE_INFRA_SERVICE_NAMES:
                continue
            reasons.append(f"Compose service '{svc_name}' uses unsupported 'depends_on: {dep}'.")
    return reasons


def _container_cwd(context_rel: str, working_dir: str) -> str:
    base = "/app"
    if context_rel and context_rel not in {".", "./"}:
        norm = validate_safe_relpath(context_rel, field_name="compose.build.context") or "."
        base = "/app" if norm == "." else f"/app/{norm}"
    wd = (working_dir or "").strip().lstrip("/")
    if not wd or wd == ".":
        return base
    return f"{base}/{wd}"


def _normalize_cmd(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        argv = [str(part) for part in raw if str(part).strip()]
        if not argv:
            return None
        return shlex.join(argv)
    text = str(raw).strip()
    return text or None


def _default_node_cmd(context_dir: Path) -> str:
    pkg_path = context_dir / "package.json"
    pm = "npm"
    if (context_dir / "pnpm-lock.yaml").is_file() or (context_dir / "pnpm-workspace.yaml").is_file():
        pm = "pnpm"
    elif (context_dir / "yarn.lock").is_file():
        pm = "yarn"
    if pkg_path.is_file():
        try:
            data = json.loads(pkg_path.read_text(encoding="utf-8", errors="ignore") or "{}")
            scripts = data.get("scripts") if isinstance(data, dict) else None
            scripts = scripts if isinstance(scripts, dict) else {}
            for key in ("start", "dev", "serve", "serve:dev", "start:dev", "start:prod"):
                script = scripts.get(key)
                if isinstance(script, str) and script.strip():
                    if key in {"start", "serve"}:
                        return f"{pm} start"
                    if key == "dev":
                        return f"{pm} run dev"
                    return f"{pm} run {key}"
        except (json.JSONDecodeError, OSError):
            pass
    return "npm start"


def _default_python_cmd(context_dir: Path, port: int = 8000) -> str:
    import re

    if (context_dir / "manage.py").is_file():
        return f"python3 -u manage.py migrate --noinput && python3 -u manage.py runserver 0.0.0.0:${{PORT:-{port}}}"
    for cand in ("main.py", "app.py", "server.py", "api.py", "wsgi.py", "asgi.py"):
        fpath = context_dir / cand
        if not fpath.is_file():
            continue
        try:
            txt = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        mod = cand[:-3]
        if any(tok in txt for tok in ("FastAPI(", "Starlette(", "Litestar(")):
            m = re.search(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:FastAPI|Starlette|Litestar)\(", txt, re.M)
            var_name = m.group(1) if m else "app"
            return f"uvicorn {mod}:{var_name} --host 0.0.0.0 --port ${{PORT:-{port}}}"
        if "Flask(" in txt or "Quart(" in txt:
            m = re.search(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:Flask|Quart)\(", txt, re.M)
            var_name = m.group(1) if m else "app"
            return f"flask --app {mod}:{var_name} run --host 0.0.0.0 --port ${{PORT:-{port}}}"
        if "streamlit" in txt:
            return (
                f"streamlit run {cand} --server.address 0.0.0.0 --server.port ${{PORT:-{port}}} "
                f"--server.headless true --server.enableCORS false "
                f"--server.enableXsrfProtection false --browser.gatherUsageStats false"
            )
        return f"python3 -u {cand}"
    return f"uvicorn main:app --host 0.0.0.0 --port ${{PORT:-{port}}}"


def _default_service_cmd_for_kind(kind: ServiceKind, context_dir: Path | None, *, image: str = "", port: int = 3000) -> tuple[str, str | None]:
    if context_dir is not None:
        if kind == "node_web" or (context_dir / "package.json").is_file():
            return _default_node_cmd(context_dir), None
        if kind == "python_web" or (context_dir / "requirements.txt").is_file() or (context_dir / "pyproject.toml").is_file():
            return _default_python_cmd(context_dir, port=port), None
        if kind == "go_web" or (context_dir / "go.mod").is_file():
            return "/usr/local/bin/bb-go-app", "go build -o /usr/local/bin/bb-go-app ."
        if kind == "rust_web" or (context_dir / "Cargo.toml").is_file():
            return "/usr/local/bin/bb-rust-app", "cargo build --release"
        if (context_dir / "Gemfile").is_file():
            return f"bundle exec rails server -b 0.0.0.0 -p ${{PORT:-{port}}} || bundle exec rackup -o 0.0.0.0 -p ${{PORT:-{port}}}", None
        if (context_dir / "composer.json").is_file():
            if (context_dir / "artisan").is_file():
                return f"php artisan serve --host=0.0.0.0 --port=${{PORT:-{port}}}", None
            return f"php -S 0.0.0.0:${{PORT:-{port}}} -t public || php -S 0.0.0.0:${{PORT:-{port}}}", None
    if _image_has(image.lower(), "nginx", "caddy", "httpd"):
        return "nginx -g 'daemon off;'", None
    return "sh -c 'sleep infinity'", None


def _image_has(img: str, *tokens: str) -> bool:
    img_clean = img.split("/")[0].split(":")[0].lower()
    return any(tok in img or tok in img_clean for tok in tokens)


def _context_has_python(context_dir: Path | None) -> bool:
    if context_dir is None or not context_dir.is_dir():
        return False
    for marker in ("requirements.txt", "pyproject.toml", "setup.py", "Pipfile", "main.py", "app.py", "server.py", "manage.py"):
        if (context_dir / marker).is_file():
            return True
    return False


def _compose_kind(
    *,
    has_build: bool,
    image: str,
    context_dir: Path | None,
    build_ctx_has_pkg: bool,
    caps: Any,
) -> ServiceKind:
    img = image.lower()
    if has_build:
        if build_ctx_has_pkg or _image_has(img, "node", "next", "vite", "bun", "npm"):
            return "node_web"
        if _context_has_python(context_dir) or _image_has(img, "python", "uvicorn", "gunicorn", "fastapi", "flask", "django"):
            return "python_web"
        if (context_dir is not None and (context_dir / "go.mod").is_file()) or _image_has(img, "golang", "go"):
            return "go_web"
        if (context_dir is not None and (context_dir / "Cargo.toml").is_file()) or _image_has(img, "rust"):
            return "rust_web"
        if context_dir is not None and caps.has_c:
            return "c_binary"
        if _image_has(img, "java", "jetty", "tomcat", "wildfly"):
            return "custom"
    if not has_build:
        if "nginx" in img or "caddy" in img or "httpd" in img or "traefik" in img:
            return "static_web"
        if _image_has(img, "node", "next", "vite", "bun", "npm"):
            return "node_web"
        if _image_has(img, "python", "uvicorn", "gunicorn", "fastapi", "flask", "django"):
            return "python_web"
        if _image_has(img, "golang", "go"):
            return "go_web"
        if _image_has(img, "rust"):
            return "rust_web"
        if _image_has(img, "java", "jetty", "tomcat", "wildfly"):
            return "custom"
        if _image_has(img, "php", "php-fpm"):
            return "custom"
        if _image_has(img, "ruby"):
            return "custom"
    return "custom"


_INFRA_URL_KEYS = frozenset({"DATABASE_URL", "REDIS_URL", "MONGO_URL", "MONGODB_URL", "MYSQL_URL"})


def _compose_env(svc_cfg: dict[str, Any], *, infra_names: set[str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    raw = svc_cfg.get("environment")
    if isinstance(raw, dict):
        for key, value in raw.items():
            env[str(key)] = "" if value is None else str(value)
    elif isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, str) or "=" not in entry:
                continue
            key, val = entry.split("=", 1)
            env[key.strip()] = val.strip()
    if infra_names:
        for key in list(env):
            if key.upper() in _INFRA_URL_KEYS:
                val_lower = env[key].lower()
                if any(f"@{host}:" in val_lower or f"//{host}:" in val_lower or f"@{host}/" in val_lower for host in infra_names):
                    del env[key]
    return env


def _compose_ports(svc_cfg: dict[str, Any]) -> tuple[int | None, list[int]]:
    """Return (primary container port, extra container ports)."""
    ports: list[Any] = []
    raw_ports = svc_cfg.get("ports")
    if isinstance(raw_ports, (list, tuple)):
        ports = [p for p in raw_ports if isinstance(p, (str, int))]
    elif isinstance(raw_ports, (str, int)):
        text = str(raw_ports).strip()
        ports = [text] if text else []
    expose = svc_cfg.get("expose")
    extra: list[int] = []
    if isinstance(expose, (list, tuple)):
        for entry in expose:
            if isinstance(entry, (int, str)):
                try:
                    extra.append(int(str(entry).split("/")[0]))
                except (ValueError, TypeError):
                    continue
    ordered: list[int] = []
    seen: set[int] = set()
    entries = [str(p) for p in ports] + [str(p) for p in extra]
    for entry in entries:
        text = entry.strip()
        if not text:
            continue
        if "/" in text:
            text = text.split("/", 1)[0]
        container_part = text.split(":")[-1].strip()
        try:
            port = int(container_part)
        except ValueError:
            continue
        if port in seen:
            continue
        seen.add(port)
        ordered.append(port)
    return (ordered[0] if ordered else None), ordered[1:]


def _contained(repo_dir: Path, rel_path: str) -> Path | None:
    cleaned = (rel_path or ".").strip() or "."
    if cleaned in {".", "./"}:
        return repo_dir.resolve()
    try:
        norm = validate_safe_relpath(cleaned, field_name="compose.build.context") or "."
    except ValueError:
        return None
    if norm == ".":
        return repo_dir.resolve()
    resolved = (repo_dir.resolve() / norm).resolve()
    if not resolved.is_relative_to(repo_dir.resolve()):
        return None
    return resolved


def _compose_service_name(raw: str, existing: set[str]) -> str:
    cleaned = raw.lower().replace(" ", "_")
    cleaned = "".join(ch if (ch.isalnum() or ch in {"_", "-"}) else "_" for ch in cleaned)
    cleaned = cleaned.strip("_-") or "service"
    candidate = cleaned[:56]
    idx = 2
    while candidate in existing:
        candidate = f"{cleaned[:50]}_{idx}"
        idx += 1
    existing.add(candidate)
    return candidate


def compose_to_services(
    repo_dir: Path,
    *,
    services_map: dict[str, Any],
    caps: Any,
) -> tuple[list[ServiceSpec], list[str]]:
    """Translate a Compose service map into a safe supervisor service list."""
    services: list[ServiceSpec] = []
    reasons: list[str] = []
    seen_service_names: set[str] = set()

    infra_names: set[str] = {
        str(name).strip().lower()
        for name, cfg in services_map.items()
        if isinstance(cfg, dict) and not cfg.get("build") and _is_infra_service(str(name), cfg)
    }

    for svc_name, svc_cfg in services_map.items():
        if not isinstance(svc_cfg, dict):
            reasons.append(f"Compose service '{svc_name}' has an invalid definition and was skipped.")
            continue
        blocked = compose_unsupported_reasons(svc_name, svc_cfg)
        if blocked:
            reasons.extend(blocked)
            continue
        if not svc_cfg.get("build") and _is_infra_service(svc_name, svc_cfg):
            continue

        has_build = bool(svc_cfg.get("build"))
        image = str(svc_cfg.get("image") or "")
        build_context_rel = "."
        context_dir: Path | None = None
        build_ctx_has_pkg = False
        if has_build:
            build_cfg = svc_cfg["build"]
            if isinstance(build_cfg, str):
                build_cfg = {"context": build_cfg}
            context_rel = str((build_cfg or {}).get("context") or ".").strip() if isinstance(build_cfg, dict) else "."
            build_context_rel = context_rel or "."
            build_ctx = _contained(repo_dir, build_context_rel)
            if build_ctx is None:
                reasons.append(f"Compose service '{svc_name}' build context escapes the repository clone.")
                continue
            context_dir = build_ctx
            build_ctx_has_pkg = (build_ctx / "package.json").is_file()

        kind = _compose_kind(
            has_build=has_build,
            image=image,
            context_dir=context_dir,
            build_ctx_has_pkg=build_ctx_has_pkg,
            caps=caps,
        )
        if str(svc_name).lower() in _COMPOSE_INFRA_SERVICE_NAMES and not has_build:
            continue

        port, extra_ports = _compose_ports(svc_cfg)
        build_cmd: str | None = None
        cmd = _normalize_cmd(svc_cfg.get("command"))
        if cmd is None:
            eff_port = port or (3000 if kind == "node_web" else 8000)
            cmd, build_cmd = _default_service_cmd_for_kind(
                kind,
                context_dir,
                image=image,
                port=eff_port,
            )

        env = _compose_env(svc_cfg, infra_names=infra_names)
        web_kind = kind in _WEB_KINDS
        is_primary_web = web_kind and port is not None and not any(s.is_primary_web for s in services)
        if port is not None and web_kind and "PORT" not in env:
            env = {**env, "PORT": str(port)}

        working_dir = str(svc_cfg.get("working_dir") or ".")
        if has_build and context_dir is not None:
            cwd = _container_cwd(build_context_rel, working_dir)
        else:
            cwd = _container_cwd(".", working_dir)

        final_name = _compose_service_name(svc_name, seen_service_names)
        services.append(
            ServiceSpec(
                name=final_name,
                cmd=cmd,
                cwd=cwd,
                build_cmd=build_cmd,
                port=port,
                secondary_ports=extra_ports,
                priority=40 if is_primary_web else (35 if web_kind else 30),
                is_primary_web=is_primary_web,
                requires_broker=False,
                kind=kind,
                env=env,
            )
        )

    if (
        services
        and any(s.kind != "broker" for s in services)
        and getattr(caps, "has_mosquitto", False)
        and not any(s.kind == "broker" for s in services)
    ):
        broker_name = _compose_service_name("mosquitto", seen_service_names)
        services.append(
            ServiceSpec(
                name=broker_name,
                cmd="/usr/sbin/mosquitto -c /etc/mosquitto/branchbox.conf",
                cwd="/app",
                port=1883,
                secondary_ports=[9001],
                priority=10,
                is_primary_web=False,
                requires_broker=True,
                kind="broker",
            )
        )

    return services, reasons
