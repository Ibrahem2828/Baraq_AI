from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import UTC, datetime

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import APIRouter
from fastapi.responses import ORJSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from app.api.dependencies import DbSession, RedisClient
from app.core.config import get_settings
from app.schemas.common import APIEnvelope, HealthStatus

router = APIRouter(prefix="/health", tags=["Health"])

# Readiness is probed every few seconds by the orchestrator, so the expensive
# parts are cached in-process: the script directory's head revision cannot
# change without a redeploy (computed once per process), and the comparison
# against the database's alembic_version is reused for a minute.
_MIGRATION_CHECK_TTL_SECONDS = 60.0
_BROKER_PING_TIMEOUT_SECONDS = 2.0
_expected_head: str | None = None
_migration_check: tuple[float, bool] | None = None  # (checked at monotonic, matches head)


def _read_script_head() -> str | None:
    return ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()


async def _migrations_match_head(session: DbSession) -> bool:
    global _expected_head, _migration_check
    now = time.monotonic()
    if _migration_check is not None and now - _migration_check[0] < _MIGRATION_CHECK_TTL_SECONDS:
        return _migration_check[1]
    if _expected_head is None:
        _expected_head = await asyncio.to_thread(_read_script_head)
    current_revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
    matches = bool(current_revision == _expected_head)
    _migration_check = (now, matches)
    return matches


async def _broker_reachable() -> bool:
    """Lightweight ping of the Celery broker with a short timeout. A job that
    is accepted while the broker is unreachable can only wait in the outbox,
    so readiness reports it. Non-Redis broker URLs are not probed."""
    broker_url = get_settings().celery_broker_url
    if not broker_url.startswith(("redis://", "rediss://")):
        return True
    client = Redis.from_url(
        broker_url,
        socket_connect_timeout=_BROKER_PING_TIMEOUT_SECONDS,
        socket_timeout=_BROKER_PING_TIMEOUT_SECONDS,
    )
    try:
        async with asyncio.timeout(_BROKER_PING_TIMEOUT_SECONDS):
            await client.ping()
        return True
    except Exception:
        return False
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


@router.get("/live", response_model=APIEnvelope[HealthStatus])
async def live() -> APIEnvelope[HealthStatus]:
    settings = get_settings()
    return APIEnvelope(
        data=HealthStatus(
            service=settings.app_name,
            version=settings.app_version,
            status="ok",
            timestamp=datetime.now(UTC),
        )
    )


@router.get("/ready", response_model=APIEnvelope[HealthStatus])
async def ready(
    session: DbSession, redis: RedisClient
) -> APIEnvelope[HealthStatus] | ORJSONResponse:
    settings = get_settings()
    database_status = "ok"
    redis_status = "ok"
    broker_status = "ok"
    migrations_status = "ok"
    status = "ok"
    try:
        await session.execute(text("SELECT 1"))
        if not await _migrations_match_head(session):
            migrations_status = "error"
            status = "degraded"
    except Exception:
        database_status = "error"
        migrations_status = "error"
        status = "degraded"
    try:
        await redis.ping()
    except Exception:
        redis_status = "error"
        status = "degraded"
    if not await _broker_reachable():
        broker_status = "error"
        status = "degraded"
    payload: APIEnvelope[HealthStatus] = APIEnvelope(
        data=HealthStatus(
            service=settings.app_name,
            version=settings.app_version,
            status=status,
            database=database_status,
            redis=redis_status,
            broker=broker_status,
            migrations=migrations_status,
            timestamp=datetime.now(UTC),
        )
    )
    return ORJSONResponse(
        status_code=200 if status == "ok" else 503,
        content=payload.model_dump(mode="json"),
    )
