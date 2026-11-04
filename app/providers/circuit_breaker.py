from __future__ import annotations

import time

from redis.asyncio import Redis

from app.core.config import get_settings
from app.models.enums import ProviderAccount

# How long one half-open probe may hold the lease before another caller is
# allowed to probe (covers one provider call plus its timeout headroom).
_PROBE_LEASE_SECONDS = 30


class ProviderCircuitBreaker:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self.settings = get_settings()

    def _failure_key(self, account: ProviderAccount) -> str:
        return f"ai:circuit:{account}:failures"

    def _open_key(self, account: ProviderAccount) -> str:
        return f"ai:circuit:{account}:open_until"

    def _probe_key(self, account: ProviderAccount) -> str:
        return f"ai:circuit:{account}:probe"

    async def is_open(self, account: ProviderAccount) -> bool:
        """True while callers must stay away from this account.

        Closed -> open after `provider_circuit_failure_threshold` failures, for
        `provider_cooldown_seconds`. The open marker deliberately outlives the
        cooldown (2x): a marker whose `open_until` is in the past means
        *half-open* -- the cooldown is over but nobody has proved the account
        healthy yet. In that state exactly one caller at a time (a short Redis
        lease) is let through as the probe; everyone else still sees it as
        open. The probe's `record_success` closes the circuit; its
        `record_failure` re-opens it for a fresh cooldown. A probe that never
        reports back (its lease expires) simply lets the next caller probe.
        """
        value = await self.redis.get(self._open_key(account))
        if not value:
            return False
        if float(value) > time.time():
            return True
        acquired = await self.redis.set(
            self._probe_key(account), "1", nx=True, ex=_PROBE_LEASE_SECONDS
        )
        return not acquired

    async def record_success(self, account: ProviderAccount) -> None:
        await self.redis.delete(
            self._failure_key(account), self._open_key(account), self._probe_key(account)
        )

    async def record_failure(self, account: ProviderAccount) -> None:
        open_value = await self.redis.get(self._open_key(account))
        half_open = bool(open_value) and float(open_value) <= time.time()
        failures = await self.redis.incr(self._failure_key(account))
        await self.redis.expire(
            self._failure_key(account), self.settings.provider_cooldown_seconds * 2
        )
        if half_open or failures >= self.settings.provider_circuit_failure_threshold:
            open_until = time.time() + self.settings.provider_cooldown_seconds
            await self.redis.set(
                self._open_key(account),
                open_until,
                ex=self.settings.provider_cooldown_seconds * 2,
            )
            await self.redis.delete(self._probe_key(account))
