from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ORCH_ROOT = REPO_ROOT / "apps" / "orchestrator"
if str(ORCH_ROOT) not in sys.path:
    sys.path.insert(0, str(ORCH_ROOT))


@pytest.mark.parametrize("render_mode", ["full", "deps_only", "app_from_deps"])
@pytest.mark.parametrize("static_output", [None, "dist"])
@pytest.mark.parametrize("unify_workspace", [False, True])
def test_node_dockerfile_from_instruction_boundary(
    tmp_path: Path, render_mode: str, static_output: str | None, unify_workspace: bool,
) -> None:
    from app.schemas import DetectedStack, ServiceSpec
    from app.services.builder import prepare_fast_standard_artifacts

    stack = DetectedStack(
        mode="standard", has_node=True, static_spa_output_dir=static_output,
        services=[ServiceSpec(name="web", cmd="npm start", port=3000, is_primary_web=True)],
    )
    dockerfile = prepare_fast_standard_artifacts(
        tmp_path, stack, "npm start", render_mode=render_mode,
        deps_base_ref="registry:5000/branchbox/deps:test", unify_workspace=unify_workspace,
    ).read_text()
    lines = dockerfile.splitlines()
    base = "registry:5000/branchbox/deps:test" if render_mode == "app_from_deps" else "node:22-bookworm-slim"
    stage = " AS bb-builder" if static_output and render_mode != "deps_only" and not unify_workspace else ""
    assert lines[1] == f"FROM {base}{stage}"
    if render_mode == "app_from_deps":
        assert lines[2] == "WORKDIR /app"


@pytest.mark.parametrize("go_mod_dirs", [[], [".", "./api"]])
def test_go_recipe_keeps_source_copy_separate_from_dependency_install(go_mod_dirs: list[str]) -> None:
    from app.schemas import DetectedStack
    from app.services.builder import _JINJA_ENV

    rendered = _JINJA_ENV.get_template("Dockerfile.recipe.j2").render(
        stack=DetectedStack(mode="recipe", has_go=True), primary_port=3000,
        start_cmd_json='"/usr/local/bin/bb-go-app"',
        go_build_cmd="go build -o /usr/local/bin/bb-go-app .", go_mod_dirs=go_mod_dirs,
    )
    assert "COPY . ." in rendered.splitlines()
    assert "downloadCOPY" not in rendered
    assert "doneCOPY" not in rendered


