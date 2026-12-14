"""The Gemini request must survive the SDK's own request building.

Audit AI-1 (2026-12-14): the adapter passed ``labels`` in
``GenerateContentConfig``; google-genai rejects that for the Gemini Developer
API (API-key client) with a ValueError before any network I/O, so every
Gemini call failed and fell back. These tests drive the real SDK up to its
transport layer, which is replaced by a sentinel, so no request leaves the
process.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.core.errors import AppError
from app.providers.gemini_provider import GeminiProvider, thinking_budget
from app.schemas.rasheed import RasheedResult


class _ReachedTransport(Exception):
    """Raised by the fake transport: the SDK built and sent the request."""


async def _call(model: str, effort: str | None) -> tuple[AppError, AsyncMock]:
    provider = GeminiProvider(api_key="test-key", base_url="http://127.0.0.1:9", timeout_seconds=3)
    transport = AsyncMock(side_effect=_ReachedTransport())
    provider._client._api_client.async_request = transport  # type: ignore[method-assign]
    with pytest.raises(AppError) as caught:
        await provider.generate_structured(
            model=model,
            instructions="system",
            user_input="user",
            output_model=RasheedResult,
            schema_name="rasheed_recommend",
            max_output_tokens=100,
            reasoning_effort=effort,
            metadata={"baraq_job_id": "1", "task_type": "rasheed_recommendations"},
        )
    assert transport.await_count == 1, "the SDK rejected the request before sending it"
    return caught.value, transport


@pytest.mark.parametrize("effort", [None, "low", "medium", "high"])
async def test_request_reaches_transport_for_every_effort(effort: str | None) -> None:
    error, _ = await _call("gemini-2.5-flash", effort)
    assert isinstance(error.__cause__, _ReachedTransport)


async def test_pro_request_with_low_effort_reaches_transport() -> None:
    error, transport = await _call("gemini-2.5-pro", "low")
    assert isinstance(error.__cause__, _ReachedTransport)
    sent = repr(transport.await_args)
    assert "labels" not in sent
    assert "'thinking_budget': 128" in sent or "'thinkingBudget': 128" in sent


def test_thinking_budget_mapping() -> None:
    assert thinking_budget("gemini-2.5-flash", None) is None
    assert thinking_budget("gemini-2.5-flash", "low") == 0
    assert thinking_budget("gemini-2.5-flash", "medium") == 4096
    assert thinking_budget("gemini-2.5-flash", "high") == 16384
    assert thinking_budget("gemini-2.5-flash", "unknown") is None
    # Pro cannot disable thinking; the API minimum is 128.
    assert thinking_budget("gemini-2.5-pro", "low") == 128
    assert thinking_budget("gemini-2.5-pro", "medium") == 4096
