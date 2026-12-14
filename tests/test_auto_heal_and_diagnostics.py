from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.schemas import BranchInstance, DetectedStack, ServiceSpec
from app.services import builder as builder_mod
from app.services.builder import (
    BRANCHBOX_FAST_PREVIEW_MARKER,
    BuildError,
    apply_fast_preview_node_guards,
    build_polyglot_image,
    compute_capped_node_heap_mb,
    inject_nextjs_fast_preview_guard,
    patch_nixpacks_dockerfile_for_heal,
    prepare_polyglot_artifacts,
    strip_tsc_build_prefix,
)
from app.services.detector import detect_stack
from app.services.diagnostics import analyze_failure, classify_failure
from app.services.error_classifier import classify_build_error
from app.services.health_prober import DeployStartupError, PolyglotStartupError
from app.services.sandbox_manager import SandboxStartupError
from app.templates.bb_prune_supervisor import prune_supervisor_conf


def test_diagnostics_classifies_typescript_error_before_dependency_failed() -> None:
    logs = [
        "#15 [6/6] RUN pnpm run build",
        "#15 3.12 > uav-digital-twin@0.1.0 build",
        "#15 3.12 > next build",
        "#15 8.40 Failed to compile.",
        "#15 8.40 components/twin-3d-viewer.tsx(42,10): error TS2322: Property 'skyColor' does not exist on type 'IntrinsicElements'.",
        "#15 8.41   <skyBox skyColor='#000' />",
        "#15 ERROR: process \"/bin/sh -c pnpm run build\" did not complete successfully: exit code: 1",
        "------",
        " > [6/6] RUN pnpm run build:",
        "------",
        "Dockerfile:18",
        "--------------------",
        "  16 | RUN pnpm install --frozen-lockfile",
        "  17 | COPY . .",
        "  18 | >>> RUN pnpm run build",
        "--------------------",
        "ERROR: failed to solve: process \"/bin/sh -c pnpm run build\" did not complete successfully: exit code: 1",
    ]
    exc = BuildError(
        'buildctl failed with exit code 1: ERROR: failed to solve: process "/bin/sh -c pnpm run build" did not complete successfully: exit code: 1'
    )
    analysis = analyze_failure(exc, failing_stage="build", logs=logs)
    assert analysis.detail.error_code == "typescript_error"
    assert analysis.offending_file == "components/twin-3d-viewer.tsx"
    assert "components/twin-3d-viewer.tsx" in analysis.detail.summary
    assert "TS2322" in analysis.detail.summary
    assert any("TS2322" in line for line in analysis.detail.log_tail)

    next_style_logs = [
        "Failed to compile.",
        "./src/components/twin-3d-viewer.tsx:19:5",
        "Type error: Property 'skyColor' does not exist on type 'GroupProps'.",
        'ERROR: failed to solve: process "/bin/sh -c pnpm run build" did not complete successfully: exit code: 1',
    ]
    next_detail = classify_failure(BuildError("failed to solve"), failing_stage="build", logs=next_style_logs)
    assert next_detail.error_code == "typescript_error"
    assert "src/components/twin-3d-viewer.tsx" in next_detail.summary


def test_diagnostics_eslint_lockfile_oom_and_genuine_dependency_failed() -> None:
    eslint_logs = [
        "Failed to compile.",
        "./src/app/page.tsx",
        "14:9  Error: 'unused' is assigned a value but never used.  @typescript-eslint/no-unused-vars",
        'ERROR: failed to solve: process "/bin/sh -c pnpm run build" did not complete successfully: exit code: 1',
    ]
    assert classify_failure(BuildError("failed to solve"), failing_stage="build", logs=eslint_logs).error_code == "eslint_error"

    pnpm_lock_logs = [
        "ERR_PNPM_OUTDATED_LOCKFILE Cannot install with \"frozen-lockfile\" because pnpm-lock.yaml is not up to date",
        'ERROR: failed to solve: process "/bin/sh -c pnpm install --frozen-lockfile" did not complete successfully: exit code: 1',
    ]
    assert classify_failure(BuildError("build failed"), failing_stage="build", logs=pnpm_lock_logs).error_code == "lockfile_mismatch"

    npm_ci_sync_logs = [
        "npm error code EUSAGE",
        "npm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.",
    ]
    assert classify_failure(BuildError("build failed"), failing_stage="build", logs=npm_ci_sync_logs).error_code == "lockfile_mismatch"

    heap_oom_logs = [
        "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory",
        'ERROR: failed to solve: process "/bin/sh -c pnpm run build" did not complete successfully: exit code: 1',
    ]
    assert classify_failure(BuildError("failed to solve"), failing_stage="build", logs=heap_oom_logs).error_code == "build_oom"

    killed_137_logs = [
        "/bin/sh: 1: next: Killed",
        'ERROR: failed to solve: process "/bin/sh -c pnpm run build" did not complete successfully: exit code: 137',
    ]
    assert classify_failure(BuildError("exit code 137"), failing_stage="build", logs=killed_137_logs).error_code == "build_oom"

    # Real dependency install failure -> dependency_failed
    dep_logs = [
        "npm error code ERESOLVE",
        "npm error ERESOLVE unable to resolve dependency tree",
        'ERROR: failed to solve: process "/bin/sh -c npm ci" did not complete successfully: exit code: 1',
    ]
    assert classify_failure(BuildError("build failed"), failing_stage="build", logs=dep_logs).error_code == "dependency_failed"

    # Generic bundler failure in pnpm run build must NOT become dependency_failed
    bundler_logs = [
        "Module not found: Can't resolve './nonexistent-widget'",
        'ERROR: failed to solve: process "/bin/sh -c pnpm run build" did not complete successfully: exit code: 1',
    ]
    assert classify_failure(BuildError("buildctl failed"), failing_stage="build", logs=bundler_logs).error_code == "build_failed"


