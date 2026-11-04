from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError, ProviderError
from app.providers.candidate import ProviderCandidate
from app.providers.capabilities import Capability
from app.providers.model_aliases import embedding_model_for
from app.providers.router import ProviderRouter
from app.services.cost import estimate_tokens, get_cost_calculator
from app.services.provider_budget import ProviderBudgetService


def _signals_provider_unavailable(exc: Exception) -> bool:
    """Retryable provider/availability failures (429, 5xx, timeouts, network)
    count against the account's circuit; non-retryable ones (400 invalid input,
    401/403 auth, validation) and programming errors do not."""
    if isinstance(exc, AppError):
        return exc.retryable
    return isinstance(exc, ConnectionError | TimeoutError | OSError)


class EmbeddingService:
    def __init__(
        self, router: ProviderRouter, *, session: AsyncSession, job_id: uuid.UUID
    ) -> None:
        self.router = router
        self.settings = get_settings()
        self.budget = ProviderBudgetService(session)
        self.job_id = job_id

    async def embed_documents(self, texts: list[str], routing_key: str) -> list[list[float]]:
        candidates = await self.router.candidates_for_capability(Capability.EMBEDDINGS, routing_key)
        last_error: Exception | None = None
        budget_refused = False
        for candidate in candidates:
            if candidate.instance is None:
                continue
            try:
                vectors = await self._embed_within_budget(candidate, texts)
            except Exception as exc:
                last_error = exc
                # The circuit is shared by every job on this account, so only
                # evidence about the account's availability may open it. A 400
                # caused by one poisoned input says nothing about the account
                # and must not block generation for everyone else.
                if _signals_provider_unavailable(exc):
                    await self.router.circuit.record_failure(candidate.account_id)
                continue
            if vectors is None:
                # Budget ran out partway through this candidate's batches --
                # try the next fallback candidate instead of returning a
                # partial embedding set.
                budget_refused = True
                continue
            await self.router.circuit.record_success(candidate.account_id)
            return vectors
        if last_error:
            raise last_error
        if budget_refused:
            # Every candidate was out of budget: say so under its own code
            # rather than returning nothing (which callers saw as
            # `embedding_count_mismatch`).
            raise ProviderError(
                "The provider budget for this period is exhausted",
                code="provider_budget_exhausted",
                retryable=False,
            )
        return []

    async def _embed_within_budget(
        self, candidate: ProviderCandidate, texts: list[str]
    ) -> list[list[float]] | None:
        """Returns None if the budget ran out before all batches finished
        (caller should try the next candidate), raises on a real provider
        failure, otherwise returns the full embedding list."""
        assert candidate.instance is not None
        model = embedding_model_for(self.settings, candidate.provider)
        vectors: list[list[float]] = []
        for start in range(0, len(texts), 100):
            batch = texts[start : start + 100]
            # Exact input text is already known (nothing generated), so the
            # char/4 estimate here is only a placeholder ceiling for the
            # reservation -- commit_actual() records whatever the provider
            # actually reports/charges for this batch.
            estimated_tokens = sum(estimate_tokens(text) for text in batch)
            max_batch_cost = get_cost_calculator().embedding_cost(model, estimated_tokens)
            reservation = await self.budget.reserve(
                candidate.account_id, max_batch_cost, self.job_id
            )
            if not reservation.granted:
                return None
            try:
                result = await candidate.instance.embed(model=model, texts=batch)
            except Exception:
                await self.budget.release(reservation)
                raise
            vectors.extend(result.vectors)
            await self.budget.commit_actual(reservation, result)
        return vectors

    async def embed_query(self, query: str, routing_key: str) -> list[float]:
        vectors = await self.embed_documents([query], routing_key)
        return vectors[0]
