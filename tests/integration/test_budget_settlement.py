"""Budget settlement against a real PostgreSQL.

commit_actual / release / release_orphaned_holds all lock the hold row first and
the usage row second, so racing them cannot deadlock, and a hold that is
already gone (settled, or given back by recovery) is never released twice --
which would silently under-count what other in-flight jobs still reserve.

Skips unless BARAQ_AI_TEST_DATABASE_URL names a disposable PostgreSQL.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.services.provider_budget as budget_module
from app.db.base import Base
from app.models.ai_job import AIJob, BudgetReservationHold, ProviderUsageMonth
from app.models.enums import Character, JobStatus, ProviderAccount, TaskType
from app.providers.base import EmbeddingResult, ProviderUsage
from app.services.provider_budget import ProviderBudgetService

TEST_DATABASE_URL = os.environ.get("BARAQ_AI_TEST_DATABASE_URL", "").strip()

pytestmark = [
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Set BARAQ_AI_TEST_DATABASE_URL."),
    pytest.mark.asyncio,
]


@pytest.fixture
async def maker(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(budget_module, "AsyncSessionLocal", factory)
    # No cap: these tests are about settlement, not about refusing a reservation.
    monkeypatch.setattr(ProviderBudgetService, "budget_for", lambda self, account: 0.0)
    yield factory
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def make_job(factory: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with factory() as session:
        job = AIJob(
            user_id="user-1",
            project_id="project-1",
            request_id=str(uuid.uuid4()),
            task_type=TaskType.FAHES_GENERATE_QUIZ,
            character=Character.FAHES,
            status=JobStatus.GENERATING,
            idempotency_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            input_hash="a" * 64,
        )
        session.add(job)
        await session.commit()
        return job.id


def result(cost: float) -> EmbeddingResult:
    return EmbeddingResult(
        vectors=[],
        account=ProviderAccount.PRIMARY,
        model="m",
        usage=ProviderUsage(input_tokens=10, total_tokens=10),
        estimated_cost_usd=cost,
    )


async def usage(factory: async_sessionmaker[AsyncSession]) -> ProviderUsageMonth:
    async with factory() as session:
        row = await session.scalar(
            select(ProviderUsageMonth).where(
                ProviderUsageMonth.provider_account == ProviderAccount.PRIMARY
            )
        )
        assert row is not None
        return row


async def hold_count(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        return len((await session.scalars(select(BudgetReservationHold))).all())


async def test_a_double_release_does_not_release_another_jobs_hold(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    job_a, job_b = await make_job(maker), await make_job(maker)
    service = ProviderBudgetService(session=None)  # type: ignore[arg-type]
    first = await service.reserve(ProviderAccount.PRIMARY, 2.0, job_a)
    await service.reserve(ProviderAccount.PRIMARY, 3.0, job_b)

    await service.release(first)
    await service.release(first)  # already gone: must be a no-op

    assert (await usage(maker)).reserved_cost_usd == pytest.approx(3.0)
    assert await hold_count(maker) == 1


async def test_release_after_recovery_already_gave_the_hold_back_is_a_no_op(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    job_a, job_b = await make_job(maker), await make_job(maker)
    service = ProviderBudgetService(session=None)  # type: ignore[arg-type]
    reservation = await service.reserve(ProviderAccount.PRIMARY, 2.0, job_a)
    await service.reserve(ProviderAccount.PRIMARY, 3.0, job_b)

    assert await service.release_orphaned_holds(job_a) == pytest.approx(2.0)
    await service.release(reservation)

    assert (await usage(maker)).reserved_cost_usd == pytest.approx(3.0)


async def test_commit_after_recovery_keeps_the_reserved_total_but_still_records_the_spend(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A call that finished after recovery released its hold did cost money:
    its usage is recorded (never under-count spend) but the hold is not
    subtracted a second time."""
    job_a, job_b = await make_job(maker), await make_job(maker)
    service = ProviderBudgetService(session=None)  # type: ignore[arg-type]
    reservation = await service.reserve(ProviderAccount.PRIMARY, 2.0, job_a)
    await service.reserve(ProviderAccount.PRIMARY, 3.0, job_b)
    await service.release_orphaned_holds(job_a)

    await service.commit_actual(reservation, result(1.5))

    row = await usage(maker)
    assert row.reserved_cost_usd == pytest.approx(3.0)
    assert row.estimated_cost_usd == pytest.approx(1.5)
    assert row.request_count == 1


async def test_a_normal_commit_settles_exactly_once(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    job = await make_job(maker)
    service = ProviderBudgetService(session=None)  # type: ignore[arg-type]
    reservation = await service.reserve(ProviderAccount.PRIMARY, 2.0, job)

    await service.commit_actual(reservation, result(1.25))

    row = await usage(maker)
    assert row.reserved_cost_usd == pytest.approx(0.0)
    assert row.estimated_cost_usd == pytest.approx(1.25)
    assert await hold_count(maker) == 0


async def test_racing_settlement_paths_neither_deadlock_nor_double_release(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """commit_actual and release_orphaned_holds used to take the usage and hold
    locks in opposite orders. Race them on many jobs at once: everything must
    finish, and the reserved total must be exactly the one hold nobody settles."""
    service = ProviderBudgetService(session=None)  # type: ignore[arg-type]
    survivor_job = await make_job(maker)
    await service.reserve(ProviderAccount.PRIMARY, 7.0, survivor_job)

    jobs = [await make_job(maker) for _ in range(12)]
    reservations = [await service.reserve(ProviderAccount.PRIMARY, 1.0, job) for job in jobs]

    async def settle(index: int) -> None:
        if index % 3 == 0:
            await service.commit_actual(reservations[index], result(0.5))
        elif index % 3 == 1:
            await service.release(reservations[index])
        await service.release_orphaned_holds(jobs[index])

    async def commit_late(index: int) -> None:
        # The "zombie" worker finishing after recovery already ran.
        await service.commit_actual(reservations[index], result(0.5))

    await asyncio.wait_for(
        asyncio.gather(
            *(settle(i) for i in range(len(jobs))),
            *(commit_late(i) for i in range(len(jobs)) if i % 3 == 2),
        ),
        timeout=60,
    )

    row = await usage(maker)
    assert row.reserved_cost_usd == pytest.approx(7.0)
    assert await hold_count(maker) == 1