def _eval_node_config(node_bin: str, app_dir: Path, filename: str) -> dict[str, Any]:
    script = f"""
import {{ pathToFileURL }} from "node:url";
import {{ createRequire }} from "node:module";
import path from "node:path";

const target = path.join(process.cwd(), {json.dumps(filename)});
let exported;
if (target.endsWith(".cjs") || target.endsWith(".js")) {{
  try {{
    const mod = await import(pathToFileURL(target).href);
    exported = mod.default ?? mod;
  }} catch {{
    const req = createRequire(import.meta.url);
    exported = req(target);
  }}
}} else {{
  const mod = await import(pathToFileURL(target).href);
  exported = mod.default ?? mod;
}}
const resolved = typeof exported === "function"
  ? await exported("phase-production-build", {{ defaultConfig: {{ reactStrictMode: true }} }})
  : exported;
console.log(JSON.stringify(resolved));
"""
    res = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        cwd=app_dir,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_nextjs_fast_preview_wrapper_variants_and_vite_tsc_strip(tmp_path: Path) -> None:
    node_bin = shutil.which("node")

    # 1. next.config.js (CommonJS plain object)
    js_obj_dir = tmp_path / "js-obj"
    js_obj_dir.mkdir()
    (js_obj_dir / "package.json").write_text(json.dumps({"dependencies": {"next": "15.1.0"}}), encoding="utf-8")
    (js_obj_dir / "next.config.js").write_text(
        "module.exports = { images: { unoptimized: true }, typescript: { tsconfigPath: './tsconfig.json' } };\n",
        encoding="utf-8",
    )
    msg = inject_nextjs_fast_preview_guard(js_obj_dir)
    assert msg is not None
    assert (js_obj_dir / "next.config.branchbox_orig.js").is_file()
    assert BRANCHBOX_FAST_PREVIEW_MARKER in (js_obj_dir / "next.config.js").read_text(encoding="utf-8")
    # Idempotent on repeat calls
    assert inject_nextjs_fast_preview_guard(js_obj_dir) is None
    if node_bin:
        resolved = _eval_node_config(node_bin, js_obj_dir, "next.config.js")
        assert resolved["images"]["unoptimized"] is True
        assert resolved["typescript"]["tsconfigPath"] == "./tsconfig.json"
        assert resolved["typescript"]["ignoreBuildErrors"] is True
        assert resolved["eslint"]["ignoreDuringBuilds"] is True

    # 2. next.config.mjs (ESM function export)
    mjs_fn_dir = tmp_path / "mjs-fn"
    mjs_fn_dir.mkdir()
    (mjs_fn_dir / "package.json").write_text(json.dumps({"dependencies": {"next": "15.1.0"}}), encoding="utf-8")
    (mjs_fn_dir / "next.config.mjs").write_text(
        "export default (phase, { defaultConfig }) => ({ ...defaultConfig, basePath: '/app', env: { PHASE: phase } });\n",
        encoding="utf-8",
    )
    assert inject_nextjs_fast_preview_guard(mjs_fn_dir) is not None
    assert (mjs_fn_dir / "next.config.branchbox_orig.mjs").is_file()
    if node_bin:
        resolved = _eval_node_config(node_bin, mjs_fn_dir, "next.config.mjs")
        assert resolved["basePath"] == "/app"
        assert resolved["env"]["PHASE"] == "phase-production-build"
        assert resolved["typescript"]["ignoreBuildErrors"] is True
        assert resolved["eslint"]["ignoreDuringBuilds"] is True

    # 3. next.config.ts (function export syntax check & backup)
    ts_fn_dir = tmp_path / "ts-fn"
    ts_fn_dir.mkdir()
    (ts_fn_dir / "package.json").write_text(json.dumps({"dependencies": {"next": "15.1.0"}}), encoding="utf-8")
    (ts_fn_dir / "next.config.ts").write_text(
        "import type { NextConfig } from 'next';\nexport default async (_phase: string): Promise<NextConfig> => ({ output: 'standalone' });\n",
        encoding="utf-8",
    )
    assert inject_nextjs_fast_preview_guard(ts_fn_dir) is not None
    ts_wrapped = (ts_fn_dir / "next.config.ts").read_text(encoding="utf-8")
    assert "ignoreBuildErrors: true" in ts_wrapped
    assert "ignoreDuringBuilds: true" in ts_wrapped
    assert './next.config.branchbox_orig"' in ts_wrapped
    assert (ts_fn_dir / "next.config.branchbox_orig.ts").is_file()

    # 4. Missing config file creates minimal next.config.mjs
    missing_dir = tmp_path / "missing-cfg"
    missing_dir.mkdir()
    (missing_dir / "package.json").write_text(json.dumps({"dependencies": {"next": "15.0.0"}}), encoding="utf-8")
    assert inject_nextjs_fast_preview_guard(missing_dir) is not None
    assert (missing_dir / "next.config.mjs").is_file()
    if node_bin:
        resolved = _eval_node_config(node_bin, missing_dir, "next.config.mjs")
        assert resolved["typescript"]["ignoreBuildErrors"] is True
        assert resolved["eslint"]["ignoreDuringBuilds"] is True

    # 5. Vite tsc prefix stripping vs standalone tsc vs production mode
    assert strip_tsc_build_prefix("tsc && vite build") == ("vite build", True)
    assert strip_tsc_build_prefix("tsc -b && vite build") == ("vite build", True)
    assert strip_tsc_build_prefix("vue-tsc --noEmit && vite build") == ("vite build", True)
    assert strip_tsc_build_prefix("tsc") == ("tsc", False)

    prod_dir = tmp_path / "prod-next"
    prod_dir.mkdir()
    (prod_dir / "package.json").write_text(
        json.dumps({"dependencies": {"next": "15.0.0"}, "scripts": {"build": "tsc -b && vite build"}}),
        encoding="utf-8",
    )
    prod_stack = DetectedStack(mode="nixpacks", preview_mode="production", has_node=True)
    assert apply_fast_preview_node_guards(prod_dir, prod_stack) == []
    assert not (prod_dir / "next.config.mjs").exists()
    assert json.loads((prod_dir / "package.json").read_text(encoding="utf-8"))["scripts"]["build"] == "tsc -b && vite build"

    fast_stack = DetectedStack(mode="nixpacks", preview_mode="fast", has_node=True)
    assert apply_fast_preview_node_guards(prod_dir, fast_stack, has_custom_build_cmd=True) == []
    actions = apply_fast_preview_node_guards(prod_dir, fast_stack)
    assert len(actions) == 2
    assert (prod_dir / "next.config.mjs").is_file()
    assert json.loads((prod_dir / "package.json").read_text(encoding="utf-8"))["scripts"]["build"] == "vite build"


