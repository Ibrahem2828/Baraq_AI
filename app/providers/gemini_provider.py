"""Google Gemini provider adapter.

Implements the same :class:`LLMProvider` interface as OpenAI so the router,
``StructuredGenerationService`` and every validator downstream are provider
agnostic. Capabilities this adapter does not implement (transcription,
moderation) are declared unsupported in ``app.providers.capabilities`` so the
router never routes a task here expecting them, and the methods below raise a
typed, honest error rather than silently degrading.
"""

from __future__ import annotations

import time
from typing import Any, cast

from google import genai
from google.genai import types as genai_types
from pydantic import BaseModel, ValidationError

from app.core.errors import ProviderError, ValidationFailure, classify_provider_status
from app.models.enums import Provider, ProviderAccount
from app.providers.base import (
    BilledOutputValidationFailure,
    EmbeddingResult,
    LLMProvider,
    ProviderResult,
    ProviderUsage,
    TranscriptionResult,
)
from app.services.cost import get_cost_calculator


class GeminiProvider(LLMProvider):
    account = ProviderAccount.GEMINI_PRIMARY
    provider_family = Provider.GEMINI

    def __init__(self, *, api_key: str, base_url: str, timeout_seconds: int) -> None:
        self._client = genai.Client(
            api_key=api_key,
            http_options=genai_types.HttpOptions(
                base_url=base_url,
                timeout=timeout_seconds * 1000,
            ),
        )

    @staticmethod
    def _status_from_exc(exc: Exception) -> int | None:
        status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        return int(status) if isinstance(status, (int, str)) and str(status).isdigit() else None

    async def generate_structured(
        self,
        *,
        model: str,
        instructions: str,
        user_input: str,
        output_model: type[BaseModel],
        schema_name: str,
        max_output_tokens: int,
        reasoning_effort: str | None,
        metadata: dict[str, str],
    ) -> ProviderResult:
        del schema_name
        started = time.perf_counter()
        config = genai_types.GenerateContentConfig(
            system_instruction=instructions,
            response_mime_type="application/json",
            response_schema=output_model,
            max_output_tokens=max_output_tokens,
            labels=metadata,
        )
        if reasoning_effort:
            # Gemini's thinking budget is a token count, not a named tier; a
            # coarse mapping keeps the router's tier vocabulary uniform.
            budget = {"low": 0, "medium": 4096, "high": 16384}.get(reasoning_effort)
            if budget is not None:
                config.thinking_config = genai_types.ThinkingConfig(thinking_budget=budget)
        try:
            response = await self._client.aio.models.generate_content(
                model=model, contents=user_input, config=config
            )
        except Exception as exc:
            status = self._status_from_exc(exc)
            _, retryable = classify_provider_status(status)
            raise ProviderError(
                "Gemini request failed",
                code=getattr(exc, "code", None) or exc.__class__.__name__,
                retryable=retryable,
                details={"http_status": status},
            ) from exc
        usage_meta = getattr(response, "usage_metadata", None)
        usage = ProviderUsage(
            input_tokens=int(getattr(usage_meta, "prompt_token_count", 0) or 0),
            output_tokens=int(getattr(usage_meta, "candidates_token_count", 0) or 0),
            total_tokens=int(getattr(usage_meta, "total_token_count", 0) or 0),
            cached_input_tokens=int(getattr(usage_meta, "cached_content_token_count", 0) or 0),
        )
        result = ProviderResult(
            data={},
            account=self.account,
            model=model,
            response_id=getattr(response, "response_id", None),
            usage=usage,
            latency_ms=int((time.perf_counter() - started) * 1000),
            estimated_cost_usd=get_cost_calculator().token_cost(
                model,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_input_tokens=usage.cached_input_tokens,
            ),
            metadata={"finish_reason": str(getattr(response, "finish_reason", None))},
        )
        try:
            raw_text = response.text
            if not raw_text:
                raise BilledOutputValidationFailure("Gemini returned no output text", result)
            validated = output_model.model_validate_json(raw_text)
        except ValidationError as exc:
            raise BilledOutputValidationFailure(
                "Structured output did not pass the domain schema",
                result,
                details={"errors": exc.errors(include_url=False)},
            ) from exc
        except ValidationFailure:
            raise
        except ProviderError:
            raise
        except Exception as exc:  # SDK exceptions are normalized here.
            status = self._status_from_exc(exc)
            _, retryable = classify_provider_status(status)
            raise ProviderError(
                "Gemini request failed",
                code=getattr(exc, "code", None) or exc.__class__.__name__,
                retryable=retryable,
                details={"http_status": status},
            ) from exc

        result.data = validated.model_dump(mode="json")
        return result

    async def embed(self, *, model: str, texts: list[str]) -> EmbeddingResult:
        if not texts:
            return EmbeddingResult(vectors=[], account=self.account, model=model)
        started = time.perf_counter()
        try:
            # list[str] is not a subtype of the SDK's list[str | Image | ...]
            # union under mypy's invariant list typing, even though every
            # element here really is a str -- cast is type-level only, the
            # runtime value is unchanged.
            contents = cast("list[str | Any]", texts)
            response = await self._client.aio.models.embed_content(model=model, contents=contents)
        except Exception as exc:
            status = self._status_from_exc(exc)
            _, retryable = classify_provider_status(status)
            raise ProviderError(
                "Gemini embeddings request failed",
                code=getattr(exc, "code", None) or exc.__class__.__name__,
                retryable=retryable,
                details={"http_status": status},
            ) from exc
        latency_ms = int((time.perf_counter() - started) * 1000)
        # The Gemini Developer API's raw HTTP response DOES include
        # usageMetadata.promptTokenCount for embedContent (ai.google.dev/api/
        # embeddings) -- but the installed google-genai SDK's mldev response
        # converter (_EmbedContentResponse_from_mldev in google/genai/
        # models.py) only copies `embeddings`/`metadata`/`sdk_http_response`
        # out of the raw JSON and never maps usageMetadata onto
        # EmbedContentResponse, whose declared fields don't include it either
        # -- so it never reaches Python here, and sdk_http_response.body (the
        # one place the raw JSON might have survived) is also left unset for
        # this endpoint. Verified against the installed google-genai==1.75.0
        # (the newest release this project's `google-genai>=1.2,<2.0` pin
        # allows; 2.x exists but is an unreviewed major-version jump).
        # `getattr` below costs nothing today and picks up exact usage for
        # free the moment a future SDK release exposes it, without this
        # provider having to change.
        usage_meta = getattr(response, "usage_metadata", None)
        exact_tokens = getattr(usage_meta, "prompt_token_count", None) if usage_meta else None
        if exact_tokens is not None:
            token_count = int(exact_tokens)
        else:
            token_count = sum(max(1, len(text) // 4) for text in texts)
        usage = ProviderUsage(input_tokens=token_count, total_tokens=token_count)
        cost = get_cost_calculator().embedding_cost(model, token_count)
        return EmbeddingResult(
            vectors=[list(item.values or []) for item in response.embeddings or []],
            account=self.account,
            model=model,
            usage=usage,
            latency_ms=latency_ms,
            estimated_cost_usd=cost,
        )

    async def transcribe(
        self,
        *,
        model: str,
        filename: str,
        content: bytes,
        language: str | None,
        prompt: str | None,
        diarize: bool,
    ) -> TranscriptionResult:
        del model, filename, content, language, prompt, diarize
        raise ProviderError(
            "Gemini transcription is not an approved capability for this provider yet",
            code="gemini_transcription_unsupported",
            retryable=False,
        )

    async def moderate(self, *, model: str, inputs: list[str]) -> list[dict[str, Any]]:
        del model, inputs
        raise ProviderError(
            "Gemini moderation is not an approved capability for this provider yet",
            code="gemini_moderation_unsupported",
            retryable=False,
        )
