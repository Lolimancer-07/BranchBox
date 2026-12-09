#!/usr/bin/env python3
"""Resilient Python package installer for BranchBox sandbox image builds."""
import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

PIP_BASE = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--prefer-binary"]
SPEC_SPLIT_RE = re.compile(r"^([A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?)\s*(?:==|>=|<=|~=|!=|<|>|===).+$")


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("UV_CACHE_DIR", "/root/.cache/uv")
    env["UV_LINK_MODE"] = "copy"
    # Even "0" disables pip caching. The prewarmed base sets this variable.
    env.pop("PIP_NO_CACHE_DIR", None)
    env.setdefault("PIP_CACHE_DIR", "/root/.cache/pip")
    return env


def _run_pip(args: list[str]) -> int:
    proc = subprocess.run([*PIP_BASE, *args], env=_subprocess_env(), check=False)
    return int(proc.returncode)


def _run_uv_pip(args: list[str]) -> int:
    uv_bin = shutil.which("uv")
    if not uv_bin:
        return 1
    env = _subprocess_env()
    cache_dir = env["UV_CACHE_DIR"]
    proc = subprocess.run(
        [uv_bin, "pip", "install", "--system", "--break-system-packages", "--cache-dir", cache_dir, *args],
        env=env,
        check=False,
    )
    return int(proc.returncode)


def _strip_inline_comment(line: str) -> str:
    if " #" in line and "#egg=" not in line:
        return line.split(" #", 1)[0].strip()
    return line.strip()


def _parse_requirements(req_path: Path, seen: set[Path] | None = None) -> list[str]:
    if seen is None:
        seen = set()
    resolved = req_path.resolve()
    if resolved in seen or not resolved.is_file():
        return []
    seen.add(resolved)

    items: list[str] = []
    for raw in resolved.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = _strip_inline_comment(raw)
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-r ", "--requirement ")):
            nested = line.split(None, 1)[1].strip()
            items.extend(_parse_requirements(resolved.parent / nested, seen))
            continue
        if line.startswith(("-c ", "--constraint ", "--index-url", "--extra-index-url", "-i ", "--find-links", "-f ")):
            continue
        if ";" in line:
            line = line.split(";", 1)[0].strip()
        if line:
            items.append(line)
    return items


def _unpin_spec(spec: str) -> str | None:
    if spec.startswith(("git+", "http://", "https://", "-e ", ".")):
        return None
    m = SPEC_SPLIT_RE.match(spec)
    if m:
        return m.group(1)
    return None


def _install_specs_resilient(specs: list[str], *, label: str) -> None:
    """Install specs via fast uv resolution, relaxing strict pins before per-package fallback."""
    unpinned_batch = [(_unpin_spec(spec) or spec) for spec in specs]
    if unpinned_batch != specs:
        print(
            f"[branchbox] WARN: strict pins in {label} conflicted; retrying cohesively via uv with relaxed pins...",
            flush=True,
        )
        if _run_uv_pip(unpinned_batch) == 0:
            return

    print(
        f"[branchbox] WARN: batch uv install failed for {label}; installing packages resiliently...",
        flush=True,
    )
    for spec in specs:
        if _run_uv_pip([spec]) == 0:
            continue
        unpinned = _unpin_spec(spec)
        if unpinned and unpinned != spec:
            print(f"[branchbox] WARN: relaxing '{spec}' -> '{unpinned}'", flush=True)
            if _run_uv_pip([unpinned]) == 0:
                continue
        print(f"[branchbox] WARN: uv install failed for '{spec}'; falling back to pip...", flush=True)
        if _run_pip([spec]) == 0:
            continue
        if unpinned and unpinned != spec and _run_pip([unpinned]) == 0:
            continue
        print(f"[branchbox] WARN: skipped incompatible requirement '{spec}'", flush=True)


def install_requirements_file(req_file: Path) -> None:
    if not req_file.is_file():
        return
    if _run_uv_pip(["-r", str(req_file)]) == 0:
        return
    specs = _parse_requirements(req_file)
    if not specs:
        return
    _install_specs_resilient(specs, label=str(req_file))


def install_packages(pkgs: list[str]) -> None:
    clean = [p.strip() for p in pkgs if p.strip()]
    if not clean:
        return
    if _run_uv_pip(clean) == 0:
        return
    _install_specs_resilient(clean, label="inferred packages")


def _export_uv_lock_requirements(pp_dir: Path) -> list[str]:
    uv_bin = shutil.which("uv")
    uv_lock = pp_dir / "uv.lock"
    if not uv_bin or not uv_lock.is_file():
        return []
    out_path = pp_dir / ".bb_uv_export.txt"
    try:
        proc = subprocess.run(
            [
                uv_bin,
                "export",
                "--frozen",
                "--no-emit-project",
                "--no-dev",
                "--no-hashes",
                "-o",
                str(out_path),
            ],
            cwd=str(pp_dir),
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not out_path.is_file():
            return []
        return _parse_requirements(out_path)
    except OSError:
        return []
    finally:
        out_path.unlink(missing_ok=True)


def install_from_pyproject(pp_dir: Path) -> None:
    locked_specs = _export_uv_lock_requirements(pp_dir)
    if locked_specs:
        install_packages(locked_specs)
        return

    pp_file = pp_dir / "pyproject.toml"
    if not pp_file.is_file():
        return
    try:
        import tomllib
        data = tomllib.loads(pp_file.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return

    raw_proj = data.get("project")
    proj: dict = raw_proj if isinstance(raw_proj, dict) else {}
    deps: list[str] = [x for x in (proj.get("dependencies") or []) if isinstance(x, str) and x.strip()]
    raw_groups = data.get("dependency-groups")
    dep_groups: dict = raw_groups if isinstance(raw_groups, dict) else {}
    for grp in dep_groups.values():
        if isinstance(grp, list):
            deps.extend(x for x in grp if isinstance(x, str) and x.strip())
    raw_tool = data.get("tool")
    tool_tbl: dict = raw_tool if isinstance(raw_tool, dict) else {}
    raw_poetry = tool_tbl.get("poetry")
    poetry_tbl: dict = raw_poetry if isinstance(raw_poetry, dict) else {}
    poetry_deps = poetry_tbl.get("dependencies") or {}
    if isinstance(poetry_deps, dict):
        for k in poetry_deps:
            if str(k).lower() == "python":
                continue
            deps.append(str(k))
    install_packages(deps)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", nargs="*", default=[])
    parser.add_argument("--pkgs", nargs="*", default=[])
    parser.add_argument("--pyproject", default="")
    parser.add_argument("--editable", default="")
    args = parser.parse_args()

    os.environ.setdefault("PIP_NO_INPUT", "1")
    for f in args.files:
        install_requirements_file(Path(f))
    if args.pkgs:
        install_packages(args.pkgs)
    if args.pyproject:
        install_from_pyproject(Path(args.pyproject))
    if args.editable:
        spec = ["--no-deps", "-e", args.editable]
        if _run_uv_pip(spec) != 0 and _run_pip(["--no-build-isolation", *spec]) != 0:
            return _run_pip(spec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
