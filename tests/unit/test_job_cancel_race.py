"""Regression tests for stale identity-map state versus concurrent job cancel.

`AsyncSession` uses `expire_on_commit=False`.  After a worker commits an early
transition it keeps its in-memory AIJob object; the gateway can cancel the row
in another session before the worker's next transition.  Every persisted
transition must re-read the row under the lock and refuse to move a terminal
(canceled) job.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from app.db.base import Base
from app.models.ai_job import AIJob, AIOutput, JobDispatchOutboxEvent, ProviderAttempt
from app.models.enums import Character, JobStatus, TaskType
from app.services.job_processor import _locked_job, _transition


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(element: object, compiler: object, **kw: object) -> str:
    return "JSON"


@pytest.fixture
async def job_sessions(tmp_path: Path) -> AsyncIterator[async_sessionmaker[Any]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cancel_race.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all,
            tables=[
                AIJob.__table__,
                AIOutput.__table__,
                ProviderAttempt.__table__,
                JobDispatchOutboxEvent.__table__,
            ],
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


def _new_job(status: JobStatus = JobStatus.QUEUED) -> AIJob:
    return AIJob(
        user_id="user-cancel-race",
        project_id="project-cancel-race",
        request_id=str(uuid.uuid4()),
        task_type=TaskType.FAHES_GENERATE_QUIZ,
        character=Character.FAHES,
        status=status,
        idempotency_hash=(uuid.uuid4().hex + uuid.uuid4().hex),
        input_hash=(uuid.uuid4().hex + uuid.uuid4().hex),
        request_payload={},
        source_ids=[],
        source_versions={},
        progress_message="queued",
    )


async def test_transition_refreshes_stale_job_and_refuses_to_overwrite_cancel(
    job_sessions: async_sessionmaker[Any],
) -> None:
    async with job_sessions() as setup:
        created = _new_job()
        setup.add(created)
        await setup.commit()
        job_id = str(created.id)

    async with job_sessions() as worker:
        job = await _locked_job(worker, job_id)
        assert job is not None
        assert job.status == JobStatus.QUEUED
        await worker.commit()  # releases the lock, keeps the identity-map object

    async with job_sessions() as gateway:
        canceled = await _locked_job(gateway, job_id)
        assert canceled is not None
        canceled.status = JobStatus.CANCELED
        canceled.completed_at = canceled.created_at
        await gateway.commit()

    moved = await _transition(worker, job, status=JobStatus.PREPARING, message="Preparing")

    assert moved is False
    async with job_sessions() as verify:
        stored = await verify.get(AIJob, uuid.UUID(job_id))
        assert stored is not None
        assert stored.status == JobStatus.CANCELED
        assert stored.progress_message == "queued"


async def test_transition_still_moves_and_commits_an_active_job(
    job_sessions: async_sessionmaker[Any],
) -> None:
    async with job_sessions() as setup:
        created = _new_job()
        setup.add(created)
        await setup.commit()
        job_id = str(created.id)

    async with job_sessions() as worker:
        job = await _locked_job(worker, job_id)
        assert job is not None
        await worker.commit()
        moved = await _transition(worker, job, status=JobStatus.PREPARING, message="Preparing")
        assert moved is True
        assert job.status == JobStatus.PREPARING
        assert job.started_at is not None

    async with job_sessions() as verify:
        stored = await verify.get(AIJob, uuid.UUID(job_id))
        assert stored is not None
        assert stored.status == JobStatus.PREPARING
        assert stored.started_at is not None