def _load_module(name: str, rel_path: str) -> Any:
    mod_path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bb_node_build_child_only_placeholders_and_prisma_generate(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary unavailable")

    bb_node_mjs = ORCH_ROOT / "app" / "templates" / "bb_node_build.mjs"
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "prisma").mkdir()
    (app_dir / "prisma" / "schema.prisma").write_text(
        'datasource db {\n  provider = "postgresql"\n  url = env("DATABASE_URL")\n}\n',
        encoding="utf-8",
    )
    (app_dir / ".env.example").write_text(
        'DATABASE_URL="replace-me"\nCUSTOM_PUBLIC_KEY=""\n',
        encoding="utf-8",
    )
    bin_dir = app_dir / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    prisma_marker = tmp_path / "prisma_ran.txt"
    prisma_sh = bin_dir / "prisma"
    prisma_sh.write_text(
        f"#!/bin/sh\necho \"$@\" > {json.dumps(str(prisma_marker))}\n",
        encoding="utf-8",
    )
    prisma_sh.chmod(0o755)

    env_dump = tmp_path / "child_env.json"
    (app_dir / "check_build.cjs").write_text(
        "const fs = require('fs');\n"
        f"fs.writeFileSync({json.dumps(str(env_dump))}, JSON.stringify({{\n"
        "  CI: process.env.CI,\n"
        "  NEXT_TELEMETRY_DISABLED: process.env.NEXT_TELEMETRY_DISABLED,\n"
        "  SKIP_ENV_VALIDATION: process.env.SKIP_ENV_VALIDATION,\n"
        "  DATABASE_URL: process.env.DATABASE_URL,\n"
        "  CUSTOM_PUBLIC_KEY: process.env.CUSTOM_PUBLIC_KEY,\n"
        "}));\n",
        encoding="utf-8",
    )
    (app_dir / "package.json").write_text(
        json.dumps({"name": "demo", "scripts": {"build": "node check_build.cjs"}}),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node_bin, str(bb_node_mjs), "--dir", str(app_dir), "--cmd", f"{json.dumps(node_bin)} check_build.cjs", "--strict"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert not (app_dir / ".env").exists()
    captured = json.loads(env_dump.read_text(encoding="utf-8"))
    assert captured["CI"] == "true"
    assert captured["NEXT_TELEMETRY_DISABLED"] == "1"
    assert captured["SKIP_ENV_VALIDATION"] == "1"
    assert captured["DATABASE_URL"].startswith("postgresql://")
    assert captured["CUSTOM_PUBLIC_KEY"] != ""
    assert prisma_marker.is_file() and "generate" in prisma_marker.read_text(encoding="utf-8")


def test_bb_node_build_selective_ts_fallback_in_strict_mode(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary unavailable")

    bb_node_mjs = ORCH_ROOT / "app" / "templates" / "bb_node_build.mjs"

    # 1. Recoverable Next.js TypeScript failure rescues cleanly with --strict --allow-ts-fallback
    ts_app = tmp_path / "ts-next-app"
    ts_app.mkdir()
    (ts_app / "next.config.mjs").write_text("export default { reactStrictMode: true };\n", encoding="utf-8")
    (ts_app / "fake_next_build.cjs").write_text(
        "const fs = require('fs');\n"
        "const path = require('path');\n"
        "const cfg = fs.readFileSync(path.join(process.cwd(), 'next.config.mjs'), 'utf8');\n"
        "if (cfg.includes('ignoreBuildErrors')) { process.exit(0); }\n"
        "console.error('./src/app/page.tsx:10:4\\nType error: Property foo does not exist on type Bar.');\n"
        "process.exit(1);\n",
        encoding="utf-8",
    )
    (ts_app / "package.json").write_text(
        json.dumps(
            {
                "name": "ts-next-app",
                "dependencies": {"next": "15.2.0"},
                "scripts": {"build": "node fake_next_build.cjs"},
            }
        ),
        encoding="utf-8",
    )

    strict_only = subprocess.run(
        [node_bin, str(bb_node_mjs), "--dir", str(ts_app), "--cmd", "node fake_next_build.cjs", "--strict"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert strict_only.returncode != 0

    relaxed = subprocess.run(
        [
            node_bin,
            str(bb_node_mjs),
            "--dir",
            str(ts_app),
            "--cmd",
            "node fake_next_build.cjs",
            "--strict",
            "--allow-ts-fallback",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert relaxed.returncode == 0, relaxed.stderr + relaxed.stdout
    assert "Retried build with relaxed TypeScript/ESLint checks" in (relaxed.stdout + relaxed.stderr)

    # 2. Missing module / syntax errors must still fail loudly even with --allow-ts-fallback
    bad_app = tmp_path / "syntax-next-app"
    bad_app.mkdir()
    (bad_app / "next.config.mjs").write_text("export default {};\n", encoding="utf-8")
    (bad_app / "fail_mod.cjs").write_text(
        "console.error(\"Module not found: Can't resolve 'nonexistent-pkg'\");\nprocess.exit(1);\n",
        encoding="utf-8",
    )
    (bad_app / "package.json").write_text(
        json.dumps({"name": "bad-next", "dependencies": {"next": "15.2.0"}, "scripts": {"build": "node fail_mod.cjs"}}),
        encoding="utf-8",
    )
    mod_fail = subprocess.run(
        [
            node_bin,
            str(bb_node_mjs),
            "--dir",
            str(bad_app),
            "--cmd",
            "node fail_mod.cjs",
            "--strict",
            "--allow-ts-fallback",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert mod_fail.returncode != 0
    assert "Retried build with relaxed TypeScript/ESLint checks" not in (mod_fail.stdout + mod_fail.stderr)


def test_buildctl_40_line_error_tail_and_deploy_diagnostics() -> None:
    from app.services.builder import BuildError
    from app.services.diagnostics import classify_failure, extract_buildctl_error_tail

    noisy_logs = [f"#10 1.{i:02d} compiling src/file_{i}.tsx" for i in range(60)]
    noisy_logs.append("./src/app/page.tsx:12:5: Type error: Cannot find name 'X'.")
    tail = extract_buildctl_error_tail(noisy_logs, limit=40)
    assert len(tail) == 40
    assert tail[-1].endswith("Type error: Cannot find name 'X'.")

    diag = classify_failure(
        BuildError("buildctl failed with exit code 1", error_tail=tail),
        failing_stage="build",
        logs=[],
    )
    assert len(diag.log_tail) == 40
    assert "Cannot find name 'X'" in "\n".join(diag.log_tail)


def test_bb_pip_install_cpu_torch_uses_cpu_extra_index(tmp_path: Path, monkeypatch: Any) -> None:
    bb_pip = _load_module("bb_pip_cpu_torch", "apps/orchestrator/app/templates/bb_pip_install.py")
    req = tmp_path / "requirements.txt"
    req.write_text("torch==2.5.1\nfastapi==0.115.0\n", encoding="utf-8")

    uv_calls: list[list[str]] = []

    def fake_uv(args: list[str]) -> int:
        uv_calls.append(args)
        return 0

    monkeypatch.setattr(bb_pip, "_is_cpu_only_host", lambda: True)
    monkeypatch.setattr(bb_pip, "_run_uv_pip", fake_uv)

    bb_pip.install_requirements_file(req)
    assert uv_calls == [["--extra-index-url", "https://download.pytorch.org/whl/cpu", "-r", str(req)]]


def test_deps_layer_hash_templates_and_worker_shared_deps_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    from aiohttp import FormData
    from aiohttp.test_utils import TestClient, TestServer
    from app.schemas import DetectedStack, ServiceSpec
    from app.services.builder import compute_deps_layer_hash, prepare_fast_standard_artifacts

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "app.tsx").write_text("export default function App(){return null;}\n", encoding="utf-8")
    (repo / "package.json").write_text(
        json.dumps({"name": "web", "dependencies": {"next": "15.1.0"}, "scripts": {"build": "next build"}}),
        encoding="utf-8",
    )
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")

    stack = DetectedStack(
        mode="standard",
        languages=["Next.js"],
        has_node=True,
        node_package_manager="pnpm",
        node_has_build_script=True,
        preview_mode="production",
        services=[ServiceSpec(name="web", cmd="pnpm start", port=3000, is_primary_web=True)],
    )

    h1 = compute_deps_layer_hash(repo, stack, mode="fast_standard", prewarmed_base="branchbox-base-node20:latest")
    (repo / "src" / "app.tsx").write_text("export default function App(){return 'changed';}\n", encoding="utf-8")
    h2 = compute_deps_layer_hash(repo, stack, mode="fast_standard", prewarmed_base="branchbox-base-node20:latest")
    assert h1 == h2

    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.1'\n", encoding="utf-8")
    h3 = compute_deps_layer_hash(repo, stack, mode="fast_standard", prewarmed_base="branchbox-base-node20:latest")
    assert h3 != h1

    deps_df = prepare_fast_standard_artifacts(
        repo, stack, "pnpm start", "branchbox-base-node20:latest", render_mode="deps_only", out_filename="Dockerfile.deps"
    ).read_text(encoding="utf-8")
    app_df = prepare_fast_standard_artifacts(
        repo,
        stack,
        "pnpm start",
        render_mode="app_from_deps",
        deps_base_ref=f"registry:5000/branchbox/deps:{h3}",
        project_cache_id="proj-abc",
        unify_workspace=True,
        out_filename="Dockerfile.app",
    ).read_text(encoding="utf-8")
    assert "COPY . /app" not in deps_df
    assert f"FROM registry:5000/branchbox/deps:{h3}" in app_df
    assert "WORKDIR /app\n" in app_df
    assert "id=bb-next-proj-abc" in app_df
    assert "id=bb-turbo-proj-abc" in app_df
    assert "id=bb-vite-proj-abc" in app_df
    assert "mv /app /opt/branchbox-app && ln -s /workspace /app" in app_df

    # Monorepo subdir in app_from_deps must keep non-empty node_dir & WORKDIR
    mono_stack = stack.model_copy(
        update={
            "node_workdir": "apps/web",
            "node_install_dir": ".",
            "node_is_monorepo": True,
            "node_root_has_build_script": True,
        }
    )
    mono_app_df = prepare_fast_standard_artifacts(
        repo,
        mono_stack,
        "pnpm start",
        render_mode="app_from_deps",
        deps_base_ref=f"registry:5000/branchbox/deps:{h3}",
        project_cache_id="proj-mono",
        out_filename="Dockerfile.mono.app",
    ).read_text(encoding="utf-8")
    assert "WORKDIR /app/apps/web\n" in mono_app_df
    assert '--dir "/app/apps/web"' in mono_app_df
    assert "target=/app/apps/web/.next/cache" in mono_app_df

    egress_mod = _load_module("bb_egress_prisma", "apps/build-egress-proxy/proxy.py")
    assert egress_mod.is_host_allowlisted("binaries.prisma.sh", egress_mod.parse_allowlist(mode="build"))
    assert egress_mod.is_host_allowlisted("binaries.prisma.sh", egress_mod.parse_allowlist(mode="workspace"))

    # Verify build-worker builds deps once on miss, then skips deps on hit and falls back if export-cache errors
    worker = _load_module("bb_worker_deps_reuse", "apps/build-worker/worker.py")
    ctx_dir = tmp_path / "ctx"
    (ctx_dir / ".branchbox").mkdir(parents=True)
    (ctx_dir / ".branchbox" / "Dockerfile.standard").write_text("FROM node:22\nCOPY . /app\n", encoding="utf-8")
    (ctx_dir / ".branchbox" / "Dockerfile.standard.deps").write_text("FROM node:22\n", encoding="utf-8")
    (ctx_dir / ".branchbox" / "Dockerfile.standard.app").write_text(
        "FROM registry:5000/branchbox/deps:deadbeef00112233\nCOPY . /app\n", encoding="utf-8"
    )
    ctx_tar = tmp_path / "ctx.tar.gz"
    with tarfile.open(ctx_tar, "w:gz") as tf:
        tf.add(ctx_dir, arcname=".")

    manifests: set[tuple[str, str]] = set()
    cmds_run: list[list[str]] = []

    async def fake_probe(_reg: str) -> bool:
        return True

    async def fake_has_manifest(_reg: str, repo_subpath: str, tag: str) -> bool:
        return (repo_subpath, tag) in manifests

    async def fake_run_cmd_stream(cmd: list[str], **_kwargs: Any) -> int:
        cmds_run.append(cmd)
        for idx, tok in enumerate(cmd):
            if tok == "--output" and idx + 1 < len(cmd) and "branchbox/deps:" in cmd[idx + 1]:
                manifests.add(("branchbox/deps", "deadbeef00112233"))
        if "--export-cache" in cmd:
            err_out = _kwargs.get("error_lines_out")
            if isinstance(err_out, list):
                err_out.append("error writing layer blob: 400 Bad Request")
            return 1
        return 0

    async def fake_pull(**_kwargs: Any) -> tuple[bool, str]:
        return True, ""

    monkeypatch.setattr(worker, "BUILD_WORKER_TOKEN", "")
    monkeypatch.setattr(worker, "BUILD_CACHE_REGISTRY", "registry:5000")
    monkeypatch.setattr(worker, "DOCKER_PULL_REGISTRY", "127.0.0.1:5000")
    monkeypatch.setattr(worker, "_probe_registry", fake_probe)
    monkeypatch.setattr(worker, "_registry_has_manifest", fake_has_manifest)
    monkeypatch.setattr(worker, "_run_cmd_stream", fake_run_cmd_stream)
    monkeypatch.setattr(worker, "_pull_and_retag_from_registry", fake_pull)
    monkeypatch.setattr(worker, "_delete_ephemeral_registry_manifest", lambda *_a, **_kw: asyncio.sleep(0))

    async def _exercise() -> None:
        async with TestClient(TestServer(worker.create_app())) as client:
            for _attempt in range(2):
                form = FormData()
                form.add_field(
                    "meta",
                    json.dumps(
                        {
                            "image_name": "branchbox-test:latest",
                            "mode": "dockerfile",
                            "dockerfile_rel": ".branchbox/Dockerfile.standard",
                            "deps_tag": "deadbeef00112233",
                            "deps_dockerfile_rel": ".branchbox/Dockerfile.standard.deps",
                            "app_dockerfile_rel": ".branchbox/Dockerfile.standard.app",
                            "cache_key": "proj-1",
                            "export_cache": True,
                            "export_cache_mode": "max",
                        }
                    ),
                )
                form.add_field("context", ctx_tar.read_bytes(), filename="context.tar.gz", content_type="application/gzip")
                resp = await client.post("/builds", data=form)
                text = await resp.text()
                assert resp.status == 200, text
                assert '"ok": true' in text

    asyncio.run(_exercise())
    # Run 1: deps + app(with --export-cache -> 400) + app(retry without --export-cache) = 3 cmds
    # Run 2: deps cache HIT (skipped!) + app(with --export-cache -> 400) + app(retry without --export-cache) = 2 cmds
    assert len(cmds_run) == 5
    assert "filename=Dockerfile.standard.deps" in cmds_run[0]
    assert "filename=Dockerfile.standard.app" in cmds_run[1]
    assert "--export-cache" in cmds_run[1] and "mode=max" in cmds_run[1][cmds_run[1].index("--export-cache") + 1]
    assert "--export-cache" not in cmds_run[2]
    assert "filename=Dockerfile.standard.app" in cmds_run[3]
    assert "--export-cache" not in cmds_run[4]


def test_persistent_workspace_key_tmpfs_entrypoint_and_repo_dissociate(tmp_path: Path) -> None:
    from app.config import Settings
    from app.schemas import DetectedStack
    from app.services.build_scheduler import compute_build_key
    from app.services.builder import _JINJA_ENV
    from app.services.sandbox_manager import SandboxManager

    stack = DetectedStack(
        mode="standard",
        has_node=True,
        languages=["Next.js"],
        preview_mode="fast",
        needs_writable_workspace=True,
        use_workspace_copy=True,
    )
    ephem_key = compute_build_key(
        canonical_repo_url="https://github.com/octo/app",
        commit_sha="abc123",
        stack=stack,
        public_env={},
        owner_id="u1",
        is_private=False,
    )
    pers_key = compute_build_key(
        canonical_repo_url="https://github.com/octo/app",
        commit_sha="abc123",
        stack=stack,
        public_env={},
        owner_id="u1",
        is_private=False,
        include_vcs=True,
        unify_workspace=True,
    )
    assert ephem_key != pers_key

    pers_tmpfs = SandboxManager._build_runtime_tmpfs(stack, is_persistent=True)
    assert not any(k == "/workspace" or k.startswith("/app/") for k in pers_tmpfs)
    assert "/tmp" in pers_tmpfs and "/root/.cache" in pers_tmpfs

    entry_sh = _JINJA_ENV.get_template("branchbox-entry.sh.j2").render()
    sh_path = tmp_path / "entry.sh"
    sh_path.write_text(entry_sh, encoding="utf-8")
    sh_check = subprocess.run(["sh", "-n", str(sh_path)], capture_output=True, text=True, check=False)
    assert sh_check.returncode == 0, sh_check.stderr
    assert 'SEED_SRC="/opt/branchbox-app"' in entry_sh
    assert "directory = /app" in entry_sh and "directory = /workspace" in entry_sh
    assert 'if [ "${BRANCHBOX_PERSISTENT_WORKSPACE:-0}" != "1" ] && [ ! -d "/opt/branchbox-app" ]; then' in entry_sh

    repo_cache_src = (ORCH_ROOT / "app" / "services" / "repo_cache.py").read_text(encoding="utf-8")
    assert '"--dissociate"' in repo_cache_src
    main_src = (ORCH_ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert "max_pool_size=50" in main_src
    assert isinstance(Settings(), Settings)


def test_recipe_failure_does_not_dead_end_in_nixpacks_without_start_cmd(
    isolated_app: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.schemas import DetectedStack, ServiceSpec
    from app.services.builder import BuildError

    _, _, orch, _, _ = isolated_app
    recipe_stack = DetectedStack(
        mode="recipe",
        source="pyproject",
        languages=["Python"],
        has_python=True,
        services=[ServiceSpec(name="app", cmd="streamlit run app.py --server.port 3000", port=3000, is_primary_web=True)],
    )

    nix_calls: list[dict[str, Any]] = []

    async def fake_build_single_disk_full(**_kwargs: Any) -> None:
        raise BuildError("No space left on device")

    async def fake_build_nixpacks(**kwargs: Any) -> None:
        nix_calls.append(kwargs)
        raise BuildError("nixpacks plan generation failed (1): No start command could be found.")

    monkeypatch.setattr(orch, "_build_single_stack", fake_build_single_disk_full)
    monkeypatch.setattr("app.services.session_orchestrator.build_with_nixpacks", fake_build_nixpacks)

    async def _noop_log(_line: str) -> None:
        return None

    with pytest.raises(BuildError, match="No space left on device"):
        asyncio.run(
            orch._build_with_fallbacks(
                session_id="s1",
                instance_id="i1",
                branch_name="main",
                branch_slug="main-s1",
                clone_dir=tmp_path,
                img_name="img:latest",
                stack=recipe_stack,
                secondary_urls={},
                public_env={},
                ws_url=None,
                hydrated_vars={},
                build_log=_noop_log,
                sys_log=_noop_log,
            )
        )
    assert nix_calls == []

    # When fallback DOES run (e.g. non-concrete template error on standard), real start_cmd is passed & real error preserved
    std_stack = DetectedStack(
        mode="standard",
        source="heuristic",
        languages=["Python"],
        has_python=True,
        services=[ServiceSpec(name="web", cmd="streamlit run app.py --server.port 3000", port=3000, is_primary_web=True)],
    )

    async def fake_build_single_template_err(**_kwargs: Any) -> None:
        raise BuildError("Standard template build not applicable")

    monkeypatch.setattr(orch, "_build_single_stack", fake_build_single_template_err)
    with pytest.raises(BuildError, match="Standard template build not applicable"):
        asyncio.run(
            orch._build_with_fallbacks(
                session_id="s2",
                instance_id="i2",
                branch_name="main",
                branch_slug="main-s2",
                clone_dir=tmp_path,
                img_name="img:latest",
                stack=std_stack,
                secondary_urls={},
                public_env={},
                ws_url=None,
                hydrated_vars={},
                build_log=_noop_log,
                sys_log=_noop_log,
            )
        )
    assert len(nix_calls) == 1
    assert nix_calls[0]["start_cmd"] == "streamlit run app.py --server.port 3000"
    assert "python3" in (nix_calls[0]["pkgs"] or [])
