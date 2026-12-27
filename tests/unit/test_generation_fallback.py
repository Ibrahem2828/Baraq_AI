"""A provider's malformed output hands the job to the next candidate."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.core.errors import ValidationFailure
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
    async def reserve(
        self, _account: object, _max_cost: float, _job_id: object
    ) -> BudgetReservation:
        return BudgetReservation(account=ProviderAccount.PRIMARY, reserved_usd=0.01, granted=True)

    async def commit_actual(self, *_: object) -> None:
        pass

    async def release(self, *_: object, **__: object) -> None:
        pass


class _Settings:
    provider_max_retries = 0


def _job() -> AIJob:
    job = AIJob(
        id=uuid.uuid4(),
        user_id="user-1",
        request_id=str(uuid.uuid4()),
        task_type=TaskType.FAHES_GENERATE_QUIZ,
        idempotency_hash="hash",
        model_tier="balanced",
    )
    job.attempts = []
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


class _Broken:
    """Stops mid-JSON, as a model repeating itself until max_output_tokens does."""

    def __init__(self) -> None:
        self.calls = 0

    async def generate_structured(self, **_: Any) -> Any:
        self.calls += 1
        raise ValidationFailure("Provider output is not valid JSON")


class _Healthy:
    def __init__(self) -> None:
        self.calls = 0

    async def generate_structured(self, **kwargs: Any) -> Any:
        self.calls += 1
        return await MockProvider().generate_structured(**kwargs)


class _Router:
    def __init__(self, candidates: list[ProviderCandidate]) -> None:
        self._candidates = candidates
        self.settings = _Settings()
        self.circuit = _Circuit()

    async def ordered_candidates(self, *_: object, **__: object) -> list[ProviderCandidate]:
        return self._candidates


def _candidate(account: ProviderAccount, instance: object) -> ProviderCandidate:
    return ProviderCandidate(
        provider=Provider.OPENAI,
        account_id=account,
        model="mock-balanced",
        task_type="fahes_generate_quiz",
        quality_tier=QualityTier.BALANCED,
        timeout_seconds=30,
        max_output_tokens=800,
        budget_policy="standard",
        pricing_version="v1",
        priority=1,
        instance=instance,  # type: ignore[arg-type]
    )


async def _generate(*, allow_fallback: bool) -> tuple[_Broken, _Healthy, Any]:
    broken, healthy = _Broken(), _Healthy()
    router = _Router(
        [
            _candidate(ProviderAccount.PRIMARY, broken),
            _candidate(ProviderAccount.SECONDARY, healthy),
        ]
    )
    service = StructuredGenerationService(session=_Session(), router=router)  # type: ignore[arg-type]
    service.budget = _Budget()  # type: ignore[assignment]
    job = _job()
    job.allow_fallback = allow_fallback
    result = await service.generate(
        job=job,
        routing=None,  # type: ignore[arg-type]
        prompt=_prompt(),
        user_input="a student's question",
        output_model=FahesResult,
    )
    return broken, healthy, result


@pytest.mark.asyncio
async def test_malformed_output_falls_back_to_the_next_candidate() -> None:
    broken, healthy, result = await _generate(allow_fallback=True)

    assert (broken.calls, healthy.calls) == (1, 1)
    assert result.data


@pytest.mark.asyncio
async def test_without_fallback_the_validation_failure_is_reported() -> None:
    with pytest.raises(ValidationFailure):
        await _generate(allow_fallback=False)


@pytest.mark.asyncio
async def test_real_generation_service_accumulates_separate_prompt_stages() -> None:
    from app.providers.base import ProviderResult, ProviderUsage

    class Paid:
        async def generate_structured(self, **kwargs: Any) -> ProviderResult:
            return ProviderResult(
                data={},
                account=ProviderAccount.PRIMARY,
                model="gpt-5-mini",
                response_id="r",
                usage=ProviderUsage(
                    input_tokens=7, output_tokens=3, total_tokens=10, cached_input_tokens=2
                ),
                estimated_cost_usd=0.01,
            )

    service = StructuredGenerationService(
        session=_Session(), router=_Router([_candidate(ProviderAccount.PRIMARY, Paid())])
    )  # type: ignore[arg-type]
    service.budget = _Budget()  # type: ignore[assignment]
    for name in ("khota_extract_topics", "khota_generate_plan"):
        prompt = PromptSpec(
            name=name,
            version="1",
            task_type="khota_generate_plan",
            system_prompt="system",
            user_template="{input}",
            metadata={},
            checksum="c",
        )
        await service.generate(
            job=_job(),
            routing=None,
            prompt=prompt,  # type: ignore[arg-type]
            user_input="input",
            output_model=FahesResult,
        )
    usage = service.usage.snapshot()
    assert [stage["stage"] for stage in usage["stages"]] == [
        "khota_extract_topics",
        "khota_generate_plan",
    ]
    assert (
        usage["input_tokens"],
        usage["output_tokens"],
        usage["total_tokens"],
        usage["cached_tokens"],
    ) == (14, 6, 20, 4)
    assert usage["cost_usd"] == pytest.approx(0.02)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["openai", "gemini"])
async def test_invalid_provider_json_commits_actual_usage(provider_name: str) -> None:
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.providers.gemini_provider import GeminiProvider
    from app.providers.openai_provider import OpenAIProvider

    if provider_name == "openai":
        provider = OpenAIProvider(
            account=ProviderAccount.PRIMARY,
            api_key="test",
            project_id=None,
            organization_id=None,
            base_url="https://example.invalid",
            store_responses=False,
            timeout_seconds=30,
        )
        provider.client.responses.create = AsyncMock(
            return_value=SimpleNamespace(
                id="billed-response",
                output_text="{bad",
                usage=SimpleNamespace(
                    input_tokens=100,
                    output_tokens=20,
                    total_tokens=120,
                    input_tokens_details=SimpleNamespace(cached_tokens=0),
                ),
            )
        )
        model = "gpt-5-mini"
    else:
        provider = GeminiProvider(
            api_key="test", base_url="https://example.invalid", timeout_seconds=30
        )
        provider._client.aio.models.generate_content = AsyncMock(
            return_value=SimpleNamespace(
                response_id="billed-response",
                text="{bad",
                usage_metadata=SimpleNamespace(
                    prompt_token_count=100,
                    candidates_token_count=20,
                    total_token_count=120,
                    cached_content_token_count=0,
                ),
            )
        )
        model = "gemini-2.5-flash"

    class Budget(_Budget):
        def __init__(self) -> None:
            self.results: list[Any] = []
            self.releases = 0

        async def commit_actual(self, _reservation: object, result: Any) -> None:
            self.results.append(result)

        async def release(self, *_: object, **__: object) -> None:
            self.releases += 1

    class Session(_Session):
        def __init__(self) -> None:
            self.attempts: list[Any] = []

        def add(self, obj: object) -> None:
            self.attempts.append(obj)

    candidate = replace(_candidate(ProviderAccount.PRIMARY, provider), model=model)
    session = Session()
    service = StructuredGenerationService(session=session, router=_Router([candidate]))  # type: ignore[arg-type]
    budget = Budget()
    service.budget = budget  # type: ignore[assignment]
    job = _job()
    job.allow_fallback = False
    with pytest.raises(ValidationFailure):
        await service.generate(
            job=job,
            routing=None,
            prompt=_prompt(),  # type: ignore[arg-type]
            user_input="input",
            output_model=FahesResult,
        )
    assert budget.releases == 0
    assert len(budget.results) == 1
    assert budget.results[0].response_id == "billed-response"
    assert budget.results[0].usage.input_tokens == 100
    assert budget.results[0].estimated_cost_usd > 0
    assert session.attempts[0].provider_response_id == "billed-response"
    assert session.attempts[0].input_tokens == 100
    assert session.attempts[0].estimated_cost_usd == budget.results[0].estimated_cost_usd
    assert service.usage.snapshot()["stages"][0]["status"] == "invalid_output"


class _ExhaustedBudget(_Budget):
    async def reserve(
        self, _account: object, _max_cost: float, _job_id: object
    ) -> BudgetReservation:
        return BudgetReservation(account=ProviderAccount.PRIMARY, reserved_usd=0.0, granted=False)


@pytest.mark.asyncio
async def test_an_exhausted_budget_is_reported_as_such_and_calls_no_provider() -> None:
    from app.core.errors import ProviderError

    healthy = _Healthy()
    router = _Router([_candidate(ProviderAccount.PRIMARY, healthy)])
    service = StructuredGenerationService(session=_Session(), router=router)  # type: ignore[arg-type]
    service.budget = _ExhaustedBudget()  # type: ignore[assignment]

    with pytest.raises(ProviderError) as caught:
        await service.generate(
            job=_job(),
            routing=None,  # type: ignore[arg-type]
            prompt=_prompt(),
            user_input="a student's question",
            output_model=FahesResult,
        )

    assert caught.value.code == "provider_budget_exhausted"
    assert caught.value.retryable is False
    assert healthy.calls == 0
