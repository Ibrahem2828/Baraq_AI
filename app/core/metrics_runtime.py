"""Prometheus runtime wiring: multiprocess aggregation and scrape-time DB gauges.

Why this exists
---------------
``/metrics`` is served by the API process, but ``baraq_ai_requests_total``,
``baraq_ai_estimated_cost_usd_total`` and the provider latency histograms are
incremented inside Celery prefork children -- different processes, so the API
never saw them. prometheus_client's multiprocess mode fixes that: when
``PROMETHEUS_MULTIPROC_DIR`` is set every process writes its samples to
mmap'd files in that directory and ``/metrics`` merges them.

* The variable must be in the real environment before ``prometheus_client``
  creates its first metric (it is read at import time), so it is set by the
  container/orchestrator, not by ``.env`` parsing.
* The directory must be shared by every process whose samples should appear
  on ``/metrics`` -- in docker-compose that is one named volume mounted into
  ``ai-api`` and the worker containers (a per-container tmpfs would hide the
  worker's counters from the API, which defeats the point). Files from dead
  processes keep their counter/histogram samples on purpose; delete the
  volume to reset counters.
* When the variable is unset nothing changes: single-process default registry.

Database gauges (outbox depth/age, jobs by status, oldest non-terminal job)
are not prometheus_client metrics at all: they are queried at scrape time in
the API process with a short timeout and rendered from a per-scrape registry,
so there is no background thread and no stale state to aggregate.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass, field

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    generate_latest,
    multiprocess,
)
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.ai_job import AIJob, JobDispatchOutboxEvent
from app.models.enums import DispatchOutboxStatus, JobStatus

__all__ = [
    "CONTENT_TYPE_LATEST",
    "DbSnapshot",
    "collect_db_snapshot",
    "mark_child_process_dead",
    "multiprocess_dir",
    "render_metrics_payload",
    "snapshot_registry",
]

PROMETHEUS_MULTIPROC_ENV = "PROMETHEUS_MULTIPROC_DIR"
DB_METRICS_TIMEOUT_SECONDS = 2.0

logger = get_logger(__name__)

_TERMINAL = (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELED)
_OUTBOX_STATUSES = (
    DispatchOutboxStatus.PENDING,
    DispatchOutboxStatus.DISPATCHING,
    DispatchOutboxStatus.DEAD,
)


def multiprocess_dir() -> str | None:
    value = os.environ.get(PROMETHEUS_MULTIPROC_ENV, "").strip()
    return value or None


def mark_child_process_dead(pid: int | None = None) -> None:
    """Drop a dead worker child's *live* gauge files (counters/histograms stay).

    No-op outside multiprocess mode. Safe to call from a Celery
    ``worker_process_shutdown`` handler.
    """
    if multiprocess_dir() is None:
        return
    try:
        multiprocess.mark_process_dead(  # type: ignore[no-untyped-call]
            pid if pid is not None else os.getpid()
        )
    except Exception:  # metrics bookkeeping must never break worker shutdown
        logger.warning("prometheus_mark_process_dead_failed", pid=pid)


@dataclass(slots=True)
class DbSnapshot:
    outbox_counts: dict[str, int] = field(default_factory=dict)
    outbox_oldest_pending_age_seconds: float = 0.0
    jobs_by_status: dict[str, int] = field(default_factory=dict)
    oldest_nonterminal_job_age_seconds: float = 0.0


async def _gather(session: AsyncSession) -> DbSnapshot:
    # Local to this transaction: a slow table must not hold the scrape (or a
    # pooled connection) for longer than the metrics timeout.
    await session.execute(
        text(f"SET LOCAL statement_timeout = {int(DB_METRICS_TIMEOUT_SECONDS * 1000)}")
    )
    now = func.now()
    snapshot = DbSnapshot(
        outbox_counts={status.value: 0 for status in _OUTBOX_STATUSES},
        jobs_by_status={status.value: 0 for status in JobStatus},
    )
    outbox_rows = await session.execute(
        select(JobDispatchOutboxEvent.status, func.count())
        .where(JobDispatchOutboxEvent.status.in_(_OUTBOX_STATUSES))
        .group_by(JobDispatchOutboxEvent.status)
    )
    for outbox_status, count in outbox_rows.all():
        snapshot.outbox_counts[outbox_status.value] = int(count)
    # Age is measured from available_at (when the event became due), not
    # created_at: an event deliberately parked in retry backoff is not stuck.
    oldest_pending = await session.scalar(
        select(func.extract("epoch", now - func.min(JobDispatchOutboxEvent.available_at))).where(
            JobDispatchOutboxEvent.status == DispatchOutboxStatus.PENDING
        )
    )
    snapshot.outbox_oldest_pending_age_seconds = max(0.0, float(oldest_pending or 0.0))
    job_rows = await session.execute(select(AIJob.status, func.count()).group_by(AIJob.status))
    for job_status, count in job_rows.all():
        snapshot.jobs_by_status[job_status.value] = int(count)
    oldest_job = await session.scalar(
        select(func.extract("epoch", now - func.min(AIJob.created_at))).where(
            AIJob.status.not_in(_TERMINAL)
        )
    )
    snapshot.oldest_nonterminal_job_age_seconds = max(0.0, float(oldest_job or 0.0))
    return snapshot


async def collect_db_snapshot(
    session_factory: Callable[[], AsyncSession],
    *,
    timeout_seconds: float = DB_METRICS_TIMEOUT_SECONDS,
) -> DbSnapshot | None:
    """One cheap read-only pass over the outbox and jobs tables.

    Returns None (and the scrape reports ``baraq_ai_db_metrics_up 0``) on any
    failure or timeout rather than failing the whole /metrics response.
    """
    try:
        async with asyncio.timeout(timeout_seconds):
            async with session_factory() as session:
                try:
                    return await _gather(session)
                finally:
                    await session.rollback()
    except Exception as exc:
        logger.warning("db_metrics_collection_failed", error_type=type(exc).__name__)
        return None


class _StaticCollector(Collector):
    def __init__(self, families: list[GaugeMetricFamily]) -> None:
        self._families = families

    def collect(self) -> list[GaugeMetricFamily]:
        return self._families


def snapshot_registry(snapshot: DbSnapshot | None) -> CollectorRegistry:
    registry = CollectorRegistry()
    up = GaugeMetricFamily(
        "baraq_ai_db_metrics_up", "1 if the scrape-time database gauges were collected"
    )
    up.add_metric([], 1.0 if snapshot is not None else 0.0)
    families: list[GaugeMetricFamily] = [up]
    if snapshot is not None:
        outbox = GaugeMetricFamily(
            "baraq_ai_outbox_events",
            "Dispatch outbox events by status (pending, dispatching, dead)",
            labels=["status"],
        )
        for status, count in sorted(snapshot.outbox_counts.items()):
            outbox.add_metric([status], count)
        oldest_outbox = GaugeMetricFamily(
            "baraq_ai_outbox_oldest_pending_age_seconds",
            "Seconds since the oldest still-pending outbox event became due",
        )
        oldest_outbox.add_metric([], snapshot.outbox_oldest_pending_age_seconds)
        jobs = GaugeMetricFamily(
            "baraq_ai_jobs", "Jobs by current status", labels=["status"]
        )
        for status, count in sorted(snapshot.jobs_by_status.items()):
            jobs.add_metric([status], count)
        oldest_job = GaugeMetricFamily(
            "baraq_ai_oldest_nonterminal_job_age_seconds",
            "Seconds since the oldest queued/running job was created",
        )
        oldest_job.add_metric([], snapshot.oldest_nonterminal_job_age_seconds)
        families += [outbox, oldest_outbox, jobs, oldest_job]

    registry.register(_StaticCollector(families))
    return registry


def _process_registry() -> CollectorRegistry:
    """Registry for the process counters/histograms (merged across processes
    in multiprocess mode, the default registry otherwise)."""
    if multiprocess_dir() is None:
        return REGISTRY
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
    return registry


async def render_metrics_payload(
    session_factory: Callable[[], AsyncSession] | None = None,
) -> bytes:
    payload = generate_latest(_process_registry())
    if session_factory is not None:
        snapshot = await collect_db_snapshot(session_factory)
        payload += generate_latest(snapshot_registry(snapshot))
    return payload
