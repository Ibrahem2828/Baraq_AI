from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.telemetry import AI_OUTBOX_DEAD_LETTERS
from app.db.session import AsyncSessionLocal
from app.models.ai_job import JobDispatchOutboxEvent
from app.models.enums import DispatchOutboxStatus

logger = get_logger(__name__)


class OutboxDispatcher:
    """Claim durable outbox rows and hand them to Celery at least once."""

    async def recover_stale_locks(self) -> int:
        settings = get_settings()
        stale_before = datetime.now(UTC) - timedelta(seconds=settings.outbox_lock_timeout_seconds)
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                update(JobDispatchOutboxEvent)
                .where(
                    JobDispatchOutboxEvent.status == DispatchOutboxStatus.DISPATCHING,
                    JobDispatchOutboxEvent.locked_at < stale_before,
                )
                .values(status=DispatchOutboxStatus.PENDING, locked_at=None)
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0)

    @staticmethod
    def _dead_reason(event: JobDispatchOutboxEvent, now: datetime) -> str | None:
        """Why this event has used up its delivery policy, or None while it
        still may be retried. `attempt_count` counts claims (incremented when
        claimed), so it equals the number of delivery attempts made so far."""
        settings = get_settings()
        if event.attempt_count >= settings.outbox_max_attempts:
            return "max_attempts"
        created = event.created_at
        if created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if (now - created).total_seconds() > settings.outbox_max_age_seconds:
                return "max_age"
        return None

    @staticmethod
    def _mark_dead(event: JobDispatchOutboxEvent, reason: str) -> None:
        """Park the event. Logs ids only (never payload/error text) and counts
        it. The row is kept for inspection; the job-level consequence (a QUEUED
        job whose dispatch died is failed by stale-job recovery, a terminal
        job's result stays pollable by Django) is handled elsewhere."""
        event.status = DispatchOutboxStatus.DEAD
        event.locked_at = None
        event.last_error = f"dead:{reason}"[:200]
        AI_OUTBOX_DEAD_LETTERS.labels(event.event_type).inc()
        logger.error(
            "ai_outbox_dead_lettered",
            event_id=str(event.id),
            job_id=str(event.job_id),
            reason=reason,
        )

    async def claim_pending(self) -> list[JobDispatchOutboxEvent]:
        settings = get_settings()
        now = datetime.now(UTC)
        async with AsyncSessionLocal() as session:
            events = list(
                (
                    await session.scalars(
                        select(JobDispatchOutboxEvent)
                        .where(
                            JobDispatchOutboxEvent.status == DispatchOutboxStatus.PENDING,
                            JobDispatchOutboxEvent.available_at <= now,
                        )
                        .order_by(JobDispatchOutboxEvent.created_at)
                        .limit(settings.outbox_dispatch_batch_size)
                        .with_for_update(skip_locked=True)
                    )
                ).all()
            )
            claimed: list[JobDispatchOutboxEvent] = []
            for event in events:
                reason = self._dead_reason(event, now)
                if reason is not None:
                    self._mark_dead(event, reason)
                    continue
                event.status = DispatchOutboxStatus.DISPATCHING
                event.locked_at = now
                event.attempt_count += 1
                claimed.append(event)
            await session.commit()
            return claimed

    async def mark_dispatched(self, event_id: object) -> None:
        async with AsyncSessionLocal() as session:
            event = await session.get(JobDispatchOutboxEvent, event_id, with_for_update=True)
            if event is None:
                return
            event.status = DispatchOutboxStatus.DISPATCHED
            event.dispatched_at = datetime.now(UTC)
            event.locked_at = None
            event.last_error = None
            await session.commit()

    async def release_for_retry(self, event_id: object, error: Exception) -> None:
        settings = get_settings()
        async with AsyncSessionLocal() as session:
            event = await session.get(JobDispatchOutboxEvent, event_id, with_for_update=True)
            if event is None:
                return
            reason = self._dead_reason(event, datetime.now(UTC))
            if reason is not None:
                self._mark_dead(event, reason)
                await session.commit()
                return
            delay_seconds = min(
                2 ** min(event.attempt_count, 16), settings.outbox_retry_max_seconds
            )
            event.status = DispatchOutboxStatus.PENDING
            event.available_at = datetime.now(UTC) + timedelta(seconds=delay_seconds)
            event.locked_at = None
            event.last_error = error.__class__.__name__[:200]
            await session.commit()
            logger.warning(
                "ai_outbox_retry_scheduled",
                event_id=str(event_id),
                request_id=event.request_id,
                event_type=event.event_type,
            )

    async def dispatch_pending(self, enqueue: Callable[[JobDispatchOutboxEvent], object]) -> int:
        """Publish a claimed event to its explicit Celery handler.

        ``process_ai_job`` is complete once the broker accepts it.  Result
        webhook events remain locked until their handler receives Django's
        acknowledgement, so an AI result can never be lost after generation.
        """
        await self.recover_stale_locks()
        events = await self.claim_pending()
        delivered = 0
        for event in events:
            try:
                enqueue(event)
            except Exception as exc:
                # Any failure to hand the event over -- broker down (OSError /
                # kombu OperationalError) but equally a serialization or routing
                # error -- is recorded as one attempt with backoff right away,
                # instead of leaving the row DISPATCHING until the stale-lock
                # sweep and aborting the rest of this batch.
                await self.release_for_retry(event.id, exc)
            else:
                if event.event_type == "process_ai_job":
                    await self.mark_dispatched(event.id)
                logger.info(
                    "ai_outbox_dispatched",
                    event_id=str(event.id),
                    request_id=event.request_id,
                    event_type=event.event_type,
                )
                delivered += 1
        return delivered
