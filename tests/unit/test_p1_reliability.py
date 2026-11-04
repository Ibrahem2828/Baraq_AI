"""P1 reliability: embedding circuit semantics, half-open probing, and the
cached readiness checks."""

from __future__ import annotations

import time
import uuid
from typing import Any, cast

import pytest
from redis.asyncio import Redis

import app.api.v1.health as health
from app.core.config import get_settings
from app.core.errors import ProviderError, ValidationFailure
from app.models.enums import Provider, ProviderAccount, QualityTier
from app.providers.base import EmbeddingResult, ProviderUsage
from app.providers.candidate import ProviderCandidate
from app.providers.circuit_breaker import ProviderCircuitBreaker
from app.rag.embeddings import EmbeddingService
from app.services.provider_budget import BudgetReservation


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(
        self, key: str, value: object, *, ex: int | None = None, nx: bool = False
    ) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = str(value)
        return True

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.store.pop(key, None)

    async def incr(self, key: str) -> int:
        current = int(self.store.get(key, "0")) + 1
        self.store[key] = str(current)
        return current

    async def expire(self, key: str, seconds: int) -> None:
        return None


ACCOUNT = ProviderAccount.PRIMARY


def _breaker() -> tuple[ProviderCircuitBreaker, FakeRedis]:
    redis = FakeRedis()
    return ProviderCircuitBreaker(cast(Redis, redis)), redis


async def _open(breaker: ProviderCircuitBreaker) -> None:
    for _ in range(get_settings().provider_circuit_failure_threshold):
        await breaker.record_failure(ACCOUNT)


async def test_the_circuit_opens_after_the_threshold_and_blocks_callers() -> None:
    breaker, _ = _breaker()
    assert not await breaker.is_open(ACCOUNT)
    await _open(breaker)
    assert await breaker.is_open(ACCOUNT)


async def test_after_the_cooldown_exactly_one_probe_is_let_through() -> None:
    breaker, redis = _breaker()
    await _open(breaker)
    redis.store[breaker._open_key(ACCOUNT)] = str(time.time() - 1)  # cooldown elapsed

    first = await breaker.is_open(ACCOUNT)
    second = await breaker.is_open(ACCOUNT)

    assert first is False, "the first caller is the half-open probe"
    assert second is True, "everyone else waits while the probe is in flight"


async def test_a_successful_probe_closes_the_circuit() -> None:
    breaker, redis = _breaker()
    await _open(breaker)
    redis.store[breaker._open_key(ACCOUNT)] = str(time.time() - 1)
    assert await breaker.is_open(ACCOUNT) is False  # the probe

    await breaker.record_success(ACCOUNT)

    assert await breaker.is_open(ACCOUNT) is False
    assert await breaker.is_open(ACCOUNT) is False, "closed for all callers, not just one"


async def test_a_failed_probe_reopens_for_a_full_cooldown_even_with_a_fresh_counter() -> None:
    breaker, redis = _breaker()
    await _open(breaker)
    redis.store[breaker._open_key(ACCOUNT)] = str(time.time() - 1)
    redis.store.pop(breaker._failure_key(ACCOUNT))  # counter long expired
    assert await breaker.is_open(ACCOUNT) is False  # the probe

    await breaker.record_failure(ACCOUNT)

    assert await breaker.is_open(ACCOUNT) is True
    assert float(redis.store[breaker._open_key(ACCOUNT)]) > time.time()


# --- embeddings -------------------------------------------------------------


class _Instance:
    def __init__(self, outcomes: list[Exception | None]) -> None:
        self.outcomes = outcomes
        self.calls = 0

    async def embed(self, *, model: str, texts: list[str]) -> EmbeddingResult:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if outcome is not None:
            raise outcome
        return EmbeddingResult(
            vectors=[[0.1] for _ in texts],
            account=ACCOUNT,
            model=model,
            usage=ProviderUsage(input_tokens=1, total_tokens=1),
        )


class _Circuit:
    def __init__(self) -> None:
        self.failures: list[ProviderAccount] = []
        self.successes: list[ProviderAccount] = []

    async def record_failure(self, account: ProviderAccount) -> None:
        self.failures.append(account)

    async def record_success(self, account: ProviderAccount) -> None:
        self.successes.append(account)


class _Router:
    def __init__(self, instance: Any) -> None:
        self.circuit = _Circuit()
        self.instance = instance

    async def candidates_for_capability(self, *_: Any, **__: Any) -> list[ProviderCandidate]:
        return [
            ProviderCandidate(
                provider=Provider.OPENAI,
                account_id=ACCOUNT,
                model="",
                task_type="embeddings",
                quality_tier=QualityTier.BALANCED,
                timeout_seconds=5,
                max_output_tokens=0,
                budget_policy="monthly:primary",
                pricing_version="t",
                priority=0,
                instance=self.instance,
            )
        ]


