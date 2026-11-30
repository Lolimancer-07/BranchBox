import json
import secrets
import time

from fastapi import HTTPException, Request, status
from redis.asyncio import Redis

from app.config import Settings
from app.schemas import RateLimitStatus


WINDOW_SECONDS = 3600


def extract_client_ip(request: Request) -> str:
    """Safely resolve client IP from Traefik X-Real-IP / X-Forwarded-For or peer socket."""
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip

    forwarded_for = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded_for:
        first_hop = forwarded_for.split(",", 1)[0].strip()
        if first_hop:
            return first_hop

    if request.client and request.client.host:
        return request.client.host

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
    """Redis sliding-window per-IP rate limiter & global active-session capacity guard."""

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

    async def count_active_sessions(self) -> int:
        active = 0
        async for key in self.redis.scan_iter(match="branchbox:session:*"):
            raw = await self.redis.get(key)
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
                if parsed.get("status") != "stopped":
                    active += 1
            except Exception:
                continue
        return active

    async def get_status(self, request: Request) -> RateLimitStatus:
        limit = self.settings.rate_limit_sessions_per_hour
        max_active = self.settings.max_active_sessions
        active = await self.count_active_sessions()

        if self.is_admin_bypass(request):
            return RateLimitStatus(
                limit=limit,
                remaining=limit,
                reset_seconds=0,
                active_sessions=active,
                max_active_sessions=max_active,
                bypassed=True,
            )

        ip = extract_client_ip(request)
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

    async def check_and_consume(self, request: Request) -> RateLimitStatus:
        limit = self.settings.rate_limit_sessions_per_hour
        max_active = self.settings.max_active_sessions
        active = await self.count_active_sessions()

        if self.is_admin_bypass(request):
            return RateLimitStatus(
                limit=limit,
                remaining=limit,
                reset_seconds=0,
                active_sessions=active,
                max_active_sessions=max_active,
                bypassed=True,
            )

        if active >= max_active:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    f"BranchBox is at active capacity ({active}/{max_active} active sandboxes). "
                    "Please retry shortly as idle sandboxes expire."
                ),
                headers={
                    "Retry-After": "60",
                    "X-Active-Sessions": str(active),
                    "X-Max-Active-Sessions": str(max_active),
                },
            )

        ip = extract_client_ip(request)
        key = self.ip_window_key(ip)
        now = time.time()
        window_start = now - WINDOW_SECONDS

        pipe = self.redis.pipeline(transaction=True)
        pipe.zremrangebyscore(key, "-inf", window_start)
        pipe.zcard(key)
        _, current_count = await pipe.execute()
        count = int(current_count)

        if count >= limit:
            oldest = await self.redis.zrange(key, 0, 0, withscores=True)
            reset_seconds = WINDOW_SECONDS
            if oldest:
                oldest_ts = float(oldest[0][1])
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

        member = f"{now:.6f}:{secrets.token_hex(4)}"
        write_pipe = self.redis.pipeline(transaction=True)
        write_pipe.zadd(key, {member: now})
        write_pipe.expire(key, WINDOW_SECONDS + 120)
        await write_pipe.execute()

        remaining = max(0, limit - (count + 1))
        return RateLimitStatus(
            limit=limit,
            remaining=remaining,
            reset_seconds=WINDOW_SECONDS,
            active_sessions=active + 1,
            max_active_sessions=max_active,
            bypassed=False,
        )
