from __future__ import annotations

import ipaddress
import secrets
import time
from collections.abc import Awaitable
from typing import Any, cast

from fastapi import HTTPException, Request, status
from redis.asyncio import Redis

from app.config import Settings
from app.schemas import RateLimitStatus

WINDOW_SECONDS = 3600
ACTIVE_INSTANCES_SET_KEY = "branchbox:active_instances"

# Atomic sliding-window check-and-consume script.
# KEYS[1] = rate limit zset key
# ARGV[1] = window_start_ts, ARGV[2] = now_ts, ARGV[3] = limit, ARGV[4] = cost,
# ARGV[5] = ttl_seconds, ARGV[6] = unique_prefix
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local window_start = tonumber(ARGV[1])
local now_ts = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])
local prefix = ARGV[6]

redis.call('ZREMRANGEBYSCORE', key, '-inf', window_start)
local current = tonumber(redis.call('ZCARD', key))
if (current + cost) > limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local oldest_ts = now_ts
    if #oldest >= 2 then
        oldest_ts = tonumber(oldest[2])
    end
    return {0, current, tostring(oldest_ts)}
end

for i = 1, cost do
    redis.call('ZADD', key, now_ts, prefix .. ':' .. tostring(i))
end
redis.call('EXPIRE', key, ttl)
return {1, current + cost, tostring(now_ts)}
"""


def _is_trusted_proxy(peer_host: str | None, settings: Settings | None) -> bool:
    if not peer_host:
        return False
    cleaned = peer_host.strip().split("%", 1)[0]
    try:
        peer_ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return cleaned in {"localhost", "testclient"}
    nets = (
        settings.parse_trusted_proxy_networks()
        if settings is not None
        else [ipaddress.ip_network("127.0.0.1/32"), ipaddress.ip_network("::1/128")]
    )
    return any(peer_ip in net for net in nets)


def _parse_valid_ip(candidate: str) -> str | None:
    cleaned = candidate.strip().split("%", 1)[0]
    try:
        return str(ipaddress.ip_address(cleaned))
    except ValueError:
        return None


def extract_client_ip(request: Request, settings: Settings | None = None) -> str:
    """Resolve client IP from trusted proxy headers ONLY when peer is in TRUSTED_PROXY_CIDRS."""
    peer_host = request.client.host if request.client and request.client.host else None
    if _is_trusted_proxy(peer_host, settings):
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            valid = _parse_valid_ip(real_ip)
            if valid:
                return valid
        forwarded_for = (request.headers.get("x-forwarded-for") or "").strip()
        if forwarded_for:
            # Walk right-to-left skipping trusted proxies to prevent spoofed left-most XFF hops
            hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
            for hop in reversed(hops):
                valid = _parse_valid_ip(hop)
                if valid and not _is_trusted_proxy(valid, settings):
                    return valid
            if hops:
                valid = _parse_valid_ip(hops[0])
                if valid:
                    return valid

    if peer_host:
        return _parse_valid_ip(peer_host) or peer_host
    return "unknown"


def rate_limit_headers(info: RateLimitStatus) -> dict[str, str]:
    return {
        "X-RateLimit-Limit": str(info.limit),
        "X-RateLimit-Remaining": str(info.remaining),
        "X-RateLimit-Reset": str(info.reset_seconds),
        "X-Active-Sessions": str(info.active_sessions),
        "X-Max-Active-Sessions": str(info.max_active_sessions),
    }


class RateLimiter:
    """Atomic Redis sliding-window rate limiter & O(1) active-instance capacity guard."""

    def __init__(self, settings: Settings, redis_client: Redis) -> None:
        self.settings = settings
        self.redis = redis_client

    @staticmethod
    def ip_window_key(ip: str) -> str:
        return f"branchbox:ratelimit:ip:{ip}"

    def is_admin_bypass(self, request: Request) -> bool:
        expected = self.settings.admin_bypass_token.strip()
        if not expected:
            return False
        provided = (request.headers.get("x-branchbox-admin-key") or "").strip()
        if not provided:
            return False
        return secrets.compare_digest(provided, expected)

    async def mark_instances_active(self, instance_ids: list[str]) -> None:
        if instance_ids:
            await cast(Awaitable[int], self.redis.sadd(ACTIVE_INSTANCES_SET_KEY, *instance_ids))

    async def mark_instances_inactive(self, instance_ids: list[str]) -> None:
        if instance_ids:
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, *instance_ids))

    async def count_active_instances(self) -> int:
        return int(await cast(Awaitable[int], self.redis.scard(ACTIVE_INSTANCES_SET_KEY)))

    async def count_active_sessions(self) -> int:
        return await self.count_active_instances()

    async def get_status(self, request: Request) -> RateLimitStatus:
        limit = self.settings.rate_limit_sessions_per_hour
        max_active = self.settings.max_active_sessions
        active = await self.count_active_instances()

        if self.is_admin_bypass(request):
            return RateLimitStatus(
                limit=limit,
                remaining=limit,
                reset_seconds=0,
                active_sessions=active,
                max_active_sessions=max_active,
                bypassed=True,
            )

        ip = extract_client_ip(request, self.settings)
        key = self.ip_window_key(ip)
        now = time.time()
        window_start = now - WINDOW_SECONDS

        await self.redis.zremrangebyscore(key, "-inf", window_start)
        count = int(await self.redis.zcard(key))
        remaining = max(0, limit - count)

        reset_seconds = WINDOW_SECONDS
        if count > 0:
            oldest = await self.redis.zrange(key, 0, 0, withscores=True)
            if oldest:
                oldest_ts = float(oldest[0][1])
                reset_seconds = max(1, int(oldest_ts + WINDOW_SECONDS - now))

        return RateLimitStatus(
            limit=limit,
            remaining=remaining,
            reset_seconds=reset_seconds,
            active_sessions=active,
            max_active_sessions=max_active,
            bypassed=False,
        )

    async def check_action_rate(
        self,
        request: Request,
        *,
        bucket: str,
        limit: int = 60,
        window_seconds: int = 3600,
    ) -> None:
        if self.is_admin_bypass(request):
            return
        ip = extract_client_ip(request, self.settings)
        key = f"branchbox:ratelimit:action:{bucket}:{ip}"
        now = time.time()
        window_start = now - window_seconds
        prefix = f"{now:.6f}:{secrets.token_hex(6)}"
        result = await cast(
            Awaitable[Any],
            self.redis.eval(
                _SLIDING_WINDOW_LUA,
                1,
                key,
                str(window_start),
                str(now),
                str(limit),
                "1",
                str(window_seconds + 60),
                prefix,
            ),
        )
        if int(result[0]) != 1:
            oldest_ts = float(result[2])
            reset_seconds = max(1, int(oldest_ts + window_seconds - now))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many '{bucket}' requests. Retry in {reset_seconds}s.",
                headers={"Retry-After": str(reset_seconds)},
            )

    async def check_and_consume(
        self,
        request: Request,
        *,
        requested_instances: int = 1,
        check_capacity: bool = True,
    ) -> RateLimitStatus:
        limit = self.settings.rate_limit_sessions_per_hour
        max_active = self.settings.max_active_sessions
        active = await self.count_active_instances()

        if self.is_admin_bypass(request):
            return RateLimitStatus(
                limit=limit,
                remaining=limit,
                reset_seconds=0,
                active_sessions=active,
                max_active_sessions=max_active,
                bypassed=True,
            )

        if check_capacity and (active + requested_instances) > max_active:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    f"BranchBox is at active capacity ({active}/{max_active} active branch instances). "
                    "Please retry shortly as idle sandboxes expire."
                ),
                headers={
                    "Retry-After": "60",
                    "X-Active-Sessions": str(active),
                    "X-Max-Active-Sessions": str(max_active),
                },
            )

        ip = extract_client_ip(request, self.settings)
        key = self.ip_window_key(ip)
        now = time.time()
        window_start = now - WINDOW_SECONDS
        prefix = f"{now:.6f}:{secrets.token_hex(6)}"
        cost = max(1, requested_instances)

        result = await cast(
            Awaitable[Any],
            self.redis.eval(
                _SLIDING_WINDOW_LUA,
                1,
                key,
                str(window_start),
                str(now),
                str(limit),
                str(cost),
                str(WINDOW_SECONDS + 120),
                prefix,
            ),
        )
        allowed = int(result[0]) == 1
        new_count = int(result[1])
        oldest_ts = float(result[2])

        if not allowed:
            reset_seconds = max(1, int(oldest_ts + WINDOW_SECONDS - now))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Rate limit exceeded: maximum {limit} sandbox launches per hour per IP. "
                    f"Please wait {reset_seconds}s before launching another session."
                ),
                headers={
                    "Retry-After": str(reset_seconds),
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(reset_seconds),
                    "X-Active-Sessions": str(active),
                    "X-Max-Active-Sessions": str(max_active),
                },
            )

        remaining = max(0, limit - new_count)
        return RateLimitStatus(
            limit=limit,
            remaining=remaining,
            reset_seconds=WINDOW_SECONDS,
            active_sessions=active + (requested_instances if check_capacity else 0),
            max_active_sessions=max_active,
            bypassed=False,
        )
