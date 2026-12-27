from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    RateLimitError,
    ValidationFailure,
)
from app.core.idempotency import build_idempotency_scope, stable_hash
from app.models.ai_job import AIJob, JobDispatchOutboxEvent
from app.models.enums import TASK_QUEUE, Character, JobStatus, TaskType
from app.schemas.fahes import FahesRequest
from app.schemas.jobs import JobCreateRequest
from app.schemas.kholasa import KholasaRequest
from app.schemas.khota import KhotaRequest
from app.schemas.rasheed import RasheedRequest
from app.schemas.sada import SadaRequest
from app.services.backend_client import BackendClient
from app.services.job_state_machine import TERMINAL_JOB_STATES, JobStateMachine

TASK_CHARACTER = {
    TaskType.FAHES_GENERATE_QUIZ: Character.FAHES,
    TaskType.KHOTA_GENERATE_PLAN: Character.KHOTA,
    TaskType.RASHEED_RECOMMENDATIONS: Character.RASHEED,
    TaskType.KHOLASA_GENERATE_SUMMARY: Character.KHOLASA,
    TaskType.SADA_TRANSCRIBE_AUDIO: Character.SADA,
}

TASK_SCHEMAS: dict[TaskType, type[BaseModel]] = {
    TaskType.FAHES_GENERATE_QUIZ: FahesRequest,
    TaskType.KHOTA_GENERATE_PLAN: KhotaRequest,
    TaskType.RASHEED_RECOMMENDATIONS: RasheedRequest,
    TaskType.KHOLASA_GENERATE_SUMMARY: KholasaRequest,
    TaskType.SADA_TRANSCRIBE_AUDIO: SadaRequest,
}


