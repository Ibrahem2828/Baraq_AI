from uuid import uuid4

import pytest

from app.core.errors import ConflictError
from app.core.idempotency import build_idempotency_scope, stable_hash
from app.models.ai_job import AIJob
from app.schemas.jobs import JobCreateRequest, ModelPolicy, TraceContext
from app.services.job_service import JobService


def test_stable_hash_is_order_independent() -> None:
    assert stable_hash({"a": 1, "b": 2}) == stable_hash({"b": 2, "a": 1})


def test_idempotency_is_scoped_by_user_and_client_job_id() -> None:
    first = build_idempotency_scope(user_id="1", client_job_id="request-123")
    second = build_idempotency_scope(user_id="2", client_job_id="request-123")
    assert first != second


def test_same_client_job_id_with_different_payload_is_a_conflict() -> None:
    existing = AIJob(input_hash="first")
    with pytest.raises(ConflictError) as error:
        JobService._existing_idempotency_result(existing, "different")
    assert error.value.code == "idempotency_conflict"


def test_existing_job_rejects_changed_signed_source_snapshot() -> None:
    existing = AIJob(
        input_hash="same", project_id="p", source_ids=["1"], source_versions={"1": "a" * 64}
    )
    request = JobCreateRequest(
        client_job_id="id",
        task_type="fahes_generate_quiz",
        project_id="p",
        source_ids=["1"],
        source_versions={"1": "b" * 64},
        input={},
        model_policy=ModelPolicy(tier="balanced", allow_fallback=True),
        trace=TraceContext(request_id=uuid4()),
    )
    with pytest.raises(ConflictError) as error:
        JobService._existing_idempotency_result(existing, "same", request)
    assert error.value.code == "idempotency_conflict"
