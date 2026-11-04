"""P0 hardening for Sada: audio limits are enforced before any spend, a failing
chunk cancels its siblings (releasing their budget holds), and a retryable
chunk failure is retried on the same candidate with backoff.

No network, no real sleeping, no ffmpeg: a synthetic WAV (probed from its
header and decoded by pydub's stdlib path), fake providers/budget/router, and
an injected sleep.
"""

from __future__ import annotations

import asyncio
import io
import math
import shutil
import struct
import subprocess
import wave
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.pipelines.sada as sada_module
from app.audio.chunking import AudioChunker
from app.core.config import get_settings
from app.core.errors import AppError, ProviderError, ValidationFailure
from app.db.base import Base
from app.models.ai_job import AIJob, ProviderAttempt
from app.models.enums import Character, JobStatus, Provider, ProviderAccount, QualityTier, TaskType
from app.pipelines.base import PipelineContext
from app.pipelines.sada import SadaPipeline
from app.providers.base import ProviderUsage, TranscriptionResult
from app.providers.candidate import ProviderCandidate
from app.providers.capabilities import Capability
from app.schemas.sada import SadaResult
from app.services.provider_budget import BudgetReservation
from app.utils.hash import sha256_bytes


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(element: object, compiler: object, **kw: object) -> str:
    return "JSON"


SAMPLE_RATE = 16_000


def _tone(duration_s: float) -> list[int]:
    n = int(SAMPLE_RATE * duration_s)
    return [int(12_000 * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE)) for i in range(n)]


def _silence(duration_s: float) -> list[int]:
    return [0] * int(SAMPLE_RATE * duration_s)


def _wav_bytes(samples: list[int]) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(SAMPLE_RATE)
        writer.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buffer.getvalue()


@pytest.fixture
def wav_9s() -> bytes:
    # tone(4) silence(1) tone(4): with the chunk settings below this plans
    # three chunks, cut at the silence and at the next 4 s mark.
    return _wav_bytes(_tone(4) + _silence(1) + _tone(4))


@pytest.fixture
def sada_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    get_settings.cache_clear()
    monkeypatch.setenv("SADA_CHUNK_THRESHOLD_SECONDS", "3")
    monkeypatch.setenv("SADA_CHUNK_TARGET_SECONDS", "4")
    monkeypatch.setenv("SADA_CHUNK_OVERLAP_SECONDS", "1")
    monkeypatch.setenv("SADA_CHUNK_SILENCE_SEARCH_WINDOW_SECONDS", "2")
    monkeypatch.setenv("SADA_CHUNK_MIN_SILENCE_LEN_MS", "500")
    yield monkeypatch
    get_settings.cache_clear()


