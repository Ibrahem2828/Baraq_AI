from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.errors import ProviderError
from app.models.enums import ProviderAccount
from app.pipelines.learner_request import task_parameters
from app.pipelines.prompt_payload import compact_json, compact_plan
from app.providers.openai_provider import OpenAIProvider
from app.schemas.fahes import FahesRequest
from app.schemas.khota import KhotaNarrative, KhotaRequest
from app.services.khota_scheduler import build_plan_days, validate_hard_constraints


@pytest.mark.parametrize("span", [1, 7, 30, 181])
@pytest.mark.parametrize("subjects", [1, 4])
def test_plan_compression_preserves_every_task_and_constraint(span: int, subjects: int) -> None:
    request = KhotaRequest(
        subject_ids=[str(i) for i in range(subjects)],
        start_date=date(2026, 12, 25),
        end_date=date(2026, 12, 25) + timedelta(days=span - 1),
        daily_available_minutes=120,
    )
    days = build_plan_days(request, topics=["التكاثر", "الجهاز العصبي"])
    validate_hard_constraints(request, days)
    encoded = json.loads(compact_plan(days))
    if isinstance(encoded, dict):
        decoded = [
            {
                "date": day["date"],
                "total_minutes": day["total_minutes"],
                "tasks": [encoded["task_catalog"][i] for i in day["task_ids"]],
            }
            for day in encoded["days"]
        ]
    else:
        decoded = encoded
    assert decoded == [day.model_dump(mode="json") for day in days]


def test_khota_prompt_forbids_internal_section_labels_in_student_copy() -> None:
    from app.prompts.registry import PromptRegistry

    prompt = PromptRegistry(
        Path(__file__).resolve().parents[2] / "app" / "prompts" / "templates"
    ).get("khota_generate_plan")
    assert "4.4 لا تكتب أسماء الأقسام الداخلية" in prompt.system_prompt
    assert "BACKEND_CONSTRAINTS" in prompt.system_prompt


def test_task_parameters_omit_learner_free_text_and_internal_ids() -> None:
    request = FahesRequest(
        source_ids=["internal-source-id"],
        topic="الخلية",
        language="ar",
        instructions="تعليمات الطالب السرية",
        question_count=3,
    )
    encoded = task_parameters(request)
    parsed = json.loads(encoded)
    assert "instructions" not in parsed
    assert "source_ids" not in parsed
    assert "subject_id" not in parsed
    assert parsed["language"] == "ar"
    assert parsed["question_count"] == 3
    assert parsed["topic"] == "الخلية"
    assert encoded == compact_json(parsed)
    assert '"question_count":3' in encoded


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "parts", "code", "retryable"),
    [
        ("incomplete", [], "provider_output_incomplete", False),
        ("completed", [SimpleNamespace(type="refusal")], "provider_refusal", False),
        ("completed", [], "empty_provider_output", True),
    ],
)
async def test_nontransient_output_does_not_trigger_paid_retries(
    status: str, parts: list[SimpleNamespace], code: str, retryable: bool
) -> None:
    provider = OpenAIProvider(
        account=ProviderAccount.PRIMARY,
        api_key="test-key",
        project_id=None,
        organization_id=None,
        base_url="https://api.openai.test/v1",
        store_responses=False,
        timeout_seconds=30,
    )
    create = AsyncMock(
        return_value=SimpleNamespace(
            status=status, output=[SimpleNamespace(content=parts)], output_text=""
        )
    )
    provider.client.responses.create = create  # type: ignore[method-assign]
    with pytest.raises(ProviderError) as caught:
        await provider.generate_structured(
            model="gpt-5.1",
            instructions="test",
            user_input="test",
            output_model=KhotaNarrative,
            schema_name="khota",
            max_output_tokens=4000,
            reasoning_effort="low",
            metadata={},
        )
    assert caught.value.code == code
    assert caught.value.retryable is retryable
    assert create.await_count == 1
    await provider.client.close()
