"""Worker-side observability: Sentry in Celery children, Prometheus multiprocess
aggregation, scrape-time DB gauges' failure behaviour, and the removed OTel setting."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from celery.signals import worker_process_init, worker_process_shutdown
from sentry_sdk.integrations.celery import CeleryIntegration

from app.core import metrics_runtime, telemetry
from app.core.config import Settings
from app.core.metrics_runtime import DbSnapshot, render_metrics_payload, snapshot_registry
from app.core.sentry import SENTRY_OPTIONS, init_sentry
from app.workers import celery_app as worker_module

ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ sentry


def test_init_sentry_is_a_no_op_without_a_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    import sentry_sdk

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: calls.append(kwargs))
    assert init_sentry(dsn=None, environment="test", release="1") is False
    assert init_sentry(dsn="", environment="test", release="1") is False
    assert calls == []


def test_init_sentry_applies_the_content_scrubbing_options(monkeypatch: pytest.MonkeyPatch) -> None:
    import sentry_sdk

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: calls.append(kwargs))
    integration = CeleryIntegration()
    assert init_sentry(
        dsn="https://key@sentry.invalid/1",
        environment="production",
        release="9",
        integrations=[integration],
    )
    (kwargs,) = calls
    assert kwargs["environment"] == "production" and kwargs["release"] == "9"
    assert kwargs["integrations"] == [integration]
    for key, value in SENTRY_OPTIONS.items():
        assert kwargs[key] is value or kwargs[key] == value


def test_worker_child_initialises_sentry_with_the_celery_integration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_init(**kwargs: Any) -> bool:
        seen.update(kwargs)
        return True

    monkeypatch.setattr(worker_module, "init_sentry", fake_init)
    monkeypatch.setattr(worker_module, "get_runner", lambda: None)
    monkeypatch.setattr(worker_module, "settings", Settings(sentry_dsn="https://k@s.invalid/1"))

    worker_module._init_worker_process()

    assert seen["dsn"] == "https://k@s.invalid/1"
    assert any(isinstance(item, CeleryIntegration) for item in seen["integrations"])


def test_worker_signal_handlers_are_connected_and_mark_the_child_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receivers_init = [r() for r, *_ in [(x[1],) for x in worker_process_init.receivers]]
    assert worker_module._init_worker_process in receivers_init
    receivers_stop = [r() for r, *_ in [(x[1],) for x in worker_process_shutdown.receivers]]
    assert worker_module._shutdown_worker_process in receivers_stop

    events: list[str] = []
    monkeypatch.setattr(worker_module, "close_runner", lambda: events.append("close"))
    monkeypatch.setattr(worker_module, "mark_child_process_dead", lambda: events.append("dead"))
    worker_module._shutdown_worker_process()
    assert events == ["close", "dead"]


def test_the_dead_otel_setting_is_gone() -> None:
    assert "otel_exporter_otlp_endpoint" not in Settings.model_fields
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "\nOTEL_EXPORTER_OTLP_ENDPOINT=" not in env_example
    assert "PROMETHEUS_MULTIPROC_DIR" in env_example


# -------------------------------------------------------------- prometheus


def _run(code: str, multiproc_dir: Path | None, *args: str) -> str:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "BARAQ_RUNTIME_MODE": "service"}
    env.pop("PROMETHEUS_MULTIPROC_DIR", None)
    env.pop("prometheus_multiproc_dir", None)
    if multiproc_dir is not None:
        env["PROMETHEUS_MULTIPROC_DIR"] = str(multiproc_dir)
    completed = subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


WRITER = """
import os
from prometheus_client import Gauge
from app.core.telemetry import AI_COST_USD, AI_REQUESTS
AI_REQUESTS.labels("fahes_generate_quiz", "completed").inc(3)
AI_COST_USD.labels("primary", "gpt-x").inc(0.25)
Gauge("baraq_test_live", "x", multiprocess_mode="livesum").set(1)
print(os.getpid())
"""

READER = """
import asyncio
from app.core.metrics_runtime import render_metrics_payload
print(asyncio.run(render_metrics_payload()).decode())
"""


def test_counters_incremented_in_another_process_are_visible_in_multiprocess_mode(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "prom" / "nested"  # missing: must be created, not crash
    pid = _run(WRITER, directory).strip()
    assert (directory / f"counter_{pid}.db").exists()

    exposition = _run(READER, directory)

    assert (
        'baraq_ai_requests_total{status="completed",task_type="fahes_generate_quiz"} 3.0'
        in exposition
    )
    assert 'baraq_ai_estimated_cost_usd_total{account="primary",model="gpt-x"} 0.25' in exposition


def test_counters_from_several_processes_are_summed(tmp_path: Path) -> None:
    _run(WRITER, tmp_path)
    _run(WRITER, tmp_path)
    exposition = _run(READER, tmp_path)
    assert (
        'baraq_ai_requests_total{status="completed",task_type="fahes_generate_quiz"} 6.0'
        in exposition
    )


def test_a_dead_child_loses_live_gauges_but_keeps_its_counters(tmp_path: Path) -> None:
    pid = _run(WRITER, tmp_path).strip()
    live = tmp_path / f"gauge_livesum_{pid}.db"
    assert live.exists()

    _run(
        "import sys\n"
        "from app.core.metrics_runtime import mark_child_process_dead\n"
        "mark_child_process_dead(int(sys.argv[1]))",
        tmp_path,
        pid,
    )

    assert not live.exists()
    assert (tmp_path / f"counter_{pid}.db").exists()
    assert "baraq_ai_requests_total" in _run(READER, tmp_path)


def test_without_the_variable_the_default_registry_is_used_and_marking_is_a_no_op(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    assert telemetry.AI_REQUESTS is not None  # declared in this process's registry
    assert metrics_runtime.multiprocess_dir() is None
    metrics_runtime.mark_child_process_dead(1)  # must not raise or touch anything
    payload = asyncio.run(render_metrics_payload()).decode()
    assert "# TYPE baraq_ai_requests_total counter" in payload
    assert "baraq_ai_db_metrics_up" not in payload  # no session factory, no DB section


# --------------------------------------------------------------- db gauges


def test_snapshot_registry_renders_every_gauge_family() -> None:
    from prometheus_client import generate_latest

    snapshot = DbSnapshot(
        outbox_counts={"pending": 2, "dispatching": 1, "dead": 4},
        outbox_oldest_pending_age_seconds=12.5,
        jobs_by_status={"queued": 3, "completed": 9},
        oldest_nonterminal_job_age_seconds=77.0,
    )
    text = generate_latest(snapshot_registry(snapshot)).decode()
    assert "baraq_ai_db_metrics_up 1.0" in text
    assert 'baraq_ai_outbox_events{status="dead"} 4.0' in text
    assert 'baraq_ai_outbox_events{status="pending"} 2.0' in text
    assert "baraq_ai_outbox_oldest_pending_age_seconds 12.5" in text
    assert 'baraq_ai_jobs{status="queued"} 3.0' in text
    assert "baraq_ai_oldest_nonterminal_job_age_seconds 77.0" in text


def test_a_database_failure_reports_up_zero_instead_of_failing_the_scrape() -> None:
    class BrokenFactory:
        def __call__(self) -> Any:
            raise ConnectionError("db down: password=hunter2hunter2")

    assert telemetry.AI_REQUESTS is not None
    payload = asyncio.run(render_metrics_payload(BrokenFactory())).decode()
    assert "baraq_ai_db_metrics_up 0.0" in payload
    assert "baraq_ai_outbox_events" not in payload
    assert "baraq_ai_requests_total" in payload  # process metrics still served


def test_a_slow_database_is_cut_off_by_the_timeout() -> None:
    class SlowSession:
        async def __aenter__(self) -> SlowSession:
            await asyncio.sleep(5)
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

    snapshot = asyncio.run(
        metrics_runtime.collect_db_snapshot(lambda: SlowSession(), timeout_seconds=0.05)  # type: ignore[arg-type, return-value]
    )
    assert snapshot is None