def test_patch_nixpacks_dockerfile_and_heap_cap(tmp_path: Path) -> None:
    assert compute_capped_node_heap_mb("3g", requested_mb=2048) == 2048
    assert compute_capped_node_heap_mb("1g", requested_mb=2048) == 870
    assert compute_capped_node_heap_mb("512m", requested_mb=2048) == 435

    df = tmp_path / "Dockerfile"
    df.write_text(
        "FROM ghcr.io/railwayapp/nixpacks:ubuntu-1\n"
        "WORKDIR /app/\n"
        "RUN pnpm i --frozen-lockfile\n"
        "RUN npm ci\n"
        "RUN pnpm run build\n",
        encoding="utf-8",
    )
    patch_nixpacks_dockerfile_for_heal(df, relaxed_node_install=True, node_max_old_space_mb=2048)
    patched = df.read_text(encoding="utf-8")
    assert "pnpm install --no-frozen-lockfile" in patched
    assert "npm install --legacy-peer-deps" in patched
    assert 'ENV NODE_OPTIONS="--max-old-space-size=2048" NEXT_TELEMETRY_DISABLED=1' in patched


@pytest.mark.asyncio
async def test_session_orchestrator_auto_heals_ts_error_end_to_end(isolated_app: Any, monkeypatch: Any, tmp_path: Path) -> None:
    from app.services import session_orchestrator as so_mod

    _app, _settings, orch, _snaps, _redis = isolated_app

    async def fake_verify_branches(*_a: Any, **_kw: Any) -> None:
        return None

    async def fake_preflight(*_a: Any, **_kw: Any) -> Any:
        from app.services.git_provider import parse_git_repo_url

        return parse_git_repo_url("https://github.com/Lolimancer-07/UAV_Digital_Twin")

    monkeypatch.setattr(so_mod, "verify_branches_exist", fake_verify_branches)
    monkeypatch.setattr(so_mod, "check_repo_preflight", fake_preflight)

    async def fake_clone(**kwargs: Any) -> tuple[str, bool]:
        clone_dir = Path(kwargs["dest_dir"])
        clone_dir.mkdir(parents=True, exist_ok=True)
        (clone_dir / "package.json").write_text(
            json.dumps({"name": "uav-web", "dependencies": {"next": "15.1.0"}, "scripts": {"dev": "next dev", "build": "next build"}}),
            encoding="utf-8",
        )
        (clone_dir / "next.config.ts").write_text("export default { reactStrictMode: true };\n", encoding="utf-8")
        return "abc123def456", False

    monkeypatch.setattr(so_mod, "fast_clone_with_mirror_cache", fake_clone)

    build_calls: list[Any] = []

    async def fake_build_single_stack(
        *,
        clone_dir: Path,
        img_name: str,
        stack: DetectedStack,
        public_env: dict[str, str],
        build_log: Any,
        sys_log: Any,
        cache_registry: str = "",
        cache_key: str = "",
        telemetry_out: Any = None,
        heal_opts: Any = None,
    ) -> None:
        del img_name, stack, public_env, sys_log, cache_registry, cache_key, telemetry_out
        build_calls.append(heal_opts)
        if len(build_calls) == 1:
            await build_log("components/twin-3d-viewer.tsx(42,10): error TS2322: Property 'skyColor' does not exist.")
            await build_log('ERROR: failed to solve: process "/bin/sh -c pnpm run build" did not complete successfully: exit code: 1')
            raise BuildError("pnpm run build failed")
        assert heal_opts is not None and heal_opts.ts_eslint_bypassed is True
        assert (clone_dir / "next.config.branchbox_orig.ts").is_file()

    monkeypatch.setattr(orch, "_build_single_stack", fake_build_single_stack)

    published_logs: list[str] = []
    orig_publish_log = orch.publish_log

    async def spy_publish_log(sid: str, branch: str, line: str, **kw: Any) -> None:
        published_logs.append(line)
        await orig_publish_log(sid, branch, line, **kw)

    monkeypatch.setattr(orch, "publish_log", spy_publish_log)

    async def fake_start_container(**_kwargs: Any) -> tuple[str, str, None, dict[str, int], Any]:
        from app.schemas import SecurityPosture

        return "cid-1", "net-1", None, {}, SecurityPosture(gvisor_enforced=False, runtime="runc")

    async def fake_wait_ready(**_kwargs: Any) -> list[Any]:
        from app.schemas import ServiceHealth

        return [ServiceHealth(name="web", state="RUNNING", port=3000, port_open=True, http_ok=True, is_primary_web=True)]

    monkeypatch.setattr(orch.sandbox_manager, "start_branch_container", fake_start_container)
    monkeypatch.setattr(orch.sandbox_manager, "wait_until_ready", fake_wait_ready)
    monkeypatch.setattr(orch, "_start_runtime_log_stream", lambda *_a, **_kw: None)

    session = await orch.create_session(
        repo_url="https://github.com/Lolimancer-07/UAV_Digital_Twin",
        branches=["main"],
    )
    session_task = orch._session_tasks.get(session.session_id)
    if session_task is not None:
        await session_task

    updated_session = await orch.get_session(session.session_id)
    assert updated_session is not None
    updated_inst: BranchInstance = updated_session.instances[0]
    assert updated_inst.status == "running"
    assert len(build_calls) == 2
    assert any(
        "[auto-heal] Detected TypeScript error in components/twin-3d-viewer.tsx" in ln
        for ln in published_logs
    )
    assert any("TypeScript" in item and "fast-preview" in item for item in updated_inst.auto_heals)


