"""Per-job provider usage, kept separate from provider budget reservations."""

from __future__ import annotations

from typing import Any

from app.providers.base import EmbeddingResult, ProviderResult, TranscriptionResult


class JobUsage:
    def __init__(self) -> None:
        self.stages: list[dict[str, Any]] = []

    def record(
        self,
        stage: str,
        result: ProviderResult | EmbeddingResult | TranscriptionResult,
        *,
        status: str = "succeeded",
    ) -> None:
        usage = result.usage
        self.stages.append(
            {
                "stage": stage,
                "status": status,
                "account": result.account.value,
                "model": result.model,
                "response_id": getattr(result, "response_id", None),
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "total_tokens": usage.total_tokens,
                "cached_tokens": usage.cached_input_tokens,
                "audio_seconds": usage.audio_seconds,
                "cost_usd": result.estimated_cost_usd,
            }
        )

    def snapshot(self) -> dict[str, Any]:
        stages = list(self.stages)
        keys = (
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cached_tokens",
            "audio_seconds",
            "cost_usd",
        )
        return {**{key: sum(stage[key] for stage in stages) for key in keys}, "stages": stages}
