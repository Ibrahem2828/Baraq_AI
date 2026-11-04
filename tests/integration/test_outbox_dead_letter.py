"""Outbox delivery policy against a real PostgreSQL: bounded attempts, a `dead`
parking state, and no waiting for the stale-lock sweep on unexpected errors.

Skips unless BARAQ_AI_TEST_DATABASE_URL names a disposable PostgreSQL.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from structlog.testing import capture_logs

import app.services.outbox_dispatcher as dispatcher_module
from app.core.config import get_settings
from app.core.telemetry import AI_OUTBOX_DEAD_LETTERS
from app.db.base import Base
from app.models.ai_job import AIJob, JobDispatchOutboxEvent
from app.models.enums import Character, DispatchOutboxStatus, JobStatus, TaskType
from app.services.outbox_dispatcher import OutboxDispatcher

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
    monkeypatch.setattr(dispatcher_module, "AsyncSessionLocal", factory)
    monkeypatch.setattr(get_settings(), "outbox_max_attempts", 3)
    yield factory
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def make_event(
    factory: async_sessionmaker[AsyncSession], **overrides: object
) -> JobDispatchOutboxEvent:
    async with factory() as session:
        job = AIJob(
            user_id="user-1",
            project_id="project-1",
            request_id=str(uuid.uuid4()),
            task_type=TaskType.FAHES_GENERATE_QUIZ,
            character=Character.FAHES,
            status=JobStatus.QUEUED,
            idempotency_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            input_hash="a" * 64,
        )
        session.add(job)
        await session.flush()
        values: dict[str, object] = {
            "job_id": job.id,
            "event_type": "process_ai_job",
            "request_id": job.request_id,
        }
        values.update(overrides)
        event = JobDispatchOutboxEvent(**values)
        session.add(event)
        await session.commit()
        return event


async def reload(
    factory: async_sessionmaker[AsyncSession], event_id: uuid.UUID
) -> JobDispatchOutboxEvent:
    async with factory() as session:
        event = await session.get(JobDispatchOutboxEvent, event_id)
        assert event is not None
        return event


def dead_count() -> float:
    return float(AI_OUTBOX_DEAD_LETTERS.labels("process_ai_job")._value.get())


async def test_an_event_that_used_all_its_attempts_is_parked_dead_and_never_sent_again(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    event = await make_event(maker, attempt_count=3)
    sent: list[uuid.UUID] = []
    before = dead_count()

    with capture_logs() as logs:
        delivered = await OutboxDispatcher().dispatch_pending(lambda e: sent.append(e.id))

    assert delivered == 0
    assert sent == []
    stored = await reload(maker, event.id)
    assert stored.status == DispatchOutboxStatus.DEAD
    assert stored.locked_at is None
    assert dead_count() == before + 1
    errors = [entry for entry in logs if entry["log_level"] == "error"]
    assert len(errors) == 1
    assert errors[0]["event"] == "ai_outbox_dead_lettered"
    assert errors[0]["event_id"] == str(event.id)
    assert errors[0]["job_id"] == str(event.job_id)
    # Ids only: nothing else identifying or free-form is logged.
    assert set(errors[0]) <= {"event", "log_level", "event_id", "job_id", "reason"}

    # A later pass leaves it alone.
    await OutboxDispatcher().dispatch_pending(lambda e: sent.append(e.id))
    assert sent == []


async def test_an_event_older_than_the_max_age_is_parked_dead(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    event = await make_event(maker)
    async with maker() as session:
        await session.execute(
            update(JobDispatchOutboxEvent)
            .where(JobDispatchOutboxEvent.id == event.id)
            .values(created_at=datetime.now(UTC) - timedelta(days=3))
        )
        await session.commit()
    sent: list[uuid.UUID] = []

    await OutboxDispatcher().dispatch_pending(lambda e: sent.append(e.id))

    assert sent == []
    stored = await reload(maker, event.id)
    assert stored.status == DispatchOutboxStatus.DEAD
    assert stored.last_error == "dead:max_age"


async def test_a_non_network_error_is_an_attempt_with_backoff_not_a_stuck_lock(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    bad = await make_event(maker)
    good = await make_event(maker)
    sent: list[uuid.UUID] = []

    def enqueue(event: JobDispatchOutboxEvent) -> object:
        if event.id == bad.id:
            raise ValueError("cannot serialise")
        sent.append(event.id)
        return None

    await OutboxDispatcher().dispatch_pending(enqueue)

    stored = await reload(maker, bad.id)
    assert stored.status == DispatchOutboxStatus.PENDING, "not left DISPATCHING for 120 s"
    assert stored.locked_at is None
    assert stored.attempt_count == 1
    assert stored.last_error == "ValueError"
    assert stored.available_at > datetime.now(UTC)
    # The failure of one event does not abort the rest of the batch.
    assert sent == [good.id]
    assert (await reload(maker, good.id)).status == DispatchOutboxStatus.DISPATCHED


async def test_the_last_failed_attempt_parks_the_event_immediately(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    event = await make_event(maker, attempt_count=2)  # the next claim is attempt 3 of 3

    def enqueue(_: JobDispatchOutboxEvent) -> object:
        raise ConnectionError("broker down")

    await OutboxDispatcher().dispatch_pending(enqueue)

    stored = await reload(maker, event.id)
    assert stored.status == DispatchOutboxStatus.DEAD
    assert stored.attempt_count == 3


async def test_an_event_with_attempts_left_is_still_retried(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    event = await make_event(maker)

    def enqueue(_: JobDispatchOutboxEvent) -> object:
        raise ConnectionError("broker down")

    await OutboxDispatcher().dispatch_pending(enqueue)

    stored = await reload(maker, event.id)
    assert stored.status == DispatchOutboxStatus.PENDING
    assert stored.attempt_count == 1