class _Budget:
    def __init__(self, grant: bool) -> None:
        self.grant = grant

    async def reserve(
        self, account: ProviderAccount, amount: float, job_id: uuid.UUID
    ) -> BudgetReservation:
        return BudgetReservation(account=account, reserved_usd=amount, granted=self.grant)

    async def release(self, reservation: BudgetReservation) -> None:
        return None

    async def commit_actual(self, reservation: BudgetReservation, result: Any) -> None:
        return None


def _service(
    instance: Any, *, grant: bool = True
) -> tuple[EmbeddingService, _Router]:
    router = _Router(instance)
    service = EmbeddingService(
        cast(Any, router), session=cast(Any, None), job_id=uuid.uuid4()
    )
    service.budget = cast(Any, _Budget(grant))
    return service, router


async def test_a_400_from_poisoned_input_does_not_open_the_shared_circuit() -> None:
    bad_input = ProviderError("invalid input", code="invalid_request", retryable=False)
    service, router = _service(_Instance([bad_input]))

    with pytest.raises(ProviderError) as caught:
        await service.embed_documents(["poison"], "key")

    assert caught.value is bad_input
    assert router.circuit.failures == []


async def test_a_programming_error_does_not_open_the_circuit() -> None:
    service, router = _service(_Instance([KeyError("x")]))

    with pytest.raises(KeyError):
        await service.embed_documents(["text"], "key")

    assert router.circuit.failures == []


@pytest.mark.parametrize(
    "error",
    [
        ProviderError("503", code="provider_unavailable", retryable=True),
        ProviderError("rate limited", code="rate_limit", retryable=True),
        TimeoutError(),
        ConnectionError("reset"),
    ],
)
async def test_availability_failures_do_open_the_circuit(error: Exception) -> None:
    service, router = _service(_Instance([error]))

    with pytest.raises(type(error)):
        await service.embed_documents(["text"], "key")

    assert router.circuit.failures == [ACCOUNT]


async def test_a_success_closes_the_circuit() -> None:
    service, router = _service(_Instance([None]))

    assert await service.embed_documents(["text"], "key") == [[0.1]]

    assert router.circuit.successes == [ACCOUNT]


async def test_a_budget_refusal_surfaces_as_its_own_error_code() -> None:
    instance = _Instance([])
    service, router = _service(instance, grant=False)

    with pytest.raises(ProviderError) as caught:
        await service.embed_documents(["text"], "key")

    assert caught.value.code == "provider_budget_exhausted"
    assert caught.value.retryable is False
    assert instance.calls == 0
    assert router.circuit.failures == []


async def test_validation_failure_type_is_unchanged_for_other_non_retryable_errors() -> None:
    service, _ = _service(_Instance([ValidationFailure("nope")]))
    with pytest.raises(ValidationFailure):
        await service.embed_documents(["text"], "key")


# --- readiness --------------------------------------------------------------


class _Session:
    def __init__(self, revision: str | None) -> None:
        self.revision = revision
        self.queries = 0

    async def scalar(self, _: Any) -> str | None:
        self.queries += 1
        return self.revision


@pytest.fixture(autouse=True)
def _reset_health_cache() -> None:
    health._expected_head = None
    health._migration_check = None


async def test_the_migration_check_is_cached_for_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scans: list[int] = []

    def scan() -> str:
        scans.append(1)
        return "0013"

    monkeypatch.setattr(health, "_read_script_head", scan)
    session = _Session("0013")

    assert await health._migrations_match_head(cast(Any, session)) is True
    assert await health._migrations_match_head(cast(Any, session)) is True

    assert len(scans) == 1, "alembic.ini / the script directory are read once"
    assert session.queries == 1, "the comparison is reused inside the TTL"


async def test_the_migration_check_is_redone_after_the_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(health, "_read_script_head", lambda: "0013")
    session = _Session("0012")

    assert await health._migrations_match_head(cast(Any, session)) is False
    assert health._migration_check is not None
    health._migration_check = (
        health._migration_check[0] - health._MIGRATION_CHECK_TTL_SECONDS - 1,
        False,
    )
    session.revision = "0013"

    assert await health._migrations_match_head(cast(Any, session)) is True
    assert session.queries == 2


async def test_an_unreachable_broker_is_reported_quickly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "celery_broker_url", "redis://127.0.0.1:1/0")
    monkeypatch.setattr(health, "_BROKER_PING_TIMEOUT_SECONDS", 0.5)

    started = time.monotonic()
    assert await health._broker_reachable() is False

    assert time.monotonic() - started < 3


async def test_a_non_redis_broker_is_not_probed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "celery_broker_url", "amqp://guest@localhost//")
    assert await health._broker_reachable() is True
