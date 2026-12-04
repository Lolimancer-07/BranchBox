from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.schemas import DetectedStack, ServiceSpec, SessionOverrides
from app.services import repo_cache
from app.services.build_scheduler import (
    BUILD_ADMISSION_KEY_PREFIX,
    BUILD_SESSION_SLOT_KEY_PREFIX,
    PRIORITY_BACKGROUND,
    PRIORITY_INTERACTIVE,
    PriorityBuildScheduler,
    SingleFlightBuildCoordinator,
    build_cache_tag,
    compute_build_key,
    img_refs_key,
)
from app.services.builder import (
    PREWARMED_BASE_NODE20,
    PREWARMED_BASE_POLYGLOT,
    PREWARMED_BASE_PYTHON_ML,
    select_prewarmed_base_image,
)
from app.services.warm_pool import WarmPoolManager
from docker.errors import ImageNotFound
from pydantic import ValidationError


class FakeImage:
    def __init__(self, registry: FakeImages, image_id: str) -> None:
        self.registry = registry
        self.id = image_id
        self.tags: list[str] = []

    def tag(self, repository: str, tag: str | None = None) -> bool:
        ref = f"{repository}:{tag or 'latest'}"
        self.registry.images[ref] = self
        self.tags.append(ref)
        return True


class FakeImages:
    def __init__(self) -> None:
        self.images: dict[str, FakeImage] = {}

    def add(self, ref: str) -> FakeImage:
        image = FakeImage(self, f"sha256:{ref}")
        self.images[ref] = image
        return image

    def get(self, ref: str) -> FakeImage:
        try:
            return self.images[ref]
        except KeyError as exc:
            raise ImageNotFound(ref) from exc


class FakeDocker:
    def __init__(self) -> None:
        self.images = FakeImages()


@pytest.mark.asyncio
async def test_scheduler_enforces_global_limit() -> None:
    scheduler = PriorityBuildScheduler(max_concurrent=2, per_session_limit=2)
    release = asyncio.Event()

    async def worker(session_id: str) -> None:
        async with scheduler.slot(session_id):
            await release.wait()

    tasks = [
        asyncio.create_task(worker("s1")),
        asyncio.create_task(worker("s2")),
        asyncio.create_task(worker("s3")),
    ]
    await asyncio.sleep(0.05)
    assert scheduler.active_count == 2
    assert scheduler.waiting_count == 1

    release.set()
    await asyncio.gather(*tasks)
    assert scheduler.active_count == 0


@pytest.mark.asyncio
async def test_scheduler_enforces_per_session_limit() -> None:
    scheduler = PriorityBuildScheduler(max_concurrent=4, per_session_limit=1)
    release = asyncio.Event()

    async def worker() -> None:
        async with scheduler.slot("same-session"):
            await release.wait()

    tasks = [asyncio.create_task(worker()), asyncio.create_task(worker())]
    await asyncio.sleep(0.05)
    assert scheduler.active_count == 1
    assert scheduler.waiting_count == 1

    release.set()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_scheduler_prioritizes_interactive_over_background() -> None:
    scheduler = PriorityBuildScheduler(max_concurrent=1, per_session_limit=1)
    order: list[str] = []
    release_first = asyncio.Event()

    async def worker(name: str, priority: int) -> None:
        async with scheduler.slot(name, priority=priority):
            order.append(name)
            if name == "holder":
                await release_first.wait()

    holder = asyncio.create_task(worker("holder", PRIORITY_INTERACTIVE))
    await asyncio.sleep(0.02)
    background = asyncio.create_task(worker("background", PRIORITY_BACKGROUND))
    interactive = asyncio.create_task(worker("interactive", PRIORITY_INTERACTIVE))
    await asyncio.sleep(0.05)

    release_first.set()
    await asyncio.gather(holder, background, interactive)
    assert order == ["holder", "interactive", "background"]


