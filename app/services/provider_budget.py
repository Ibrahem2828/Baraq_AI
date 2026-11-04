from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal
from app.models.ai_job import BudgetReservationHold, ProviderUsageMonth
from app.models.enums import ProviderAccount
from app.providers.base import EmbeddingResult, ProviderResult, TranscriptionResult

logger = get_logger(__name__)

# In-process ledger of jobs that have been granted at least one provider
# reservation during this worker's current attempt. A reservation means a paid
# call may have been issued -- even when it was later released after a failure
# -- and nothing in the database records that for embeddings/transcription
# (those have no ProviderAttempt row, and the hold row is deleted when it is
# settled). The job processor consults this before it will retry a failed job,
# so "no reservation was ever granted" is a positive proof of zero spend
# rather than an assumption. It lives only as long as the process_job call
# that owns it (which discards the entry in its `finally`).
_JOBS_WITH_GRANTED_RESERVATIONS: set[uuid.UUID] = set()


def job_may_have_spent(job_id: uuid.UUID) -> bool:
    return job_id in _JOBS_WITH_GRANTED_RESERVATIONS


def forget_job_spend(job_id: uuid.UUID) -> None:
    _JOBS_WITH_GRANTED_RESERVATIONS.discard(job_id)


@dataclass(slots=True, frozen=True)
class BudgetReservation:
    """A provisional hold against a monthly budget, taken before a paid call
    is made so concurrent workers can't each pass a stale "still under
    budget" check and jointly overspend. Every reservation -- granted or not
    -- must be resolved exactly once, by either `commit_actual()` (the call
    happened -- convert the hold into the real recorded cost) or `release()`
    (the call never happened, or failed, or a different candidate was used
    instead).

    `hold_id` is the matching BudgetReservationHold row (None when nothing
    was granted, so there is nothing to track) -- see that model's docstring
    for why a row, not just this in-memory object, has to exist."""

    account: ProviderAccount
    reserved_usd: float
    granted: bool
    hold_id: uuid.UUID | None = None


