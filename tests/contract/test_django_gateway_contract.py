from __future__ import annotations

from pathlib import Path
from typing import Any

from app.core.endpoints import BACKEND_ENDPOINTS

ROOT = Path(__file__).resolve().parents[2]


def _source(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def test_django_gateway_routes_are_the_only_operational_job_routes() -> None:
    jobs = _source("app/api/v1/jobs.py")
    feedback = _source("app/api/v1/feedback.py")
    router = _source("app/api/router.py")
    main = _source("app/main.py")

    assert 'router = APIRouter(prefix="/jobs", tags=["Django Gateway Jobs"])' in jobs
    assert '@router.post("", response_model=APIEnvelope[JobAccepted]' in jobs
    assert '@router.get("/{job_id}", response_model=APIEnvelope[JobView])' in jobs
    assert '@router.post("/{job_id}/cancel", response_model=APIEnvelope[JobView])' in jobs
    assert 'router = APIRouter(prefix="/feedback", tags=["Django Gateway Feedback"])' in feedback
    assert "include_router(characters.router)" not in router
    assert "include_router(admin.router)" not in router
    # /metrics (Prometheus scrape endpoint, added for internal observability)
    # must stay a bare top-level route -- never mounted under the
    # Django-gateway's own public_api_prefix, and never wrapped with
    # DjangoService/HMAC auth (it isn't part of that contract at all). Its
    # safety instead comes from the AI service never being bound to the
    # public gateway (see Caddyfile/root compose.yaml -- no `ai.*` route
    # exists there); that boundary, not this test, is what must hold.
    assert '@app.get("/metrics"' in main
    assert '"/metrics"' not in router  # never part of the versioned api_router aggregation


def test_gateway_job_routes_require_django_service_signature() -> None:
    jobs = _source("app/api/v1/jobs.py")
    feedback = _source("app/api/v1/feedback.py")
    dependencies = _source("app/api/dependencies.py")

    assert "DjangoService" in jobs
    assert "DjangoService" in feedback
    assert "async def require_django_service(request: Request)" in dependencies
    assert "verify_and_consume_service_signature(" in dependencies
    assert "X-Baraq-Key-Id" not in dependencies  # header handling is centralized in security.py
    assert "HTTPBearer" not in dependencies
    assert "decode_access_token" not in dependencies


def test_django_internal_endpoint_contract_has_no_credit_or_materialize_calls() -> None:
    assert BACKEND_ENDPOINTS.source_manifest("source-1") == (
        "/api/internal/v1/ai/sources/source-1/manifest/"
    )
    assert BACKEND_ENDPOINTS.source_download("source-1") == (
        "/api/internal/v1/ai/sources/source-1/download/"
    )
    assert BACKEND_ENDPOINTS.collection_manifest("collection-1") == (
        "/api/internal/v1/ai/collections/collection-1/manifest/"
    )
    assert BACKEND_ENDPOINTS.learner_context("user-1") == (
        "/api/internal/v1/ai/users/user-1/context/"
    )
    assert BACKEND_ENDPOINTS.job_webhook == "/api/internal/v1/ai/webhooks/jobs/"
    assert not hasattr(BACKEND_ENDPOINTS, "credits_reserve")
    assert not hasattr(BACKEND_ENDPOINTS, "materialize")


def test_learner_context_carries_the_project_id_django_reports() -> None:
    """Khota asks for one project's metrics, so Django echoes `project_id`.

    The field was undeclared here while the model forbade extras, so the whole
    response was refused: every study-plan job failed with
    `provider_unavailable` from 2026-09-26 to 2026-12-23. Production payload,
    `project_id` included and null, exactly as Django sends it when the
    learner has no project.
    """

    from app.schemas.backend import LearnerContext

    payload: dict[str, Any] = {
        "user_id": "42",
        "project_id": None,
        "education_stage": "secondary",
        "grade_level": "12",
        "specialization": "scientific",
        "daily_study_minutes": 90,
        "selected_subjects": [],
        "exam_dates": {},
        "authoritative_metrics": {},
    }
    context = LearnerContext.model_validate(payload)
    assert context.project_id is None
    assert LearnerContext.model_validate({**payload, "project_id": "10"}).project_id == "10"


def test_a_field_django_adds_later_cannot_break_a_pipeline() -> None:
    """The reason the bug above lasted three months: an additive change on
    Django's side was a hard failure here. Unknown fields are now ignored on
    what Django answers, while what we accept from callers stays strict."""

    from app.schemas.backend import CollectionManifest, LearnerContext, SourceManifest
    from app.schemas.common import StrictModel

    assert LearnerContext.model_validate(
        {"user_id": "42", "a_field_django_adds_next_quarter": 1}
    ).user_id == "42"
    for model in (SourceManifest, CollectionManifest, LearnerContext):
        assert model.model_config["extra"] == "ignore"
        assert not issubclass(model, StrictModel)
