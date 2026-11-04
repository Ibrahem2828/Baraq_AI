"""Provider retries back off exponentially (with jitter) and are no longer
skipped when fallback is disabled. The sleep and the jitter source are
injected, so nothing here actually waits."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.core.errors import ProviderError
from app.core.retry import backoff_delay
from app.models.ai_job import AIJob
from app.models.enums import Provider, ProviderAccount, QualityTier, TaskType
from app.prompts.registry import PromptSpec
from app.providers.candidate import ProviderCandidate
from app.providers.mock_provider import MockProvider
from app.schemas.fahes import FahesResult
from app.services.generation import StructuredGenerationService
from app.services.provider_budget import BudgetReservation


class _Session:
    def add(self, _obj: object) -> None:
        pass

    async def flush(self) -> None:
        pass

    async def commit(self) -> None:
        pass


class _Circuit:
    async def record_success(self, _account: object) -> None:
        pass

    async def record_failure(self, _account: object) -> None:
        pass


class _Budget:
    def __init__(self) -> None:
        self.reserved = 0
        self.released = 0

    async def reserve(self, *_: object) -> BudgetReservation:
        self.reserved += 1
        return BudgetReservation(account=ProviderAccount.PRIMARY, reserved_usd=0.01, granted=True)

    async def commit_actual(self, *_: object) -> None:
        pass

    async def release(self, *_: object, **__: object) -> None:
        self.released += 1


class _Settings:
    provider_max_retries = 3
    provider_retry_backoff_base_seconds = 1.0
    provider_retry_backoff_max_seconds = 3.0


class _Flaky:
    """Fails `failures` times with `error`, then returns a valid result."""

    def __init__(self, failures: int, error: Exception) -> None:
        self.failures = failures
        self.error = error
        self.calls = 0

    async def generate_structured(self, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return await MockProvider().generate_structured(**kwargs)


class _Router:
    def __init__(self, instance: object) -> None:
        self.settings = _Settings()
        self.circuit = _Circuit()
        self._instance = instance

    async def ordered_candidates(self, *_: object, **__: object) -> list[ProviderCandidate]:
        return [
            ProviderCandidate(
                provider=Provider.OPENAI,
                account_id=ProviderAccount.PRIMARY,
                model="mock-balanced",
                task_type="fahes_generate_quiz",
                quality_tier=QualityTier.BALANCED,
                timeout_seconds=30,
                max_output_tokens=800,
                budget_policy="standard",
                pricing_version="v1",
                priority=1,
                instance=self._instance,  # type: ignore[arg-type]
            )
        ]


class _Sleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def _job(*, allow_fallback: bool) -> AIJob:
    job = AIJob(
        id=uuid.uuid4(),
        user_id="user-1",
        request_id=str(uuid.uuid4()),
        task_type=TaskType.FAHES_GENERATE_QUIZ,
        idempotency_hash="hash",
        model_tier="balanced",
    )
    job.attempts = []
    job.allow_fallback = allow_fallback
    return job


def _prompt() -> PromptSpec:
    return PromptSpec(
        name="fahes_generate_quiz",
        version="1",
        task_type="fahes_generate_quiz",
        system_prompt="system",
        user_template="{input}",
        metadata={},
        checksum="checksum",
    )


async def _generate(
    provider: _Flaky, *, allow_fallback: bool, jitter: float = 1.0
) -> tuple[_Sleeps, _Budget, Any]:
    sleeps = _Sleeps()
    service = StructuredGenerationService(
        session=_Session(),  # type: ignore[arg-type]
        router=_Router(provider),  # type: ignore[arg-type]
        sleep=sleeps,
        rng=lambda: jitter,
    )
    budget = _Budget()
    service.budget = budget  # type: ignore[assignment]
    result = await service.generate(
        job=_job(allow_fallback=allow_fallback),
        routing=None,  # type: ignore[arg-type]
        prompt=_prompt(),
        user_input="question",
        output_model=FahesResult,
    )
    return sleeps, budget, result


def _retryable() -> ProviderError:
    return ProviderError("busy", code="provider_unavailable", retryable=True)


def test_backoff_delay_doubles_caps_and_jitters() -> None:
    # Jitter at its upper end: the plain exponential schedule, capped.
    upper = [backoff_delay(i, base_seconds=1.0, max_seconds=5.0, rng=lambda: 1.0) for i in range(5)]
    assert upper == [1, 2, 4, 5, 5]
    # Jitter at its lower end: half of each step, never zero.
    lower = [backoff_delay(i, base_seconds=1.0, max_seconds=5.0, rng=lambda: 0.0) for i in range(3)]
    assert lower == [0.5, 1, 2]
    # Disabled when the base is zero.
    assert backoff_delay(3, base_seconds=0.0, max_seconds=5.0) == 0.0


async def test_retryable_error_is_retried_with_exponential_backoff() -> None:
    provider = _Flaky(failures=2, error=_retryable())

    sleeps, budget, result = await _generate(provider, allow_fallback=True)

    assert result is not None
    assert provider.calls == 3
    assert sleeps.delays == [1.0, 2.0]  # no sleep before the first call
    assert budget.reserved == 3
    assert budget.released == 2


async def test_backoff_is_capped_by_the_configured_maximum() -> None:
    provider = _Flaky(failures=3, error=_retryable())

    sleeps, _, _ = await _generate(provider, allow_fallback=True)

    assert sleeps.delays == [1.0, 2.0, 3.0]  # 4.0 capped to provider_retry_backoff_max_seconds


async def test_jitter_scales_the_delay() -> None:
    provider = _Flaky(failures=1, error=_retryable())

    sleeps, _, _ = await _generate(provider, allow_fallback=True, jitter=0.0)

    assert sleeps.delays == [0.5]


async def test_retryable_errors_are_retried_even_when_fallback_is_disabled() -> None:
    provider = _Flaky(failures=2, error=_retryable())

    sleeps, _, result = await _generate(provider, allow_fallback=False)

    assert result is not None
    assert provider.calls == 3
    assert len(sleeps.delays) == 2


async def test_retries_without_fallback_are_bounded_and_surface_the_error() -> None:
    provider = _Flaky(failures=99, error=_retryable())

    with pytest.raises(ProviderError) as raised:
        await _generate(provider, allow_fallback=False)

    assert raised.value.code == "provider_unavailable"
    assert provider.calls == _Settings.provider_max_retries + 1


async def test_non_retryable_errors_are_not_retried() -> None:
    error = ProviderError("bad request", code="invalid_contract", retryable=False)
    provider = _Flaky(failures=99, error=error)

    with pytest.raises(ProviderError):
        await _generate(provider, allow_fallback=False)

    assert provider.calls == 1
