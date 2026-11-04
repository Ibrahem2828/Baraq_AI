"""Startup guard: every paid model the service can route to must be priced.

`CostCalculator` prices an unknown model as $0 in mock/test operation, which
would silently bypass the provider budget gate if a model name in Settings
ever drifted away from pricing.yaml. In live operation this check fails the
process at startup instead of discovering the gap on the first paid call.
"""

from __future__ import annotations

from app.core.config import Settings
from app.models.enums import Provider, QualityTier
from app.providers.model_aliases import (
    embedding_model_for,
    model_for_tier,
    transcription_model_for,
)
from app.services.cost import CostCalculator
from app.services.routing_config import RoutingConfig


def _enabled_providers(settings: Settings) -> set[Provider]:
    enabled: set[Provider] = set()
    if settings.openai_primary_enabled or settings.openai_secondary_enabled:
        enabled.add(Provider.OPENAI)
    if settings.gemini_primary_enabled:
        enabled.add(Provider.GEMINI)
    return enabled


def required_priced_models(settings: Settings) -> dict[str, str]:
    """Model name -> where it is used, for every model a live deployment of
    this configuration can send a paid request to."""
    enabled = _enabled_providers(settings)
    routing = RoutingConfig(settings.model_routing_config_path)
    required: dict[str, str] = {}
    for task_type in routing.tasks:
        for candidate in routing.get(task_type).candidates:
            if candidate.provider not in enabled:
                continue
            # A job may override the routed tier (`job.model_tier`), so every
            # tier of a routed provider must be priced, not only the default.
            for tier in QualityTier:
                model = model_for_tier(settings, candidate.provider, tier.value)
                required.setdefault(model, f"{task_type}:{candidate.provider.value}:{tier.value}")
    if Provider.OPENAI in enabled:
        required.setdefault(transcription_model_for(settings, Provider.OPENAI), "transcription")
        required.setdefault(settings.openai_moderation_model, "moderation")
    for provider in enabled:
        required.setdefault(embedding_model_for(settings, provider), f"embeddings:{provider.value}")
    return required


def validate_pricing_coverage(settings: Settings) -> None:
    """Raise ValueError if a routed model has no (verified) price.

    Skipped for APP_ENV=test and for mock/replay provider modes, where no real
    money is spent and mock model labels intentionally have no price."""
    if settings.app_env == "test" or settings.provider_mode != "live":
        return
    calculator = CostCalculator(settings.pricing_config_path, strict=True)
    priced: dict[str, dict[str, object]] = calculator.data.get("models", {}) or {}
    problems: list[str] = []
    for model, usage in sorted(required_priced_models(settings).items()):
        entry = priced.get(model)
        if not entry:
            problems.append(f"{model} (used by {usage}): no entry in pricing.yaml")
        elif entry.get("status") == "pending_verification":
            problems.append(f"{model} (used by {usage}): price is pending_verification")
    if problems:
        raise ValueError(
            "Pricing configuration does not cover every routed model; refusing to start "
            "because unpriced calls would bypass budget gating: " + "; ".join(problems)
        )