class ProviderBudgetService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.settings = get_settings()

    @staticmethod
    def current_month() -> str:
        return datetime.now(UTC).strftime("%Y-%m")

    def budget_for(self, account: ProviderAccount) -> float:
        # Mock/Replay accounts fall through to 0.0, which reserve() below
        # treats as "no cap" -- consistent, since they never incur real cost.
        mapping = {
            ProviderAccount.PRIMARY: self.settings.openai_primary_monthly_budget_usd,
            ProviderAccount.SECONDARY: self.settings.openai_secondary_monthly_budget_usd,
            ProviderAccount.GEMINI_PRIMARY: self.settings.gemini_primary_monthly_budget_usd,
        }
        return mapping.get(account, 0.0)

    async def usage_for(self, account: ProviderAccount) -> ProviderUsageMonth | None:
        """Read-only snapshot using the caller's own session (e.g. for
        reporting within an already-open unit of work). The mutating
        reserve/commit_actual/release methods below deliberately do NOT use
        `self.session` -- see their docstrings."""
        return cast(
            ProviderUsageMonth | None,
            await self.session.scalar(
                select(ProviderUsageMonth).where(
                    ProviderUsageMonth.provider_account == account,
                    ProviderUsageMonth.year_month == self.current_month(),
                )
            ),
        )

    @staticmethod
    async def _locked_usage_row(
        session: AsyncSession, account: ProviderAccount
    ) -> ProviderUsageMonth:
        usage = await session.scalar(
            select(ProviderUsageMonth)
            .where(
                ProviderUsageMonth.provider_account == account,
                ProviderUsageMonth.year_month == ProviderBudgetService.current_month(),
            )
            .with_for_update()
        )
        if usage is None:
            usage = ProviderUsageMonth(
                provider_account=account, year_month=ProviderBudgetService.current_month()
            )
            session.add(usage)
            await session.flush()
        return usage

    async def _reserve_once(
        self, account: ProviderAccount, max_cost_usd: float, job_id: uuid.UUID
    ) -> BudgetReservation:
        budget = self.budget_for(account)
        async with AsyncSessionLocal() as session:
            usage = await self._locked_usage_row(session, account)
            committed = usage.estimated_cost_usd + usage.reserved_cost_usd
            if budget > 0 and committed + max_cost_usd > budget:
                await session.commit()
                return BudgetReservation(account=account, reserved_usd=0.0, granted=False)
            usage.reserved_cost_usd = round(usage.reserved_cost_usd + max_cost_usd, 8)
            hold = BudgetReservationHold(
                job_id=job_id, provider_account=account, reserved_usd=max_cost_usd
            )
            session.add(hold)
            await session.commit()
        _JOBS_WITH_GRANTED_RESERVATIONS.add(job_id)
        return BudgetReservation(
            account=account, reserved_usd=max_cost_usd, granted=True, hold_id=hold.id
        )

    async def reserve(
        self, account: ProviderAccount, max_cost_usd: float, job_id: uuid.UUID
    ) -> BudgetReservation:
        """Atomically hold up to `max_cost_usd` against this account's
        monthly budget before a paid call is made.

        Deliberately uses its own short-lived session/transaction (mirroring
        `OutboxDispatcher`'s pattern in app/services/outbox_dispatcher.py)
        rather than the caller's long-lived, per-job session: the row lock
        this takes (SELECT ... FOR UPDATE) must be held only for the instant
        it takes to check-and-increment, not for however long the rest of
        the pipeline's larger transaction stays open -- otherwise a slow
        job would serialize every other concurrent call against the same
        provider account behind its lock for its whole duration.

        `job_id` identifies the BudgetReservationHold row this creates when
        granted, so a worker that dies before `commit_actual()`/`release()`
        runs leaves something job_recovery can find and give back -- see
        BudgetReservationHold's docstring.
        """
        try:
            return await self._reserve_once(account, max_cost_usd, job_id)
        except IntegrityError:
            # First reservation of the month for this account: two workers
            # raced to insert the usage row, and the loser's FOR UPDATE query
            # found no row to lock. The winner's insert is now committed;
            # retry once, and this time FOR UPDATE finds and locks it.
            return await self._reserve_once(account, max_cost_usd, job_id)

    @staticmethod
    async def _lock_hold(
        session: AsyncSession, reservation: BudgetReservation
    ) -> tuple[bool, BudgetReservationHold | None]:
        """Lock the reservation's hold row FIRST -- before any usage row.

        Every settlement path (commit_actual, release, release_orphaned_holds)
        takes locks in the same order, hold then usage, so two of them can
        never wait on each other's second lock. (reserve() only ever locks the
        usage row and then inserts a brand-new hold, so it cannot take part in
        a cycle.) Returns (tracked, hold): `tracked` is False for a reservation
        without a hold_id (nothing to verify), and `hold` is None when the row
        is already gone -- settled by another path or given back by recovery.
        """
        if reservation.hold_id is None:
            return False, None
        hold = await session.get(BudgetReservationHold, reservation.hold_id, with_for_update=True)
        return True, hold

    async def commit_actual(
        self,
        reservation: BudgetReservation,
        result: ProviderResult | TranscriptionResult | EmbeddingResult,
    ) -> None:
        """Reconcile a granted reservation with the real cost of a call that
        succeeded: release the hold and record the real usage/cost in the
        same locked row update, so nothing is ever double-counted. Uses its
        own short-lived session, same reasoning as `reserve()`.

        Idempotent with respect to the hold: if the hold row is already gone
        (recovery gave the reservation back while this call was still in
        flight) the reserved total is NOT decremented a second time -- that
        would release money some other job's hold still counts. The call did
        happen and was paid for, so its real usage is still recorded; a
        warning is logged. Over-counting spend is the safe direction."""
        async with AsyncSessionLocal() as session:
            tracked, hold = await self._lock_hold(session, reservation)
            usage = await self._locked_usage_row(session, reservation.account)
            if tracked and hold is None:
                logger.warning(
                    "budget_hold_already_settled",
                    operation="commit_actual",
                    hold_id=str(reservation.hold_id),
                    account=reservation.account.value,
                )
            else:
                usage.reserved_cost_usd = round(
                    max(0.0, usage.reserved_cost_usd - reservation.reserved_usd), 8
                )
            usage.request_count += 1
            usage.input_tokens += result.usage.input_tokens
            usage.output_tokens += result.usage.output_tokens
            usage.estimated_cost_usd = round(
                usage.estimated_cost_usd + result.estimated_cost_usd, 8
            )
            if hold is not None:
                await session.delete(hold)
            await session.commit()

    async def release(self, reservation: BudgetReservation) -> None:
        """Give back a reservation that was never spent: the call failed,
        raised before completion, or a different candidate succeeded
        instead. A no-op for a reservation that was never granted, and --
        with a warning -- for one whose hold row is already gone (settled, or
        released by job recovery), so a double release can never under-count
        what other holds still reserve. Uses its own short-lived session,
        same reasoning as `reserve()`."""
        if not reservation.granted or reservation.reserved_usd <= 0:
            return
        async with AsyncSessionLocal() as session:
            tracked, hold = await self._lock_hold(session, reservation)
            if tracked and hold is None:
                logger.warning(
                    "budget_hold_already_settled",
                    operation="release",
                    hold_id=str(reservation.hold_id),
                    account=reservation.account.value,
                )
                await session.commit()
                return
            usage = await self._locked_usage_row(session, reservation.account)
            usage.reserved_cost_usd = round(
                max(0.0, usage.reserved_cost_usd - reservation.reserved_usd), 8
            )
            if hold is not None:
                await session.delete(hold)
            await session.commit()

    async def release_orphaned_holds(self, job_id: uuid.UUID) -> float:
        """Release and delete every BudgetReservationHold still outstanding
        for a job, for a caller (job_recovery) that is about to mark it
        FAILED and has no live BudgetReservation object -- the worker that
        held one is gone. Returns the total released, for logging/metrics.
        A job in normal operation never has a row here by the time it
        reaches a terminal state, so this is a no-op on the happy path."""
        released = 0.0
        async with AsyncSessionLocal() as session:
            holds = (
                await session.scalars(
                    select(BudgetReservationHold)
                    .where(BudgetReservationHold.job_id == job_id)
                    # Holds first (locked here), usage rows second, accounts in
                    # a fixed order -- the same order commit_actual/release use.
                    .order_by(BudgetReservationHold.provider_account, BudgetReservationHold.id)
                    .with_for_update()
                )
            ).all()
            for hold in holds:
                usage = await self._locked_usage_row(session, hold.provider_account)
                usage.reserved_cost_usd = round(
                    max(0.0, usage.reserved_cost_usd - hold.reserved_usd), 8
                )
                released += hold.reserved_usd
                await session.delete(hold)
            await session.commit()
        return round(released, 8)