@pytest.mark.asyncio
async def test_session_orchestrator_auto_heal_caps_retries_and_skips_unrecoverable_or_prod(
    isolated_app: Any,
    monkeypatch: Any,
) -> None:
    _app, _settings, orch, _snaps, _redis = isolated_app
    base_dir = orch.sandbox_manager.branch_clone_dir("sess-cap", "main")
    base_dir.mkdir(parents=True, exist_ok=True)
    sys_logs: list[str] = []

    async def _sys_log(msg: str) -> None:
        sys_logs.append(msg)

    async def _noop_build_log(_msg: str) -> None:
        return None

    fast_stack = DetectedStack(mode="standard", preview_mode="fast", has_node=True, resource_profile="polyglot_ml")

    # 1. Capped at max 2 recovery attempts (3 build attempts total: initial + 2 retries)
    attempts = 0

    async def always_failing_chain(**kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        blog = kwargs["build_log"]
        if attempts == 1:
            await blog("ERR_PNPM_OUTDATED_LOCKFILE lockfile mismatch")
        elif attempts == 2:
            await blog("FATAL ERROR: JavaScript heap out of memory")
        else:
            await blog("components/twin-3d-viewer.tsx(1,1): error TS2322: bad")
        raise BuildError(f"fail #{attempts}")

    monkeypatch.setattr(orch, "_build_single_stack", always_failing_chain)
    with pytest.raises(BuildError):
        await orch._build_with_fallbacks(
            session_id="sess-cap",
            instance_id="inst-1",
            branch_name="main",
            branch_slug="main",
            clone_dir=base_dir,
            img_name="img-cap",
            stack=fast_stack.model_copy(update={"mode": "nixpacks"}),
            secondary_urls={},
            public_env={},
            ws_url=None,
            hydrated_vars={},
            build_log=_noop_build_log,
            sys_log=_sys_log,
        )
    assert attempts == 3  # 1 initial + max 2 auto-heals

    # 2. Never retries unrecoverable errors
    unrec_attempts = 0

    async def unrecoverable_build(**kwargs: Any) -> None:
        nonlocal unrec_attempts
        unrec_attempts += 1
        await kwargs["build_log"]("Syntax error in custom script")
        raise BuildError("plain build error")

    monkeypatch.setattr(orch, "_build_single_stack", unrecoverable_build)
    with pytest.raises(BuildError):
        await orch._build_with_fallbacks(
            session_id="sess-unrec",
            instance_id="inst-2",
            branch_name="main",
            branch_slug="main",
            clone_dir=base_dir,
            img_name="img-unrec",
            stack=fast_stack.model_copy(update={"mode": "nixpacks"}),
            secondary_urls={},
            public_env={},
            ws_url=None,
            hydrated_vars={},
            build_log=_noop_build_log,
            sys_log=_sys_log,
        )
    assert unrec_attempts == 1

    # 3. Never bypasses TypeScript errors in production preview mode
    prod_attempts = 0

    async def prod_ts_fail(**kwargs: Any) -> None:
        nonlocal prod_attempts
        prod_attempts += 1
        await kwargs["build_log"]("src/index.ts(5,2): error TS2322: nope")
        raise BuildError("ts failed in prod")

    monkeypatch.setattr(orch, "_build_single_stack", prod_ts_fail)
    with pytest.raises(BuildError):
        await orch._build_with_fallbacks(
            session_id="sess-prod",
            instance_id="inst-3",
            branch_name="main",
            branch_slug="main",
            clone_dir=base_dir,
            img_name="img-prod",
            stack=fast_stack.model_copy(update={"mode": "nixpacks", "preview_mode": "production"}),
            secondary_urls={},
            public_env={},
            ws_url=None,
            hydrated_vars={},
            build_log=_noop_build_log,
            sys_log=_sys_log,
        )
    assert prod_attempts == 1

    # 4. OOM recovery passes node_max_old_space_mb=2048 for 3g profile and succeeds on retry
    oom_opts: list[Any] = []

    async def oom_then_ok(**kwargs: Any) -> None:
        oom_opts.append(kwargs.get("heal_opts"))
        if len(oom_opts) == 1:
            await kwargs["build_log"]("JavaScript heap out of memory")
            raise BuildError("oom")

    monkeypatch.setattr(orch, "_build_single_stack", oom_then_ok)
    await orch._build_with_fallbacks(
        session_id="sess-oom",
        instance_id="inst-4",
        branch_name="main",
        branch_slug="main",
        clone_dir=base_dir,
        img_name="img-oom",
        stack=fast_stack.model_copy(update={"mode": "nixpacks", "resource_profile": "polyglot_ml"}),
        secondary_urls={},
        public_env={},
        ws_url=None,
        hydrated_vars={},
        build_log=_noop_build_log,
        sys_log=_sys_log,
    )
    assert len(oom_opts) == 2
    assert oom_opts[1].node_max_old_space_mb == 2048


@pytest.mark.asyncio
async def test_cache_coordinator_rejects_mismatched_mode_and_health_prober_accepts_live_http_without_supervisor(
    fake_redis: Any,
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    from app.services.build_scheduler import SingleFlightBuildCoordinator, build_cache_tag
    from app.services import health_prober as hp_mod

    class FakeImage:
        def __init__(self, labels: dict[str, str], cmd: list[str]) -> None:
            self.labels = labels
            self.attrs = {"Config": {"Cmd": cmd}}
            self.tagged: list[tuple[str, str]] = []

        def tag(self, repo: str, tag: str = "latest") -> bool:
            self.tagged.append((repo, tag))
            return True

    class FakeImages:
        def __init__(self) -> None:
            self.store: dict[str, FakeImage] = {}
            self.removed: list[str] = []

        def get(self, name: str) -> FakeImage:
            if name not in self.store:
                from docker.errors import ImageNotFound

                raise ImageNotFound(name)
            return self.store[name]

        def remove(self, name: str, **_kw: Any) -> None:
            self.removed.append(name)
            self.store.pop(name, None)

    class FakeDocker:
        def __init__(self) -> None:
            self.images = FakeImages()

    fake_docker = FakeDocker()
    coord = SingleFlightBuildCoordinator(fake_redis, fake_docker)  # type: ignore[arg-type]

    # Legacy poisoned cache (standard CMD cached under polyglot_supervisor key) must be rejected & evicted
    poisoned_tag = build_cache_tag("poison123")
    fake_docker.images.store[poisoned_tag] = FakeImage(labels={}, cmd=["/usr/local/bin/branchbox-entry.sh", "/bin/sh", "-c", "next dev"])
    rebuilt = False

    async def rebuild_fn() -> None:
        nonlocal rebuilt
        rebuilt = True
        fake_docker.images.store["branchbox-inst-1:latest"] = FakeImage(
            labels={"branchbox.mode": "polyglot_supervisor"},
            cmd=["/usr/local/bin/branchbox-entry.sh", "/usr/bin/supervisord"],
        )

    async def _noop_log(_line: str) -> None:
        return None

    hit, _deduped = await coord.execute_or_reuse(
        build_key="poison123",
        instance_id="inst-1",
        instance_img_name="branchbox-inst-1:latest",
        build_fn=rebuild_fn,
        log_cb=_noop_log,
        expected_mode="polyglot_supervisor",
        allow_cache_store=lambda: False,
    )
    assert hit is False
    assert rebuilt is True
    assert poisoned_tag in fake_docker.images.removed
    # allow_cache_store=False prevented storing under the primary key
    assert poisoned_tag not in fake_docker.images.store

    # Health prober: when supervisorctl fails (missing branchbox.conf) yet HTTP returns 200 via Traefik, promote to RUNNING
    class FakeExecRes:
        def __init__(self, out: str) -> None:
            self.output = out.encode("utf-8")

    class FakeContainer:
        status = "running"

        def reload(self) -> None:
            return None

        def exec_run(self, _cmd: list[str], **_kw: Any) -> FakeExecRes:
            raw_proc = "  sl  local_address rem_address   st\n   0: 00000000:0BB8 00000000:0000 0A\n"
            return FakeExecRes(
                "error: <class 'FileNotFoundError'>, [Errno 2] No such file or directory\n"
                '__BB_PORTS__{"3000": true}\n'
                f"__BB_PROCNET__{json.dumps(raw_proc)}\n"
            )

    class ProbeDocker:
        class _Containers:
            def get(self, _cid: str) -> FakeContainer:
                return FakeContainer()

        containers = _Containers()

    async def fake_traefik_probe(*_args: Any, **_kwargs: Any) -> tuple[bool, bool, int | None, str | None]:
        return True, True, 200, None

    monkeypatch.setattr(hp_mod, "probe_http_via_traefik", fake_traefik_probe)
    stack = DetectedStack(
        mode="polyglot_supervisor",
        has_node=True,
        primary_web_port=3000,
        services=[ServiceSpec(name="web", cmd="next dev", port=3000, is_primary_web=True, kind="node_web")],
    )
    health_res = await hp_mod.wait_for_polyglot_ready(
        docker_client=ProbeDocker(),  # type: ignore[arg-type]
        container_id="cid-no-sup",
        router_name="branchbox-inst-1",
        host_header="main--app.localtest.me",
        traefik_api_url="http://traefik:8080",
        traefik_proxy_url="http://traefik:80",
        stack=stack,
        timeout_seconds=10,
        on_services_update=lambda _svcs: _noop_log(""),
        log_cb=_noop_log,
    )
    assert len(health_res) == 1
    assert health_res[0].state == "RUNNING"
    assert health_res[0].http_ok is True


def test_polyglot_prunes_failed_optional_c_binary_and_fails_when_c_only(tmp_path: Path) -> None:
    # 1. Mixed polyglot: optional C binary fails -> removed from supervisord.conf while web service stays
    mixed_dir = tmp_path / "mixed_polyglot"
    mixed_dir.mkdir()
    (mixed_dir / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"start": "node server.js"}}),
        encoding="utf-8",
    )
    mixed_stack = DetectedStack(
        mode="polyglot_supervisor",
        has_node=True,
        has_c=True,
        services=[
            ServiceSpec(
                name="telemetry",
                cmd="/app/bin/telemetry",
                build_cmd="mkdir -p /app/bin && gcc -O2 telemetry.c -o /app/bin/telemetry",
                cwd="/app",
                priority=20,
                kind="c_binary",
            ),
            ServiceSpec(
                name="web",
                cmd="npm start",
                cwd="/app",
                port=3000,
                priority=40,
                is_primary_web=True,
                kind="node_web",
            ),
        ],
    )
    prepare_polyglot_artifacts(mixed_dir, mixed_stack)
    df_text = (mixed_dir / ".branchbox" / "Dockerfile").read_text(encoding="utf-8")
    assert "/tmp/.bb_failed_c_services" in df_text
    assert "bb_prune_supervisor.py" in df_text
    assert (mixed_dir / ".branchbox" / "bb_prune_supervisor.py").is_file()

    conf_copy = tmp_path / "branchbox.conf"
    conf_copy.write_text((mixed_dir / ".branchbox" / "branchbox.conf").read_text(encoding="utf-8"), encoding="utf-8")
    kept, removed = prune_supervisor_conf(
        conf_copy,
        failed_services={"telemetry"},
        c_service_names={"telemetry"},
        non_c_runnable_count=1,
        root_fs=tmp_path / "empty_rootfs",
    )
    assert kept == ["web"]
    assert removed == ["telemetry"]
    pruned_text = conf_copy.read_text(encoding="utf-8")
    assert "[program:web]" in pruned_text
    assert "[program:telemetry]" not in pruned_text

    # 2. C-only repo: missing /app/bin binaries or all C services failed -> fail fast in build
    c_only_dir = tmp_path / "c_only"
    c_only_dir.mkdir()
    c_only_stack = DetectedStack(
        mode="polyglot_supervisor",
        has_c=True,
        services=[
            ServiceSpec(
                name="magick",
                cmd="/app/bin/magick",
                build_cmd="mkdir -p /app/bin && gcc -O2 magick.c -o /app/bin/magick",
                cwd="/app",
                priority=20,
                kind="c_binary",
            ),
            ServiceSpec(
                name="validate",
                cmd="/app/bin/validate",
                build_cmd="mkdir -p /app/bin && gcc -O2 validate.c -o /app/bin/validate",
                cwd="/app",
                priority=20,
                kind="c_binary",
            ),
        ],
    )
    prepare_polyglot_artifacts(c_only_dir, c_only_stack)
    c_only_conf = tmp_path / "c_only_branchbox.conf"
    c_only_conf.write_text(
        (c_only_dir / ".branchbox" / "branchbox.conf").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="no runnable web server found"):
        prune_supervisor_conf(
            c_only_conf,
            failed_services={"magick", "validate"},
            c_service_names={"magick", "validate"},
            non_c_runnable_count=0,
            root_fs=tmp_path / "empty_rootfs",
        )


