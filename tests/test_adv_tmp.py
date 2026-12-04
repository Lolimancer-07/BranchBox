from __future__ import annotations
import asyncio
from typing import Any
import pytest
from app.services.build_scheduler import PriorityBuildScheduler


@pytest.mark.asyncio
async def test_debug_redis_admission(fake_redis: Any) -> None:
    scheduler = PriorityBuildScheduler(max_concurrent=1, per_session_limit=2, redis_client=fake_redis, lock_ttl_seconds=60)
    e1, e2 = asyncio.Event(), asyncio.Event()

    async def hold(session_id: str, ev: asyncio.Event) -> None:
        async with scheduler.slot(session_id):
            await ev.wait()

    first = asyncio.create_task(hold("s1", e1))
    await asyncio.sleep(0.01)
    print("A", scheduler.active_count, scheduler.waiting_count)
    second = asyncio.create_task(hold("s2", e2))
    await asyncio.sleep(0.05)
    print("B", scheduler.active_count, scheduler.waiting_count)
    e1.set()
    await asyncio.gather(first, second)
    print("C", scheduler.active_count, scheduler.waiting_count)
