from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.core.config import get_settings
from app.core.errors import AppError

# Characters per token, used only where a provider genuinely never reports
# exact usage (Gemini's embedContent response, see gemini_provider.embed) or
# ahead of a call, for a pre-flight budget reservation estimate -- never as a
# substitute for real usage when the provider does report it.
#
# The single value of 4 was an English heuristic applied to an Arabic-first
# platform. Measured on 2026-12-21 against the o200k_base encoder (the gpt-5
# family this service routes to), on 14,207 characters of real retrieved
# Arabic source text: 2.92 characters per token, so chars // 4 reserved
# 26.9% LESS than the call actually consumed. A budget hold that is too
# small is a safety hole, not a saving: it lets spend past the ceiling the
# hold exists to enforce.
#
# Reproduce with scripts/measure_prompt_tokens.py.
CHARS_PER_TOKEN_ESTIMATE = 4
#: Measured 2.92; rounded down to reserve a little more rather than less.
ARABIC_CHARS_PER_TOKEN_ESTIMATE = 2.9
#: Above this share of Arabic letters, a text is priced as Arabic. Mixed
#: technical Arabic (terms and numbers in Latin script) sits well above it.
ARABIC_SHARE_THRESHOLD = 0.3

_ARABIC_LETTERS = re.compile(r"[\u0621-\u064a]")
_NON_SPACE = re.compile(r"\S")


def arabic_share(text: str) -> float:
    """Share of a text's non-space characters that are Arabic letters."""
    total = len(_NON_SPACE.findall(text))
    if not total:
        return 0.0
    return len(_ARABIC_LETTERS.findall(text)) / total


def estimate_tokens(text: str) -> int:
    """A pre-flight token estimate that does not under-reserve on Arabic."""
    if not text:
        return 0
    per_token = (
        ARABIC_CHARS_PER_TOKEN_ESTIMATE
        if arabic_share(text) >= ARABIC_SHARE_THRESHOLD
        else CHARS_PER_TOKEN_ESTIMATE
    )
    return max(1, int(len(text) / per_token))


class UnpricedModelError(AppError):
    """A paid call was priced for a model that has no entry in pricing.yaml.

    Pricing it as $0 would silently disable budget gating for that model, so
    outside mock/test operation it is a hard, non-retryable failure."""

    def __init__(self, model: str) -> None:
        super().__init__(
            f"Model '{model}' has no entry in the pricing configuration",
            "model_unpriced",
            500,
            {"model": model},
            False,
        )


class CostCalculator:
    def __init__(self, path: Path, *, strict: bool | None = None) -> None:
        self.path = path
        # None: decided per call from the live settings -- unknown models are
        # an error only when real providers are in use (see `is_strict`).
        self._strict = strict
        self.data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    def is_strict(self) -> bool:
        if self._strict is not None:
            return self._strict
        settings = get_settings()
        return settings.provider_mode == "live" and settings.app_env != "test"

    def _prices(self, model: str) -> dict[str, Any]:
        models: dict[str, Any] = self.data.get("models", {}) or {}
        prices = models.get(model)
        if prices is None:
            if self.is_strict():
                raise UnpricedModelError(model)
            return {}
        return dict(prices)

    @property
    def version(self) -> str:
        return str(self.data.get("pricing_version", "unknown"))

    def token_cost(
        self, model: str, *, input_tokens: int, output_tokens: int, cached_input_tokens: int = 0
    ) -> float:
        prices = self._prices(model)
        uncached = max(0, input_tokens - cached_input_tokens)
        input_cost = uncached * float(prices.get("input_per_million", 0)) / 1_000_000
        cached_cost = (
            cached_input_tokens
            * float(prices.get("cached_input_per_million", prices.get("input_per_million", 0)))
            / 1_000_000
        )
        output_cost = output_tokens * float(prices.get("output_per_million", 0)) / 1_000_000
        return round(input_cost + cached_cost + output_cost, 8)

    def audio_cost(self, model: str, seconds: float) -> float:
        prices = self._prices(model)
        return round((seconds / 60.0) * float(prices.get("audio_per_minute", 0)), 8)

    def transcription_cost(
        self, model: str, *, seconds: float, input_tokens: int, output_tokens: int
    ) -> float:
        """Model-aware transcription billing.

        Not every OpenAI transcription model bills the same way: whisper-1 is
        genuinely duration-priced, but the gpt-4o-transcribe family is billed
        per audio/text token and merely has an OpenAI-published "estimated
        cost per minute" figure for convenience -- treating that estimate as
        the real price would silently over/under-bill relative to what OpenAI
        actually charges. `pricing_strategy` in pricing.yaml says which this
        model is; exact provider-reported usage is always preferred when the
        model is token-priced, falling back to the duration estimate only if
        the provider ever omits usage for such a model.
        """
        prices = self._prices(model)
        strategy = prices.get("pricing_strategy", "duration_minutes")
        if strategy == "tokens" and (input_tokens or output_tokens):
            return self.token_cost(model, input_tokens=input_tokens, output_tokens=output_tokens)
        return self.audio_cost(model, seconds)

    def embedding_cost(self, model: str, input_tokens: int) -> float:
        prices = self._prices(model)
        return round(input_tokens * float(prices.get("input_per_million", 0)) / 1_000_000, 8)

    def max_generation_cost(
        self, model: str, *, estimated_input_tokens: int, max_output_tokens: int
    ) -> float:
        """Upper-bound cost for a not-yet-made generation call, for budget
        reservation. `max_output_tokens` is a real, provider-enforced ceiling
        (the call cannot emit more), so this is a true worst case for output;
        input is a char/4 estimate since exact input tokens aren't known
        before the call. Ignores any cache discount, which can only lower
        the eventual real cost, never raise it above this reservation."""
        return self.token_cost(
            model, input_tokens=estimated_input_tokens, output_tokens=max_output_tokens
        )

    def max_transcription_cost(self, model: str, *, max_seconds: float) -> float:
        """Upper-bound cost for a not-yet-made transcription call. Even for
        the token-priced gpt-4o-transcribe family, OpenAI's own published
        per-minute estimate (see pricing.yaml) is the only pre-call ceiling
        available -- exact token count depends on audio content the provider
        hasn't processed yet -- so it is used here as a reservation bound
        regardless of pricing_strategy, never as the committed price."""
        return self.audio_cost(model, max_seconds)


@lru_cache(maxsize=1)
def get_cost_calculator() -> CostCalculator:
    return CostCalculator(get_settings().pricing_config_path)