@pytest.mark.asyncio
async def test_autotools_and_cmake_c_library_repos_fail_fast_at_build_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    async def _fail_if_called(**_kwargs: Any) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(builder_mod, "_build_with_buildx", _fail_if_called)

    # Simulated ImageMagick Autotools C library repo with a C main CLI tool, no web framework/Dockerfile/compose
    im_dir = tmp_path / "ImageMagick"
    (im_dir / "utilities").mkdir(parents=True)
    (im_dir / "configure.ac").write_text("AC_INIT([ImageMagick],[7.1])\n", encoding="utf-8")
    (im_dir / "Makefile.am").write_text("bin_PROGRAMS = magick\n", encoding="utf-8")
    (im_dir / "utilities" / "magick.c").write_text("int main(int argc, char **argv) { return 0; }\n", encoding="utf-8")

    stack = detect_stack(im_dir)
    assert stack.mode == "polyglot_supervisor"

    async def _noop_cb(_msg: str) -> None:
        return None

    with pytest.raises(BuildError, match="C/C\\+\\+ library or CLI repository detected") as exc_info:
        await build_polyglot_image(
            clone_dir=im_dir,
            image_name="img-magick:test",
            stack=stack,
            build_args={},
            docker_buildkit=True,
            log_cb=_noop_cb,
        )
    assert called is False
    assert exc_info.value.error_code == "unsupported_stack"

    diag = classify_failure(exc_info.value, failing_stage="build")
    assert diag.error_code == "unsupported_stack"
    assert diag.failing_stage == "build"
    assert diag.code == "c_library_unsupported"


