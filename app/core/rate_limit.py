from __future__ import annotations

import time
from collections.abc import Awaitable
from typing import cast

from redis.asyncio import Redis

from app.core.errors import RateLimitError

_FIXED_WINDOW_INCREMENT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


async def enforce_rate_limit(
    *, redis: Redis, key: str, limit_per_minute: int, window_seconds: int = 60
) -> None:
    """Fixed-window per-key rate limit backed by Redis (AI_REQUESTS_PER_MINUTE).

    One atomic Lua call increments and expires the counter; the window key
    rotates every ``window_seconds`` so no separate reset job is needed.
    ``limit_per_minute <= 0`` disables the limit (used by tests/lab).
    """
    if limit_per_minute <= 0:
        return
    window = int(time.time()) // window_seconds
    redis_key = f"ai:ratelimit:{key}:{window}"
    # Keep INCR and first-write expiry atomic. Separate calls can leave one
    # immortal key per user/window if the connection drops between them.
    # redis-py types EVAL as returning ``Awaitable[str] | str`` and its args
    # as text; Lua receives every ARGV as a string anyway. The script returns
    # the INCR count, an integer reply.
    current = int(
        await cast(
            "Awaitable[int]",
            redis.eval(_FIXED_WINDOW_INCREMENT, 1, redis_key, str(window_seconds)),
        )
    )
    if current > limit_per_minute:
        raise RateLimitError(
            f"Rate limit exceeded: max {limit_per_minute} AI job requests per minute",
            details={"limit_per_minute": limit_per_minute, "window_seconds": window_seconds},
        )
