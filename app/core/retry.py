"""Retry backoff shared by the provider retry loops."""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable

SleepFn = Callable[[float], Awaitable[None]]
RandomFn = Callable[[], float]


def backoff_delay(
    retry_index: int,
    *,
    base_seconds: float,
    max_seconds: float,
    rng: RandomFn = random.random,
) -> float:
    """Exponential backoff with equal jitter.

    `retry_index` is 0 for the first retry. The un-jittered ceiling is
    `min(max_seconds, base_seconds * 2**retry_index)`; the returned delay is
    uniform in [ceiling / 2, ceiling] so concurrent callers that failed
    together do not retry in lockstep, yet never retry "instantly".
    """
    if base_seconds <= 0 or max_seconds <= 0:
        return 0.0
    ceiling = min(max_seconds, base_seconds * (2 ** max(0, retry_index)))
    return float(ceiling / 2 + rng() * ceiling / 2)