def test_error_classifier_and_diagnostics_handle_missing_app_bin_exit_127() -> None:
    logs = [
        "[magick] /bin/bash: line 1: /app/bin/magick: No such file or directory",
        "2026-12-13 15:30:01,210 INFO exited: magick (exit status 127; not expected)",
        "health check timed out after 120s waiting on container",
    ]
    cls = classify_build_error("\n".join(logs))
    assert cls["code"] == "missing_binary_or_command"
    assert "healthcheck" not in cls["fix"].lower()

    detail = classify_failure(
        PolyglotStartupError("Timed out after 120s waiting for polyglot service to listen on port 3000"),
        failing_stage="health_probe",
        logs=logs,
    )
    assert detail.error_code == "missing_binary_or_command"
    assert detail.code == "missing_binary_or_command"
    assert detail.retryable_with_overrides is False
    assert "healthcheck" not in detail.suggested_action.lower()
    assert "timeout" not in detail.suggested_action.lower()


def test_error_classifier_python_circular_import_runtime_and_strict_backing_service() -> None:
    circ_logs = [
        "Traceback (most recent call last):",
        '  File "/app/app/main.py", line 2, in <module>',
        "    from app.routes import router",
        '  File "/app/app/routes.py", line 14, in <module>',
        "    from app.main import db",
        "ImportError: cannot import name 'db' from partially initialized module 'app.main' (most likely due to a circular import)",
    ]
    circ_cls = classify_build_error("\n".join(circ_logs))
    assert circ_cls["code"] == "python_circular_import"
    assert circ_cls["file"] == "app/routes.py"
    assert circ_cls["line"] == 14

    circ_diag = classify_failure(
        SandboxStartupError("Service entered fatal state; crashed repeatedly"),
        failing_stage="health_probe",
        logs=circ_logs,
    )
    assert circ_diag.error_code == "python_circular_import"
    assert circ_diag.code == "python_circular_import"
    assert circ_diag.file == "app/routes.py"
    assert circ_diag.line == 14

    # ModuleNotFoundError mentioning 'redis' must NOT misclassify as missing_backing_service
    mod_logs = [
        "Traceback (most recent call last):",
        '  File "/workspace/src/cache_client.py", line 7, in <module>',
        "    import redis",
        "ModuleNotFoundError: No module named 'redis'",
    ]
    mod_cls = classify_build_error("\n".join(mod_logs))
    assert mod_cls["code"] == "python_runtime_error"
    assert "redis" in mod_cls["cause"]
    assert mod_cls["file"] == "src/cache_client.py"
    assert mod_cls["line"] == 7

    mod_diag = classify_failure(
        DeployStartupError("Timed out after 120s waiting on health probe"),
        failing_stage="health",
        logs=mod_logs,
    )
    assert mod_diag.error_code == "python_runtime_error"
    assert mod_diag.code == "python_runtime_error"
    assert mod_diag.file == "src/cache_client.py"
    assert mod_diag.line == 7

    # NameError / AttributeError / SyntaxError in Python tracebacks also classify as python_runtime_error
    for py_err in ("NameError: name 'settings' is not defined", "AttributeError: 'NoneType' object has no attribute 'url'", "SyntaxError: invalid syntax"):
        tb = f'Traceback (most recent call last):\n  File "/app/api.py", line 19, in <module>\n    x = y\n{py_err}\n'
        res = classify_build_error(tb)
        assert res["code"] == "python_runtime_error"
        assert res["file"] == "api.py"
        assert res["line"] == 19

    # Explicit Postgres / Redis connection refusal classifies as missing_backing_service
    db_logs = [
        "psycopg.OperationalError: connection failed: connection to server at 'tenant-pgbouncer' (172.18.0.5), port 6432 failed: Connection refused",
    ]
    db_cls = classify_build_error("\n".join(db_logs))
    assert db_cls["code"] == "missing_backing_service"
    db_diag = classify_failure(
        DeployStartupError("Container crashed"),
        failing_stage="health",
        logs=db_logs,
    )
    assert db_diag.error_code == "missing_backing_service"