@pytest.mark.asyncio
async def test_scheduler_redis_admission_reserves_and_releases_slots(fake_redis: Any) -> None:
    scheduler = PriorityBuildScheduler(
        max_concurrent=1,
        per_session_limit=2,
        redis_client=fake_redis,
        lock_ttl_seconds=60,
    )

    first_release = asyncio.Event()

    async def hold(session_id: str) -> None:
        async with scheduler.slot(session_id):
            await first_release.wait()

    first = asyncio.create_task(hold("s1"))
    await asyncio.sleep(0.01)
    assert scheduler.active_count == 1

    second = asyncio.create_task(hold("s2"))
    await asyncio.sleep(0.05)
    assert scheduler.waiting_count == 1
    first_release.set()
    await asyncio.gather(first, second)
    assert scheduler.active_count == 0

    # Admission tokens are released on exit; a fresh session acquires immediately.
    async with scheduler.slot("s3"):
        assert scheduler.active_count == 1
    assert scheduler.active_count == 0
    assert await fake_redis.get("branchbox:buildsess:s3") is None


@pytest.mark.asyncio
async def test_scheduler_redis_admission_enforces_per_session_limit(fake_redis: Any) -> None:
    scheduler = PriorityBuildScheduler(
        max_concurrent=4,
        per_session_limit=1,
        redis_client=fake_redis,
        lock_ttl_seconds=60,
    )
    release = asyncio.Event()

    async def hold() -> None:
        async with scheduler.slot("same-session"):
            await release.wait()

    first = asyncio.create_task(hold())
    await asyncio.sleep(0.01)
    second = asyncio.create_task(hold())
    await asyncio.sleep(0.05)
    assert scheduler.waiting_count == 1

    release.set()
    await asyncio.gather(first, second)
    assert scheduler.active_count == 0
    assert await fake_redis.get("branchbox:buildsess:same-session") is None


