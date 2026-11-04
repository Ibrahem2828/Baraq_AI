from __future__ import annotations

import asyncio
import random
import time
from typing import Any

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ProviderError
from app.core.redaction import sanitize_exception
from app.core.retry import RandomFn, SleepFn, backoff_delay
from app.core.telemetry import AI_COST_USD, AI_PROVIDER_ATTEMPTS, AI_PROVIDER_LATENCY
from app.models.ai_job import AIJob, ProviderAttempt
from app.models.enums import ProviderAttemptStatus
from app.prompts.registry import PromptSpec
from app.providers.base import ProviderResult
from app.providers.capabilities import Capability
from app.providers.router import ProviderRouter
from app.services.cost import estimate_tokens, get_cost_calculator
from app.services.provider_budget import ProviderBudgetService
from app.services.routing_config import TaskRouting


class StructuredGenerationService:
    def __init__(
        self,
        *,
        session: AsyncSession,
        router: ProviderRouter,
        sleep: SleepFn = asyncio.sleep,
        rng: RandomFn = random.random,
    ) -> None:
        self.session = session
        self.router = router
        self.budget = ProviderBudgetService(session)
        # Injected so tests exercise the backoff schedule without sleeping.
        self._sleep = sleep
        self._rng = rng

    async def generate(
        self,
        *,
        job: AIJob,
        routing: TaskRouting,
        prompt: PromptSpec,
        user_input: str,
        output_model: type[BaseModel],
    ) -> ProviderResult:
        candidates = await self.router.ordered_candidates(
            routing,
            str(job.idempotency_hash),
            allow_fallback=job.allow_fallback,
            preferred_tier=job.model_tier,
        )
        last_error: Exception | None = None
        budget_refused = False
        attempt_number = len(job.attempts)
        for candidate in candidates:
            if candidate.instance is None:
                continue
            # Worst-case cost ceiling for one call to this candidate:
            # max_output_tokens is a real, provider-enforced bound (the call
            # cannot emit more), input is a char/4 estimate since exact input
            # tokens aren't known before the call is made.
            max_call_cost = get_cost_calculator().max_generation_cost(
                candidate.model,
                estimated_input_tokens=estimate_tokens(prompt.system_prompt + user_input),
                max_output_tokens=candidate.max_output_tokens,
            )
            for retry_index in range(max(1, self.router.settings.provider_max_retries + 1)):
                if retry_index > 0:
                    # Only reached after a retryable failure on this same
                    # candidate (whose reservation was already released):
                    # back off before spending on it again.
                    settings = self.router.settings
                    await self._sleep(
                        backoff_delay(
                            retry_index - 1,
                            base_seconds=settings.provider_retry_backoff_base_seconds,
                            max_seconds=settings.provider_retry_backoff_max_seconds,
                            rng=self._rng,
                        )
                    )
                reservation = await self.budget.reserve(candidate.account_id, max_call_cost, job.id)
                if not reservation.granted:
                    # Budget for this account is exhausted -- stop retrying it
                    # and let the outer loop try the next fallback candidate.
                    budget_refused = True
                    break
                attempt_number += 1
                attempt = ProviderAttempt(
                    job_id=job.id,
                    attempt_number=attempt_number,
                    provider_account=candidate.account_id,
                    model_name=candidate.model,
                    request_id=job.request_id,
                    status=ProviderAttemptStatus.STARTED,
                )
                self.session.add(attempt)
                await self.session.flush()
                # RC2 transaction-hygiene fix: commit the STARTED attempt row
                # now, before the external provider call below, instead of
                # only in the `finally` block after it returns. Without this,
                # the transaction flush() opened stayed open -- idle in
                # transaction, from PostgreSQL's point of view -- for the
                # full duration of the provider call, which can run for many
                # seconds under `candidate.timeout_seconds`. This mirrors the
                # pattern ProviderBudgetService.reserve/commit_actual/release
                # already use (see app/services/provider_budget.py): a short
                # transaction to record state, then the external I/O with
                # nothing open, then another short transaction to persist the
                # outcome. `attempt` remains fully usable after this commit --
                # AsyncSessionLocal's factory sets expire_on_commit=False, so
                # its attributes stay populated and further mutations below
                # are simply picked up by the next flush/commit.
                await self.session.commit()
                started = time.perf_counter()
                try:
                    async with asyncio.timeout(candidate.timeout_seconds):
                        result = await candidate.instance.generate_structured(
                            model=candidate.model,
                            instructions=prompt.system_prompt,
                            user_input=user_input,
                            output_model=output_model,
                            schema_name=prompt.name,
                            max_output_tokens=candidate.max_output_tokens,
                            reasoning_effort=candidate.reasoning_policy,
                            metadata={
                                "baraq_job_id": str(job.id),
                                "task_type": job.task_type.value,
                                "prompt_version": prompt.version,
                            },
                        )
                    attempt.status = ProviderAttemptStatus.SUCCEEDED
                    attempt.provider_response_id = result.response_id
                    attempt.latency_ms = result.latency_ms
                    attempt.input_tokens = result.usage.input_tokens
                    attempt.output_tokens = result.usage.output_tokens
                    attempt.estimated_cost_usd = result.estimated_cost_usd
                    await self.router.circuit.record_success(candidate.account_id)
                    await self.budget.commit_actual(reservation, result)
                    account_label = candidate.account_id.value
                    AI_PROVIDER_ATTEMPTS.labels(account_label, candidate.model, "succeeded").inc()
                    AI_PROVIDER_LATENCY.labels(account_label, candidate.model).observe(
                        result.latency_ms / 1000
                    )
                    AI_COST_USD.labels(account_label, candidate.model).inc(
                        result.estimated_cost_usd
                    )
                    await self.session.flush()
                    return result
                except AppError as exc:
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    attempt.status = ProviderAttemptStatus.FAILED
                    attempt.error_code = exc.code
                    attempt.error_message = sanitize_exception(exc)
                    attempt.retryable = exc.retryable
                    attempt.latency_ms = elapsed_ms
                    await self.budget.release(reservation)
                    await self.session.flush()
                    AI_PROVIDER_ATTEMPTS.labels(
                        candidate.account_id.value, candidate.model, "failed"
                    ).inc()
                    last_error = exc
                    if exc.retryable:
                        # Retried on this same candidate (bounded by
                        # provider_max_retries) whether or not fallback is
                        # allowed; once exhausted, the next candidate (if
                        # fallback is on) or the final error below.
                        await self.router.circuit.record_failure(candidate.account_id)
                        continue
                    if exc.code == "output_validation_failed" and job.allow_fallback:
                        # Malformed or off-schema output (production 2026-09-25:
                        # a model repeating itself until max_output_tokens) says
                        # nothing about the account's health -- no circuit
                        # penalty -- but the next candidate gets its turn.
                        break
                    raise
                except Exception as exc:
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    attempt.status = ProviderAttemptStatus.FAILED
                    attempt.error_code = exc.__class__.__name__
                    attempt.error_message = sanitize_exception(exc)
                    attempt.retryable = True
                    attempt.latency_ms = elapsed_ms
                    await self.budget.release(reservation)
                    await self.session.flush()
                    await self.router.circuit.record_failure(candidate.account_id)
                    last_error = exc
                    continue
                finally:
                    await self.session.commit()
        if isinstance(last_error, AppError):
            raise last_error
        if budget_refused and last_error is None:
            # Nothing was even attempted: every account was out of budget. Say
            # so, instead of reporting a provider outage that retrying would
            # not fix.
            raise ProviderError(
                "The provider budget for this period is exhausted",
                code="provider_budget_exhausted",
                retryable=False,
            )
        raise ProviderError(
            "All configured AI provider accounts failed",
            code="all_providers_failed",
            retryable=True,
        ) from last_error

    async def moderate(self, *, routing_key: str, texts: list[str]) -> list[dict[str, Any]]:
        """Screen generated output text through OpenAI's free moderation
        endpoint before it is persisted or shown to a student. A moderation
        outage or unavailable provider must never block content delivery --
        it only skips this extra safety net for that job, same as any other
        best-effort safety check layered on top of the domain schema
        validation that already gates every output."""
        candidates_texts = [text[:4000] for text in texts if text and text.strip()][:40]
        if not candidates_texts:
            return []
        try:
            candidates = await self.router.candidates_for_capability(
                Capability.MODERATION, routing_key, allow_fallback=False
            )
        except ProviderError:
            return []
        instance = candidates[0].instance
        if instance is None:
            return []
        try:
            results = await instance.moderate(
                model=self.router.settings.openai_moderation_model, inputs=candidates_texts
            )
        except AppError:
            return []
        flags: list[dict[str, Any]] = []
        for text, result in zip(candidates_texts, results, strict=False):
            if not result.get("flagged"):
                continue
            categories = result.get("categories") or {}
            flags.append(
                {
                    "flagged": True,
                    "categories": sorted(name for name, hit in categories.items() if hit),
                    "text_preview": text[:120],
                }
            )
        return flags
