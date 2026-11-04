from __future__ import annotations

import os
from pathlib import Path

from prometheus_client import Counter, Histogram

# Multiprocess mode (see app/core/metrics_runtime.py): prometheus_client opens
# its mmap files in PROMETHEUS_MULTIPROC_DIR as soon as the first metric below
# is declared, so the directory has to exist by then.
if os.environ.get("PROMETHEUS_MULTIPROC_DIR", "").strip():
    Path(os.environ["PROMETHEUS_MULTIPROC_DIR"].strip()).mkdir(parents=True, exist_ok=True)

AI_REQUESTS = Counter(
    "baraq_ai_requests_total",
    "AI requests by task and status",
    ["task_type", "status"],
)
AI_PROVIDER_ATTEMPTS = Counter(
    "baraq_ai_provider_attempts_total",
    "Provider attempts by account, model and status",
    ["account", "model", "status"],
)
AI_LATENCY = Histogram(
    "baraq_ai_request_latency_seconds",
    "End-to-end AI request latency",
    ["task_type"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 45, 90, 180, 600),
)
AI_PROVIDER_LATENCY = Histogram(
    "baraq_ai_provider_latency_seconds",
    "Provider call latency",
    ["account", "model"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 45, 90, 180),
)
AI_COST_USD = Counter(
    "baraq_ai_estimated_cost_usd_total",
    "Estimated OpenAI cost in USD",
    ["account", "model"],
)
AI_OUTBOX_DEAD_LETTERS = Counter(
    "baraq_ai_outbox_dead_letters_total",
    "Outbox events parked as dead after exhausting their delivery policy",
    ["event_type"],
)
AI_JOB_RETRIES = Counter(
    "baraq_ai_job_retries_total",
    "Jobs re-queued after a retryable failure that spent nothing",
    ["task_type"],
)