@pytest.mark.asyncio
async def test_scheduler_redis_admission_falls_back_to_queue_when_slot_busy(fake_redis: Any) -> None:
    scheduler = PriorityBuildScheduler(
        max_concurrent=1,
        per_session_limit=2,
        redis_client=fake_redis,
        lock_ttl_seconds=60,
    )

    first_release = asyncio.Event()

    async def hold(session_id: str) -> None:
        async with scheduler.slot(session_id):
            await first_release.wait()

    first = asyncio.create_task(hold("holder"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(hold("queued"))
    await asyncio.sleep(0.05)
    assert scheduler.waiting_count == 1
    first_release.set()
    await asyncio.gather(first, second)


@pytest.mark.asyncio
async def test_single_flight_coalesces_identical_builds_and_tracks_refs(fake_redis: Any) -> None:
    docker = FakeDocker()
    coordinator = SingleFlightBuildCoordinator(fake_redis, docker)  # type: ignore[arg-type]
    build_calls = 0

    async def build_fn() -> None:
        nonlocal build_calls
        build_calls += 1
        await asyncio.sleep(0.05)
        for idx in range(3):
            docker.images.add(f"instance-{idx}:latest")

    results = await asyncio.gather(
        *(
            coordinator.execute_or_reuse(
                build_key="abc123",
                instance_id=f"inst-{idx}",
                instance_img_name=f"instance-{idx}:latest",
                build_fn=build_fn,
                log_cb=lambda _line: asyncio.sleep(0),
            )
            for idx in range(3)
        )
    )

    assert build_calls == 1
    assert results[0] == (False, False)
    assert all(cache_hit and deduped for cache_hit, deduped in results[1:])
    cache_tag = build_cache_tag("abc123")
    for idx in range(3):
        assert await fake_redis.scard(img_refs_key(cache_tag)) == 3
        assert docker.images.get(f"instance-{idx}:latest") is docker.images.get(cache_tag)

    # A later build with the same key is served from the local image cache.
    later_calls = 0

    async def later_build() -> None:
        nonlocal later_calls
        later_calls += 1

    cache_hit, deduped = await coordinator.execute_or_reuse(
        build_key="abc123",
        instance_id="inst-later",
        instance_img_name="instance-later:latest",
        build_fn=later_build,
        log_cb=lambda _line: asyncio.sleep(0),
    )
    assert (cache_hit, deduped) == (True, False)
    assert later_calls == 0

    await coordinator.release_instance_refs("inst-0")
    assert await fake_redis.scard(img_refs_key(cache_tag)) == 3  # inst-1, inst-2, inst-later


def test_build_key_ignores_secret_values_and_scopes_private_repos() -> None:
    stack = DetectedStack(
        services=[
            ServiceSpec(
                name="app",
                cmd="run",
                env={"API_TOKEN": "secret-one", "PUBLIC_FLAG": "on"},
            )
        ]
    )
    same_stack = stack.model_copy(
        update={
            "services": [
                ServiceSpec(
                    name="app",
                    cmd="run",
                    env={"API_TOKEN": "secret-two", "PUBLIC_FLAG": "on"},
                )
            ]
        }
    )
    key = compute_build_key(
        canonical_repo_url="https://github.com/acme/app",
        commit_sha="deadbeef",
        stack=stack,
        public_env={},
        owner_id="user:alice",
        is_private=False,
    )
    same_key = compute_build_key(
        canonical_repo_url="https://github.com/acme/app",
        commit_sha="deadbeef",
        stack=same_stack,
        public_env={},
        owner_id="user:bob",
        is_private=False,
    )
    private_key = compute_build_key(
        canonical_repo_url="https://github.com/acme/app",
        commit_sha="deadbeef",
        stack=stack,
        public_env={},
        owner_id="user:bob",
        is_private=True,
    )
    assert key == same_key
    assert private_key != key


def test_mirror_keys_isolate_private_repos_per_owner() -> None:
    public_a = repo_cache.compute_mirror_key(
        "https://github.com/acme/app", owner_scope="alice", is_private=False
    )
    public_b = repo_cache.compute_mirror_key(
        "https://github.com/acme/app", owner_scope="bob", is_private=False
    )
    private_a = repo_cache.compute_mirror_key(
        "https://github.com/acme/app", owner_scope="alice", is_private=True
    )
    private_b = repo_cache.compute_mirror_key(
        "https://github.com/acme/app", owner_scope="bob", is_private=True
    )
    assert public_a == public_b
    assert private_a != private_b
    assert private_a != public_a


@pytest.mark.asyncio
async def test_mirror_clone_falls_back_to_direct_shallow_clone(monkeypatch: Any, tmp_path: Any) -> None:
    calls: list[str] = []

    async def failing_run(*_args: Any, **_kwargs: Any) -> int:
        return 1

    async def fake_shallow(
        clone_url: str,
        branch: str,
        dest_dir: Any,
        log_cb: Any,
        **_kwargs: Any,
    ) -> str:
        del clone_url, branch, log_cb
        calls.append("shallow")
        dest_dir.mkdir(parents=True, exist_ok=True)
        return "f" * 40

    monkeypatch.setattr(repo_cache, "_run_streaming_command", failing_run)
    monkeypatch.setattr(repo_cache, "shallow_clone_repo", fake_shallow)

    sha, cache_hit = await repo_cache.clone_with_mirror_cache(
        clone_url="https://github.com/acme/app",
        branch="main",
        dest_dir=tmp_path / "clone",
        cache_dir=tmp_path / "mirrors",
        owner_scope="alice",
        log_cb=lambda _line: asyncio.sleep(0),
    )
    assert calls == ["shallow"]
    assert sha == "f" * 40
    assert cache_hit is False


@pytest.mark.asyncio
async def test_mirror_clone_disabled_uses_direct_clone(monkeypatch: Any, tmp_path: Any) -> None:
    calls: list[str] = []

    async def fake_shallow(
        clone_url: str,
        branch: str,
        dest_dir: Any,
        log_cb: Any,
        **_kwargs: Any,
    ) -> str:
        del clone_url, branch, log_cb
        calls.append("shallow")
        dest_dir.mkdir(parents=True, exist_ok=True)
        return "a" * 40

    monkeypatch.setattr(repo_cache, "shallow_clone_repo", fake_shallow)
    sha, cache_hit = await repo_cache.clone_with_mirror_cache(
        clone_url="https://github.com/acme/app",
        branch="main",
        dest_dir=tmp_path / "clone",
        cache_dir=tmp_path / "mirrors",
        owner_scope="alice",
        log_cb=lambda _line: asyncio.sleep(0),
        enabled=False,
    )
    assert calls == ["shallow"]
    assert sha == "a" * 40
    assert cache_hit is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"root_subdir": "../../etc"},
        {"dockerfile_path": "/etc/passwd"},
        {"selected_apps": ["../outside"]},
    ],
)
def test_session_overrides_cannot_escape_clone_root(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SessionOverrides(**kwargs)


def test_select_prewarmed_base_image_prefers_matching_cached_variant() -> None:
    docker = FakeDocker()
    docker.images.add(PREWARMED_BASE_NODE20)
    docker.images.add(PREWARMED_BASE_PYTHON_ML)
    docker.images.add(PREWARMED_BASE_POLYGLOT)

    node_stack = DetectedStack(has_node=True)
    py_ml_stack = DetectedStack(has_python=True, has_ml=True)
    polyglot_stack = DetectedStack(has_node=True, has_python=True, has_c=True)

    assert select_prewarmed_base_image(node_stack, docker) == PREWARMED_BASE_NODE20  # type: ignore[arg-type]
    assert select_prewarmed_base_image(py_ml_stack, docker) == PREWARMED_BASE_PYTHON_ML  # type: ignore[arg-type]
    assert select_prewarmed_base_image(polyglot_stack, docker) == PREWARMED_BASE_POLYGLOT  # type: ignore[arg-type]
    assert select_prewarmed_base_image(node_stack, docker, force_cold=True) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_scheduler_redis_admission_blocks_until_external_lease_released(fake_redis: Any) -> None:
    import time

    scheduler = PriorityBuildScheduler(
        max_concurrent=1,
        per_session_limit=2,
        redis_client=fake_redis,
        lock_ttl_seconds=60,
    )
    global_key = f"{BUILD_ADMISSION_KEY_PREFIX}zset"
    other_sess_key = f"{BUILD_SESSION_SLOT_KEY_PREFIX}external"
    await fake_redis.zadd(global_key, {"external-token": time.time()})
    await fake_redis.zadd(other_sess_key, {"external-token": time.time()})

    entered = asyncio.Event()

    async def worker() -> None:
        async with scheduler.slot("s-wait"):
            entered.set()

    task = asyncio.create_task(worker())
    await asyncio.sleep(0.08)
    assert not entered.is_set()

    await fake_redis.zrem(global_key, "external-token")
    await fake_redis.zrem(other_sess_key, "external-token")
    await asyncio.wait_for(task, timeout=2.0)
    assert entered.is_set()


@pytest.mark.asyncio
async def test_warm_pool_manager_and_prewarm_endpoint(isolated_app: Any) -> None:
    from fastapi.testclient import TestClient

    app, settings, _orch, _snaps, _redis = isolated_app
    docker = app.state.docker
    docker.images.add(PREWARMED_BASE_NODE20)
    settings.warm_pool_enabled = True
    settings.warm_pool_target_count = 1
    manager = WarmPoolManager(settings=settings, docker_client=docker)
    res = await manager.run_prewarm()
    assert res.status == "ok"
    assert PREWARMED_BASE_NODE20 in res.prewarmed_images
    assert res.warm_pool_ready == 1

    tc = TestClient(app)
    unauth = tc.post("/api/system/prewarm")
    assert unauth.status_code == 401

    user_login = tc.post("/api/auth/login", json={"access_key": "user-passcode-123", "mode": "passcode"})
    assert user_login.status_code == 200
    tok = tc.post(
        "/api/auth/token",
        headers={"X-CSRF-Token": user_login.json()["csrf_token"], "Origin": "http://localhost:3002"},
    ).json()["token"]
    forbidden = tc.post("/api/system/prewarm", headers={"Authorization": f"Bearer {tok}"})
    assert forbidden.status_code == 403

    admin_res = tc.post("/api/system/prewarm", headers={"X-BranchBox-Admin-Key": "admin-bypass-456"})
    assert admin_res.status_code == 200
    body = admin_res.json()
    assert body["status"] == "ok"
    assert body["warm_pool_ready"] == 1
