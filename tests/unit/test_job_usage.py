from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from app.db.base import Base
from app.models.ai_job import AIOutput
from app.models.enums import Provider, ProviderAccount
from app.providers.base import EmbeddingResult, ProviderUsage
from app.rag.embeddings import EmbeddingService
from app.services.job_usage import JobUsage
from app.services.webhook_delivery import build_result_webhook_payload


@compiles(JSONB, "sqlite")
def _jsonb_as_json(element: object, compiler: object, **kwargs: object) -> str:
    return "JSON"


@pytest.mark.asyncio
async def test_embedding_is_counted_and_output_survives_storage_and_webhook(tmp_path: Path) -> None:
    usage = JobUsage()
    result = EmbeddingResult(
        vectors=[[0.1]],
        account=ProviderAccount.PRIMARY,
        model="embedding",
        usage=ProviderUsage(input_tokens=12, total_tokens=12, cached_input_tokens=2),
        estimated_cost_usd=0.005,
    )

    class Budget:
        async def reserve(self, *args: object) -> object:
            return SimpleNamespace(granted=True)

        async def commit_actual(self, *args: object) -> None:
            pass

    class ProviderStub:
        async def embed(self, **kwargs: object) -> EmbeddingResult:
            return result

    service = EmbeddingService(
        SimpleNamespace(), session=SimpleNamespace(), job_id=uuid.uuid4(), usage=usage
    )  # type: ignore[arg-type]
    service.budget = Budget()  # type: ignore[assignment]
    candidate = SimpleNamespace(
        provider=Provider.OPENAI, instance=ProviderStub(), account_id=ProviderAccount.PRIMARY
    )
    await service._embed_within_budget(candidate, ["test"])  # type: ignore[arg-type]
    snapshot = usage.snapshot()
    assert snapshot["input_tokens"] == 12
    assert snapshot["cached_tokens"] == 2
    assert snapshot["stages"][0]["stage"] == "embedding"

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'usage.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[AIOutput.__table__])  # type: ignore[list-item]
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        output = AIOutput(
            job_id=uuid.uuid4(),
            result_json={},
            citations=[],
            provider_account=ProviderAccount.PRIMARY,
            model_name="embedding",
            input_tokens=12,
            output_tokens=0,
            total_tokens=12,
            estimated_cost_usd=0.005,
            usage_breakdown=snapshot,
            request_id=str(uuid.uuid4()),
            warnings=[],
            security_flags=[],
            validation_report={},
        )
        session.add(output)
        await session.commit()
        output_id = output.id
    async with factory() as session:
        stored = await session.get(AIOutput, output_id)
        assert stored is not None
        assert stored.usage_breakdown == snapshot
        event = SimpleNamespace(id=uuid.uuid4())
        job = SimpleNamespace(
            id=uuid.uuid4(),
            backend_request_id="backend-id",
            request_id="request",
            prompt_name="prompt",
            prompt_version="1",
            prompt_checksum="hash",
        )
        payload = build_result_webhook_payload(event=event, job=job, output=stored)  # type: ignore[arg-type]
        assert payload["metadata"]["usage"]["stages"] == snapshot["stages"]
        assert payload["metadata"]["usage"]["cost_usd"] == 0.005
    await engine.dispose()