@pytest.fixture
async def attempt_session_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[async_sessionmaker[Any]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'attempts.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[ProviderAttempt.__table__])  # type: ignore[list-item]
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(sada_module, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


class _Circuit:
    async def record_success(self, account: ProviderAccount) -> None:
        pass

    async def record_failure(self, account: ProviderAccount) -> None:
        pass


class _Budget:
    """Tracks every hold so a test can assert none is left outstanding."""

    def __init__(self) -> None:
        self.reserve_calls = 0
        self.releases = 0
        self.commits = 0
        self.holds: set[int] = set()
        self._next = 0

    async def reserve(self, account: ProviderAccount, max_cost_usd: float, job_id: Any) -> Any:
        self.reserve_calls += 1
        self._next += 1
        self.holds.add(self._next)
        return BudgetReservation(
            account=account, reserved_usd=max_cost_usd, granted=True, hold_id=self._next  # type: ignore[arg-type]
        )

    async def release(self, reservation: Any) -> None:
        self.releases += 1
        self.holds.discard(reservation.hold_id)

    async def commit_actual(self, reservation: Any, result: Any) -> None:
        self.commits += 1
        self.holds.discard(reservation.hold_id)


class _Router:
    def __init__(self, provider: Any) -> None:
        self.circuit = _Circuit()
        self.provider = provider
        self.capability_calls = 0

    async def candidates_for_capability(
        self, capability: Capability, routing_key: str, *, allow_fallback: bool = True
    ) -> list[ProviderCandidate]:
        self.capability_calls += 1
        return [
            ProviderCandidate(
                provider=Provider.OPENAI,
                account_id=ProviderAccount.PRIMARY,
                model="gpt-4o-mini-transcribe",
                task_type=TaskType.SADA_TRANSCRIBE_AUDIO.value,
                quality_tier=QualityTier.BALANCED,
                timeout_seconds=60,
                max_output_tokens=4000,
                budget_policy="default",
                pricing_version="test",
                priority=1,
                instance=self.provider,
            )
        ]


class _Generation:
    def __init__(self, provider: Any) -> None:
        self.router = _Router(provider)
        self.budget = _Budget()

    async def generate(self, **kwargs: Any) -> Any:
        raise AssertionError("literal cleanup must never call generate()")


class _Backend:
    def __init__(self, content: bytes) -> None:
        self._content = content
        self.sha = sha256_bytes(content)

    async def get_source_manifest(self, *, source_id: str, **_: Any) -> Any:
        return SimpleNamespace(
            source_id=source_id,
            title="lecture.wav",
            mime_type="audio/wav",
            size_bytes=len(self._content),
            content_sha256=self.sha,
        )

    async def download_source(self, *, manifest: Any, user_id: str) -> bytes:
        return self._content


class _Session:
    def add(self, obj: Any) -> None:
        pass

    async def flush(self) -> None:
        pass

    async def commit(self) -> None:
        pass


def _result(text: str, model: str) -> TranscriptionResult:
    return TranscriptionResult(
        text=text,
        segments=[],
        account=ProviderAccount.PRIMARY,
        model=model,
        response_id="resp",
        usage=ProviderUsage(audio_seconds=1.0),
        estimated_cost_usd=0.01,
    )


class _Provider:
    """Base fake: subclasses override `behave(call_index)`."""

    def __init__(self) -> None:
        self.calls = 0
        self.in_flight = 0

    async def transcribe(self, *, model: str, **_: Any) -> TranscriptionResult:
        index = self.calls
        self.calls += 1
        self.in_flight += 1
        try:
            return await self.behave(index, model)
        finally:
            self.in_flight -= 1

    async def behave(self, index: int, model: str) -> TranscriptionResult:
        return _result(f"chunk {index}", model)


def _context(content: bytes, provider: Any) -> tuple[PipelineContext, _Generation]:
    backend = _Backend(content)
    generation = _Generation(provider)
    job = AIJob(
        id=uuid4(),
        user_id="user-1",
        project_id="project-1",
        request_id=str(uuid4()),
        task_type=TaskType.SADA_TRANSCRIBE_AUDIO,
        character=Character.SADA,
        status=JobStatus.RETRIEVING,
        progress_message="start",
        request_payload={
            "source_id": "source-1",
            "language": "ar",
            "diarize": False,
            "known_terms": [],
            "cleanup_level": "literal",
        },
        source_ids=["source-1"],
        source_versions={"source-1": backend.sha},
        allow_fallback=True,
    )
    context = PipelineContext(
        session=_Session(),  # type: ignore[arg-type]
        job=job,
        backend=backend,  # type: ignore[arg-type]
        generation=generation,  # type: ignore[arg-type]
        ingestion=None,  # type: ignore[arg-type]
    )
    return context, generation


class _Sleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


# --------------------------------------------------------------------- A ----


async def test_over_limit_audio_is_rejected_before_any_provider_spend(
    wav_9s: bytes, sada_env: pytest.MonkeyPatch
) -> None:
    sada_env.setenv("MAX_AUDIO_SECONDS", "5")
    provider = _Provider()
    context, generation = _context(wav_9s, provider)

    with pytest.raises(ValidationFailure) as raised:
        await SadaPipeline().execute(context)

    assert raised.value.code == "audio_too_long"
    assert "limit" in raised.value.message
    assert raised.value.retryable is False
    # Nothing was routed, reserved or sent.
    assert generation.router.capability_calls == 0
    assert generation.budget.reserve_calls == 0
    assert provider.calls == 0


async def test_audio_at_the_limit_is_still_accepted(
    wav_9s: bytes, sada_env: pytest.MonkeyPatch, attempt_session_factory: Any
) -> None:
    sada_env.setenv("MAX_AUDIO_SECONDS", "9")
    sada_env.setenv("MAX_AUDIO_CHUNKS", "8")
    provider = _Provider()
    context, _ = _context(wav_9s, provider)

    result = await SadaPipeline().execute(context)

    assert provider.calls == 3
    assert SadaResult.model_validate(result.result_json).full_transcript


async def test_audio_needing_too_many_chunks_is_rejected_before_any_spend(
    wav_9s: bytes, sada_env: pytest.MonkeyPatch
) -> None:
    sada_env.setenv("MAX_AUDIO_CHUNKS", "2")  # the 9 s file plans 3 chunks
    provider = _Provider()
    context, generation = _context(wav_9s, provider)

    with pytest.raises(ValidationFailure) as raised:
        await SadaPipeline().execute(context)

    assert raised.value.code == "audio_too_many_chunks"
    assert generation.budget.reserve_calls == 0
    assert provider.calls == 0


async def test_chunk_cap_is_checked_before_decoding_when_duration_is_known(
    wav_9s: bytes, sada_env: pytest.MonkeyPatch
) -> None:
    sada_env.setenv("MAX_AUDIO_CHUNKS", "1")

    def _never_decode(*_: Any, **__: Any) -> Any:
        raise AssertionError("the audio must not be decoded once the chunk cap is exceeded")

    sada_env.setattr(AudioChunker, "load", _never_decode)
    context, generation = _context(wav_9s, _Provider())

    with pytest.raises(ValidationFailure) as raised:
        await SadaPipeline().execute(context)

    assert raised.value.code == "audio_too_many_chunks"
    assert generation.budget.reserve_calls == 0


async def test_duration_is_rechecked_after_decode_when_the_probe_cannot_tell(
    wav_9s: bytes, sada_env: pytest.MonkeyPatch
) -> None:
    sada_env.setenv("MAX_AUDIO_SECONDS", "5")
    sada_env.setattr(sada_module, "probe_duration_seconds", lambda *_: None)
    provider = _Provider()
    context, generation = _context(wav_9s, provider)

    with pytest.raises(ValidationFailure) as raised:
        await SadaPipeline().execute(context)

    assert raised.value.code == "audio_too_long"
    assert generation.budget.reserve_calls == 0
    assert provider.calls == 0


def test_loading_compressed_audio_decodes_to_16k_mono_via_ffmpeg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: list[list[str]] = []

    def fake_run(argv: list[str], **_: Any) -> Any:
        captured.append(argv)
        Path(argv[-1]).write_bytes(_wav_bytes(_tone(1)))
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(subprocess, "run", fake_run)

    audio = AudioChunker(min_silence_len_ms=500, silence_thresh_dbfs=-40).load(
        b"not-really-mp3", mime_type="audio/mpeg"
    )

    argv = captured[0]
    assert argv[argv.index("-ac") + 1] == "1"
    assert argv[argv.index("-ar") + 1] == "16000"
    assert audio.channels == 1
    assert audio.frame_rate == 16_000
    assert len(audio) == 1000


# --------------------------------------------------------------------- B ----


class _OneFailsRestBlock(_Provider):
    """First call fails (once a sibling is in flight); the rest wait forever."""

    def __init__(self) -> None:
        super().__init__()
        self.blocked = 0
        self.cancelled = 0
        self._sibling_blocked = asyncio.Event()

    async def behave(self, index: int, model: str) -> TranscriptionResult:
        if index == 0:
            await self._sibling_blocked.wait()
            raise ProviderError("provider down", code="provider_unavailable", retryable=False)
        self.blocked += 1
        self._sibling_blocked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        raise AssertionError("unreachable")


async def test_one_failed_chunk_cancels_siblings_and_releases_their_holds(
    wav_9s: bytes, sada_env: pytest.MonkeyPatch, attempt_session_factory: Any
) -> None:
    provider = _OneFailsRestBlock()
    context, generation = _context(wav_9s, provider)

    with pytest.raises(AppError) as raised:
        # A timeout (not a hang) is how un-cancelled siblings would show up.
        await asyncio.wait_for(SadaPipeline().execute(context), timeout=20)

    # The real failure surfaces (not an ExceptionGroup), with its error code.
    assert raised.value.code == "transcription_failed"
    # Every sibling that was in flight was cancelled -- and is finished, not
    # still running -- by the time the pipeline returns control to the job.
    assert provider.blocked >= 1
    assert provider.cancelled == provider.blocked
    assert provider.in_flight == 0
    assert all(t.done() for t in asyncio.all_tasks() if t is not asyncio.current_task())
    # No budget hold is left behind: the failed call and the cancelled ones
    # were all released, and nothing was committed for them.
    assert generation.budget.holds == set()
    assert generation.budget.commits == 0
    assert generation.budget.releases == generation.budget.reserve_calls
    # The attempt rows record the cancellation instead of staying STARTED.
    async with attempt_session_factory() as session:
        from sqlalchemy import select

        rows = (await session.scalars(select(ProviderAttempt))).all()
    assert rows
    assert all(row.status.value == "failed" for row in rows)
    assert {row.error_code for row in rows} >= {"cancelled"}


class _FailsOnceThenWorks(_Provider):
    async def behave(self, index: int, model: str) -> TranscriptionResult:
        if index == 0:
            raise ProviderError("rate limited", code="provider_rate_limited", retryable=True)
        return _result(f"call {index}", model)


async def test_a_retryable_chunk_failure_is_retried_on_the_same_candidate_with_backoff(
    wav_9s: bytes, sada_env: pytest.MonkeyPatch, attempt_session_factory: Any
) -> None:
    sleeps = _Sleeps()
    provider = _FailsOnceThenWorks()
    context, generation = _context(wav_9s, provider)

    result = await SadaPipeline(sleep=sleeps, rng=lambda: 1.0).execute(context)

    # 3 chunks + 1 failed first try, all against the single candidate.
    assert provider.calls == 4
    assert sleeps.delays == [1.0]  # base 1 s, first retry, jitter at its upper end
    assert generation.budget.reserve_calls == 4
    assert generation.budget.releases == 1
    assert generation.budget.commits == 3
    assert generation.budget.holds == set()
    payload = SadaResult.model_validate(result.result_json)
    assert payload.full_transcript


class _AlwaysRateLimited(_Provider):
    async def behave(self, index: int, model: str) -> TranscriptionResult:
        raise ProviderError("rate limited", code="provider_rate_limited", retryable=True)


async def test_chunk_retries_are_bounded_by_provider_max_retries(
    wav_9s: bytes, sada_env: pytest.MonkeyPatch, attempt_session_factory: Any
) -> None:
    sada_env.setenv("PROVIDER_MAX_RETRIES", "2")
    sada_env.setenv("SADA_MAX_CONCURRENT_CHUNKS", "1")
    sleeps = _Sleeps()
    provider = _AlwaysRateLimited()
    context, generation = _context(wav_9s, provider)

    with pytest.raises(ProviderError) as raised:
        await SadaPipeline(sleep=sleeps, rng=lambda: 1.0).execute(context)

    assert raised.value.code == "transcription_failed"
    assert provider.calls == 3  # 1 try + 2 retries, then the chunk (and job) fails
    assert sleeps.delays == [1.0, 2.0]  # exponential: base * 2**retry_index
    assert generation.budget.holds == set()


class _NonRetryable(_Provider):
    async def behave(self, index: int, model: str) -> TranscriptionResult:
        raise ProviderError("bad audio", code="invalid_contract", retryable=False)


async def test_non_retryable_chunk_errors_are_not_retried(
    wav_9s: bytes, sada_env: pytest.MonkeyPatch, attempt_session_factory: Any
) -> None:
    sada_env.setenv("SADA_MAX_CONCURRENT_CHUNKS", "1")
    sleeps = _Sleeps()
    provider = _NonRetryable()
    context, _ = _context(wav_9s, provider)

    with pytest.raises(ProviderError):
        await SadaPipeline(sleep=sleeps, rng=lambda: 1.0).execute(context)

    assert provider.calls == 1
    assert sleeps.delays == []