def test_prune_supervisor_strips_any_missing_app_bin_and_fails_fast_when_empty(tmp_path: Path) -> None:
    conf = tmp_path / "supervisord.conf"
    bin_dir = tmp_path / "app" / "bin"
    bin_dir.mkdir(parents=True)
    conf.write_text(
        "[supervisord]\nnodaemon=true\n\n"
        "[program:aux_worker]\ncommand=/app/bin/aux_worker\n\n"
        "[program:web]\ncommand=uvicorn main:app --host 0.0.0.0 --port 3000\n",
        encoding="utf-8",
    )
    kept, removed = prune_supervisor_conf(
        conf,
        failed_services=set(),
        c_service_names=set(),
        non_c_runnable_count=1,
        root_fs=tmp_path,
    )
    assert removed == ["aux_worker"]
    assert kept == ["web"]
    assert "[program:aux_worker]" not in conf.read_text(encoding="utf-8")

    # When only /app/bin/* programs exist and fail, fail fast with exact repository message
    only_c_conf = tmp_path / "only_c.conf"
    only_c_conf.write_text("[program:libtool]\ncommand=/app/bin/libtool\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="C/C\\+\\+ library or CLI repository detected"):
        prune_supervisor_conf(
            only_c_conf,
            failed_services={"libtool"},
            c_service_names={"libtool"},
            non_c_runnable_count=0,
            root_fs=tmp_path,
        )
