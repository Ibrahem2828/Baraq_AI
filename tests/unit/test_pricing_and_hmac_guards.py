"""Fail-closed config guards: unpriced models and the default HMAC key."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
import re
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.services import cost as cost_module
from app.services.cost import CostCalculator, UnpricedModelError
from app.services.pricing_guard import required_priced_models, validate_pricing_coverage

DEFAULT_KEYS = '{"django-dev-1":"local-development-key-not-for-production"}'
STRONG_KEYS = '{"staging-1":"a-realistic-staging-secret-0123456789ab"}'

PRICING = Path(__file__).resolve().parents[2] / "config" / "pricing.yaml"


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": "development",
        "provider_mode": "mock",
        "baraq_hmac_current_key_id": "django-dev-1",
        "baraq_hmac_keys_json": DEFAULT_KEYS,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


# ------------------------------------------------------------------ D: cost --


def _every_pricing_call(calculator: CostCalculator) -> list[Callable[[], object]]:
    return [
        partial(calculator.token_cost, "nope", input_tokens=10, output_tokens=10),
        partial(calculator.audio_cost, "nope", 60),
        partial(calculator.embedding_cost, "nope", 10),
        partial(
            calculator.transcription_cost, "nope", seconds=1, input_tokens=0, output_tokens=0
        ),
        partial(
            calculator.max_generation_cost, "nope", estimated_input_tokens=1, max_output_tokens=1
        ),
        partial(calculator.max_transcription_cost, "nope", max_seconds=60),
    ]


def test_unknown_model_raises_in_strict_mode_for_every_pricing_path() -> None:
    for call in _every_pricing_call(CostCalculator(PRICING, strict=True)):
        with pytest.raises(UnpricedModelError) as raised:
            call()
        assert isinstance(raised.value, AppError)
        assert raised.value.code == "model_unpriced"
        assert raised.value.retryable is False


def test_known_models_still_price_normally_in_strict_mode() -> None:
    calculator = CostCalculator(PRICING, strict=True)

    assert calculator.token_cost("gpt-5-mini", input_tokens=1_000_000, output_tokens=0) == 0.25
    assert calculator.audio_cost("gpt-4o-mini-transcribe", 60) == 0.003


def test_unknown_model_is_free_only_when_explicitly_lenient() -> None:
    lenient = CostCalculator(PRICING, strict=False)
    assert lenient.token_cost("nope", input_tokens=5, output_tokens=5) == 0.0


@pytest.mark.parametrize(
    ("provider_mode", "app_env", "strict"),
    [
        ("live", "production", True),
        ("live", "staging", True),
        ("live", "development", True),
        ("mock", "development", False),
        ("replay", "staging", False),
        ("live", "test", False),
    ],
)
def test_strictness_follows_provider_mode_and_environment(
    monkeypatch: pytest.MonkeyPatch, provider_mode: str, app_env: str, strict: bool
) -> None:
    monkeypatch.setattr(
        cost_module,
        "get_settings",
        lambda: _settings(provider_mode=provider_mode, app_env=app_env),
    )
    calculator = CostCalculator(PRICING)

    assert calculator.is_strict() is strict
    if strict:
        with pytest.raises(UnpricedModelError):
            calculator.token_cost("mock-balanced", input_tokens=1, output_tokens=1)
    else:
        assert calculator.token_cost("mock-balanced", input_tokens=1, output_tokens=1) == 0.0


# ------------------------------------------------- D: startup pricing guard --


def test_shipped_defaults_are_fully_priced_for_live_staging_and_production() -> None:
    for app_env in ("staging", "production"):
        validate_pricing_coverage(_settings(app_env=app_env, provider_mode="live"))


def test_required_models_cover_every_routed_tier_and_the_capability_models() -> None:
    required = required_priced_models(_settings(provider_mode="live"))

    assert {"gpt-5.1", "gpt-5.4-mini", "gpt-5.4-nano"} <= set(required)
    assert "gpt-4o-mini-transcribe" in required
    assert "omni-moderation-latest" in required
    assert "text-embedding-3-small" in required
    # Gemini is routed but disabled by default: its models are not required.
    assert "gemini-2.5-pro" not in required


def test_gemini_models_become_required_once_gemini_is_enabled() -> None:
    required = required_priced_models(
        _settings(provider_mode="live", gemini_primary_enabled=True)
    )

    assert {"gemini-2.5-pro", "gemini-2.5-flash", "gemini-embedding-001"} <= set(required)


def test_startup_fails_when_a_routed_model_has_no_price() -> None:
    settings = _settings(
        app_env="staging", provider_mode="live", openai_model_balanced="gpt-9-unpriced"
    )

    with pytest.raises(ValueError, match="gpt-9-unpriced"):
        validate_pricing_coverage(settings)


def test_startup_fails_when_the_transcription_model_has_no_price() -> None:
    settings = _settings(
        app_env="production", provider_mode="live", openai_transcription_model="stt-unpriced"
    )

    with pytest.raises(ValueError, match="stt-unpriced"):
        validate_pricing_coverage(settings)


def test_startup_fails_for_a_price_still_pending_verification(tmp_path: Path) -> None:
    pricing = tmp_path / "pricing.yaml"
    text = PRICING.read_text(encoding="utf-8")
    pricing.write_text(
        text.replace(
            "  gpt-5.4-nano:\n    status: verified_live",
            "  gpt-5.4-nano:\n    status: pending_verification",
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=re.escape("gpt-5.4-nano")):
        validate_pricing_coverage(
            _settings(app_env="staging", provider_mode="live", pricing_config_path=pricing)
        )


def test_pricing_guard_is_skipped_for_tests_and_for_mock_replay_providers() -> None:
    unpriced: dict[str, Any] = {"openai_model_balanced": "gpt-9-unpriced"}

    validate_pricing_coverage(_settings(app_env="test", provider_mode="live", **unpriced))
    validate_pricing_coverage(_settings(app_env="staging", provider_mode="mock", **unpriced))
    validate_pricing_coverage(_settings(app_env="staging", provider_mode="replay", **unpriced))


# ----------------------------------------------------------- E: HMAC default --


@pytest.mark.parametrize(
    "overrides",
    [
        {"app_env": "staging", "provider_mode": "mock"},
        {"app_env": "staging", "provider_mode": "live"},
        {"app_env": "development", "provider_mode": "live"},
        {"app_env": "development", "provider_mode": "replay"},
        {"app_env": "test", "provider_mode": "live"},
        {"app_env": "production", "provider_mode": "live"},
    ],
)
def test_default_hmac_key_is_rejected_outside_local_mock_operation(
    overrides: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="placeholder"):
        _settings(**overrides).validate_production()


@pytest.mark.parametrize("secret", ["", "change-me"])
def test_other_placeholder_hmac_secrets_are_rejected_in_staging(secret: str) -> None:
    keys = f'{{"django-dev-1":"{secret}"}}'
    with pytest.raises(ValueError):
        _settings(app_env="staging", baraq_hmac_keys_json=keys).validate_production()


def test_staging_requires_the_current_key_id_to_exist() -> None:
    with pytest.raises(ValueError, match="BARAQ_HMAC_CURRENT_KEY_ID"):
        _settings(
            app_env="staging",
            baraq_hmac_current_key_id="missing",
            baraq_hmac_keys_json=STRONG_KEYS,
        ).validate_production()


def test_staging_with_an_explicit_key_is_accepted() -> None:
    _settings(
        app_env="staging",
        provider_mode="live",
        baraq_hmac_current_key_id="staging-1",
        baraq_hmac_keys_json=STRONG_KEYS,
    ).validate_production()


@pytest.mark.parametrize("app_env", ["development", "test"])
def test_local_mock_operation_keeps_the_default_key(app_env: str) -> None:
    _settings(app_env=app_env, provider_mode="mock").validate_production()


def test_local_lab_runtime_keeps_working_with_live_providers_and_the_default_key() -> None:
    _settings(
        app_env="development", provider_mode="live", baraq_runtime_mode="lab"
    ).validate_production()


def test_get_settings_refuses_to_boot_staging_with_the_default_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("PROVIDER_MODE", "mock")
    monkeypatch.setenv("BARAQ_HMAC_CURRENT_KEY_ID", "django-dev-1")
    monkeypatch.setenv("BARAQ_HMAC_KEYS_JSON", DEFAULT_KEYS)
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match="placeholder"):
            get_settings()
    finally:
        get_settings.cache_clear()