class JobService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @staticmethod
    def ensure_character_enabled(task_type: TaskType, enabled_characters: list[str]) -> None:
        """Refuse a task whose character this deployment does not expose."""
        character = TASK_CHARACTER.get(task_type)
        if character is None or character.value not in enabled_characters:
            raise AuthorizationError(
                "This character is not available in this release",
                code="character_not_enabled",
            )

    @staticmethod
    def validate_payload(task_type: TaskType, payload: dict[str, Any]) -> dict[str, Any]:
        schema = TASK_SCHEMAS.get(task_type)
        if schema is None:
            raise ValidationFailure("Task type is not supported", code="invalid_task_type")
        try:
            return schema.model_validate(payload).model_dump(mode="json")
        except ValidationError as exc:
            # Validation errors are intentionally reduced to stable structural
            # information so source content never leaks through the API.
            raise ValidationFailure(
                "Task input does not match the required schema",
                code="invalid_task_input",
                details={
                    "errors": [
                        {"loc": list(error["loc"]), "type": error["type"]}
                        for error in exc.errors(include_input=False)
                    ]
                },
            ) from exc

    @staticmethod
    def validate_source_contract(request: JobCreateRequest) -> None:
        """The signed snapshot must cover both the wire scope and task input."""
        if request.source_ids is None or request.source_versions is None:
            raise ValidationFailure("Source snapshot is required", code="source_version_mismatch")
        ids = request.source_ids
        versions = request.source_versions
        task_ids = [str(item) for item in request.input.get("source_ids") or []]
        if request.task_type == TaskType.SADA_TRANSCRIBE_AUDIO:
            task_ids = [str(request.input["source_id"])]
        if (
            len(ids) != len(set(ids))
            or set(ids) != set(versions)
            or not set(task_ids).issubset(set(ids))
            or any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in versions.values())
        ):
            raise ValidationFailure(
                "Source scope or version is invalid", code="source_version_mismatch"
            )

    @staticmethod
    async def freeze_source_versions(
        *,
        user_id: str,
        project_id: str | None,
        task_type: TaskType,
        payload: dict[str, Any],
        backend: BackendClient,
        expected_source_ids: list[str] | None = None,
        expected_source_versions: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Freeze the exact Django manifest versions authorised for this job.

        Source ownership is checked by Django before a durable job is written;
        the worker later rejects a changed manifest rather than silently using
        newer material with an old request. Also the first point a source's
        project is checked against the job's own project_id (blueprint
        02_AI_PLATFORM.md §3.2) -- before any durable job row is even created.
        """
        source_ids = [str(item) for item in payload.get("source_ids") or []]
        if task_type == TaskType.SADA_TRANSCRIBE_AUDIO:
            source_ids = [str(payload["source_id"])]
        if expected_source_ids is not None:
            source_ids = expected_source_ids
        if source_ids and project_id is None:
            # Blueprint 02_AI_PLATFORM.md §3.2: "every task that depends on
            # sources carries a project_id" -- user_id + source_ids alone is
            # not a sufficient authorization scope.
            raise ValidationFailure(
                "A project_id is required for a request that uses sources",
                code="project_id_required",
            )
        versions: dict[str, str] = {}
        for source_id in sorted(set(source_ids)):
            manifest = await backend.get_source_manifest(
                source_id=source_id, user_id=user_id, project_id=project_id
            )
            if expected_source_versions is not None and (
                expected_source_versions.get(source_id) != manifest.content_sha256
            ):
                raise ValidationFailure(
                    "Source version does not match the manifest", code="source_version_mismatch"
                )
            versions[source_id] = manifest.content_sha256
        return versions

    async def _ensure_below_active_job_cap(self, user_id: str) -> None:
        cap = get_settings().max_active_jobs_per_user
        active = await self.session.scalar(
            select(func.count())
            .select_from(AIJob)
            .where(AIJob.user_id == user_id, AIJob.status.not_in(list(TERMINAL_JOB_STATES)))
        )
        if int(active or 0) >= cap:
            raise RateLimitError(
                "Too many AI jobs are already running for this account",
                details={"code": "too_many_active_jobs", "max_active_jobs": cap},
            )

    async def create_job(
        self, *, user_id: str, request: JobCreateRequest, source_versions: dict[str, str]
    ) -> tuple[AIJob, bool]:
        payload = self.validate_payload(request.task_type, request.input)
        idempotency_hash = build_idempotency_scope(
            user_id=user_id,
            client_job_id=request.client_job_id,
        )
        input_hash = stable_hash(
            {
                "task_type": request.task_type.value,
                "input": payload,
                "model_policy": request.model_policy.model_dump(mode="json"),
            }
        )
        try:
            async with self.session.begin():
                existing = await self.session.scalar(
                    select(AIJob)
                    .where(AIJob.idempotency_hash == idempotency_hash)
                    .options(selectinload(AIJob.output))
                    .with_for_update()
                )
                if existing:
                    return self._existing_idempotency_result(existing, input_hash, request)

                await self._ensure_below_active_job_cap(user_id)
                source_ids = list(payload.get("source_ids") or [])
                if request.task_type == TaskType.SADA_TRANSCRIBE_AUDIO:
                    source_ids = [str(payload["source_id"])]
                if request.source_ids is not None:
                    source_ids = list(request.source_ids)
                job = AIJob(
                    user_id=user_id,
                    project_id=request.project_id,
                    backend_request_id=request.client_job_id,
                    request_id=str(request.trace.request_id),
                    task_type=request.task_type,
                    character=TASK_CHARACTER[request.task_type],
                    status=JobStatus.QUEUED,
                    progress_percent=0,
                    progress_message="Job accepted and queued for durable dispatch",
                    idempotency_hash=idempotency_hash,
                    input_hash=input_hash,
                    request_payload=payload,
                    source_ids=source_ids,
                    source_versions=source_versions,
                    model_tier=request.model_policy.tier,
                    allow_fallback=request.model_policy.allow_fallback,
                )
                self.session.add(job)
                await self.session.flush()
                self.session.add(
                    JobDispatchOutboxEvent(
                        job_id=job.id,
                        event_type="process_ai_job",
                        request_id=str(request.trace.request_id),
                        target_queue=TASK_QUEUE[request.task_type],
                    )
                )
            await self.session.refresh(job)
            # Celery delivery is deliberately not initiated here.  The outbox
            # dispatcher can safely retry even if this API process dies now.
            return job, False
        except IntegrityError:
            # A concurrent insert won the database constraint.  Re-read and
            # apply the exact same semantic idempotency decision.
            await self.session.rollback()
            existing = await self.session.scalar(
                select(AIJob)
                .where(AIJob.idempotency_hash == idempotency_hash)
                .options(selectinload(AIJob.output))
            )
            if existing is None:
                raise
            return self._existing_idempotency_result(existing, input_hash, request)

    async def existing_idempotency_result(
        self, *, user_id: str, request: JobCreateRequest
    ) -> tuple[AIJob, bool] | None:
        """Return a prior semantic request before contacting source services.

        A completed retry must remain idempotent even if its source has since
        been deleted or the Django source endpoint is temporarily unavailable.
        The insert transaction still re-checks this condition for races.
        """
        payload = self.validate_payload(request.task_type, request.input)
        input_hash = stable_hash(
            {
                "task_type": request.task_type.value,
                "input": payload,
                "model_policy": request.model_policy.model_dump(mode="json"),
            }
        )
        idempotency_hash = build_idempotency_scope(
            user_id=user_id,
            client_job_id=request.client_job_id,
        )
        # Explicitly scoped so this read-only lookup doesn't leave an
        # autobegun transaction open on the session: `create_job` right
        # after this (when there's no existing job to return) opens its own
        # `async with self.session.begin()`, which raises "A transaction is
        # already begun on this Session" if this SELECT above left one
        # dangling.
        async with self.session.begin():
            existing = await self.session.scalar(
                select(AIJob)
                .where(AIJob.idempotency_hash == idempotency_hash)
                .options(selectinload(AIJob.output))
            )
        return (
            self._existing_idempotency_result(existing, input_hash, request) if existing else None
        )

    @staticmethod
    def _existing_idempotency_result(
        existing: AIJob, input_hash: str, request: JobCreateRequest | None = None
    ) -> tuple[AIJob, bool]:
        if existing.input_hash != input_hash or (
            request is not None
            and (
                existing.project_id != request.project_id
                or (request.source_ids is not None and request.source_ids != existing.source_ids)
                or (
                    request.source_versions is not None
                    and request.source_versions != existing.source_versions
                )
            )
        ):
            raise ConflictError(
                "client_job_id was already used with a different request",
                code="idempotency_conflict",
            )
        return existing, True

    async def get_job_by_client_id(self, *, client_job_id: str, user_id: str) -> AIJob:
        # backend_request_id is only unique per (user_id, backend_request_id) --
        # see uq_ai_jobs_user_backend_request -- so user_id must always be part
        # of this lookup or two tenants' jobs could collide on the same id.
        job = await self.session.scalar(
            select(AIJob)
            .where(AIJob.backend_request_id == client_job_id, AIJob.user_id == user_id)
            .options(selectinload(AIJob.output), selectinload(AIJob.attempts))
        )
        if not job:
            raise NotFoundError("AI job not found")
        return job

    async def list_jobs(self, *, user_id: str, limit: int, offset: int) -> list[AIJob]:
        statement = (
            select(AIJob)
            .where(AIJob.user_id == user_id)
            .order_by(AIJob.created_at.desc())
            .offset(offset)
            .limit(limit)
            .options(selectinload(AIJob.output))
        )
        return list((await self.session.scalars(statement)).all())

    async def cancel_job_by_client_id(self, *, client_job_id: str, user_id: str) -> AIJob:
        async with self.session.begin():
            job = await self.session.scalar(
                select(AIJob)
                .where(AIJob.backend_request_id == client_job_id, AIJob.user_id == user_id)
                .options(selectinload(AIJob.output))
                .with_for_update()
            )
            if not job:
                raise NotFoundError("AI job not found")
            if job.status in TERMINAL_JOB_STATES:
                return job
            JobStateMachine.transition(
                job, target=JobStatus.CANCELED, message="Job canceled by Django gateway"
            )
            job.completed_at = datetime.now(UTC)
        return job
