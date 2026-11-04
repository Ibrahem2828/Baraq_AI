"""Scrape-time database gauges (outbox depth/age, jobs by status, oldest open job).

Runs in a private schema of the test database (schema_translate_map) so it
cannot collide with other suites that create and drop the public tables.
Skips unless BARAQ_AI_TEST_DATABASE_URL names a disposable database.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from prometheus_client import generate_latest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.metrics_runtime import collect_db_snapshot, render_metrics_payload, snapshot_registry
from app.db.base import Base
from app.models.ai_job import AIJob, JobDispatchOutboxEvent
from app.models.enums import Character, DispatchOutboxStatus, JobStatus, TaskType

TEST_DATABASE_URL = os.environ.get("BARAQ_AI_TEST_DATABASE_URL", "").strip()

pytestmark = [
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Set BARAQ_AI_TEST_DATABASE_URL."),
    pytest.mark.asyncio,
]


@pytest.fixture
async def maker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    schema = f"metrics_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with admin.begin() as connection:
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = admin.execution_options(schema_translate_map={None: schema})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def _job(status: JobStatus, *, age_seconds: int = 0) -> AIJob:
    token = uuid.uuid4().hex
    created = datetime.now(UTC) - timedelta(seconds=age_seconds)
    return AIJob(
        user_id="user-1",
        project_id="project-1",
        request_id=str(uuid.uuid4()),
        task_type=TaskType.FAHES_GENERATE_QUIZ,
        character=Character.FAHES,
        status=status,
        idempotency_hash=token + "0" * (64 - len(token)),
        input_hash="i" * 64,
        created_at=created,
    )


def _event(
    job: AIJob,
    status: DispatchOutboxStatus,
    *,
    due_seconds_ago: int = 0,
    kind: str = "process_ai_job",
) -> JobDispatchOutboxEvent:
    return JobDispatchOutboxEvent(
        job_id=job.id,
        event_type=kind,
        request_id=job.request_id,
        status=status,
        available_at=datetime.now(UTC) - timedelta(seconds=due_seconds_ago),
    )


async def test_an_empty_database_reports_zeroes_for_every_known_status(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    snapshot = await collect_db_snapshot(maker)

    assert snapshot is not None
    assert snapshot.outbox_counts == {"pending": 0, "dispatching": 0, "dead": 0}
    assert snapshot.outbox_oldest_pending_age_seconds == 0.0
    assert set(snapshot.jobs_by_status) == {status.value for status in JobStatus}
    assert set(snapshot.jobs_by_status.values()) == {0}
    assert snapshot.oldest_nonterminal_job_age_seconds == 0.0


async def test_counts_and_ages_reflect_the_tables(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session:
        queued = _job(JobStatus.QUEUED, age_seconds=600)
        generating = _job(JobStatus.GENERATING, age_seconds=120)
        completed_old = _job(JobStatus.COMPLETED, age_seconds=99_999)
        failed = _job(JobStatus.FAILED, age_seconds=88_888)
        session.add_all([queued, generating, completed_old, failed, _job(JobStatus.COMPLETED)])
        await session.flush()
        session.add_all(
            [
                _event(queued, DispatchOutboxStatus.PENDING, due_seconds_ago=300),
                _event(generating, DispatchOutboxStatus.PENDING, due_seconds_ago=30),
                _event(completed_old, DispatchOutboxStatus.DEAD),
                _event(failed, DispatchOutboxStatus.DEAD),
                _event(failed, DispatchOutboxStatus.DISPATCHING, kind="deliver_result_webhook"),
                _event(queued, DispatchOutboxStatus.DISPATCHED, kind="deliver_result_webhook"),
            ]
        )
        await session.commit()

    snapshot = await collect_db_snapshot(maker)

    assert snapshot is not None
    assert snapshot.outbox_counts == {"pending": 2, "dispatching": 1, "dead": 2}
    assert 295 <= snapshot.outbox_oldest_pending_age_seconds <= 330
    assert snapshot.jobs_by_status["queued"] == 1
    assert snapshot.jobs_by_status["generating"] == 1
    assert snapshot.jobs_by_status["completed"] == 2
    assert snapshot.jobs_by_status["failed"] == 1
    assert snapshot.jobs_by_status["canceled"] == 0
    # Terminal jobs (99 999 s old) must not count: the oldest *open* job is the 600 s one.
    assert 595 <= snapshot.oldest_nonterminal_job_age_seconds <= 640


async def test_a_future_dated_retry_is_not_counted_as_stuck(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with maker() as session:
        job = _job(JobStatus.QUEUED)
        session.add(job)
        await session.flush()
        session.add(_event(job, DispatchOutboxStatus.PENDING, due_seconds_ago=-600))
        await session.commit()

    snapshot = await collect_db_snapshot(maker)

    assert snapshot is not None
    assert snapshot.outbox_counts["pending"] == 1
    assert snapshot.outbox_oldest_pending_age_seconds == 0.0


async def test_render_includes_db_gauges_and_the_connection_is_released(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with maker() as session:
        session.add(_job(JobStatus.QUEUED, age_seconds=10))
        await session.commit()

    payload = (await render_metrics_payload(maker)).decode()

    assert "baraq_ai_db_metrics_up 1.0" in payload
    assert 'baraq_ai_jobs{status="queued"} 1.0' in payload
    assert 'baraq_ai_outbox_events{status="dead"} 0.0' in payload
    assert "baraq_ai_oldest_nonterminal_job_age_seconds" in payload
    # snapshot_registry of a real snapshot parses as valid exposition text.
    snapshot = await collect_db_snapshot(maker)
    assert generate_latest(snapshot_registry(snapshot)).startswith(b"# HELP")


async def test_a_missing_table_reports_up_zero_not_an_exception() -> None:
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool).execution_options(
        schema_translate_map={None: f"absent_{uuid.uuid4().hex[:8]}"}
    )
    try:
        snapshot = await collect_db_snapshot(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
    assert snapshot is None
