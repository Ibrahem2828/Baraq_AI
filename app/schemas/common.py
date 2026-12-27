from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)


class BackendResponseModel(BaseModel):
    """What Django answers us with. Unknown fields are ignored, not refused.

    These models mirror a sibling service's responses, and that service adds
    fields as it grows. Under ``extra="forbid"`` an additive, backward-
    compatible change on its side becomes a total outage on ours: when Django
    started reporting ``project_id`` in the learner context, every Khota job
    died in validation, the learner was told "provider unavailable", and it
    stayed broken from 2026-09-26 to 2026-12-23 because nothing here reads
    the field anyway.

    Strictness still belongs on what we *accept* from callers (StrictModel):
    there an unexpected key is a client bug worth refusing. Here it is only a
    field we have no use for yet.
    """

    model_config = ConfigDict(extra="ignore", populate_by_name=True, str_strip_whitespace=True)


class APIError(StrictModel):
    code: str
    message: str
    details: dict[str, Any] | None = None
    request_id: str | None = None


class APIEnvelope[T](StrictModel):
    success: bool = True
    data: T | None = None
    error: APIError | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


class Citation(StrictModel):
    evidence_id: uuid.UUID | None = None
    source_id: str
    content_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    chunk_id: uuid.UUID | None = None
    page_number: int | None = Field(default=None, ge=1)
    section_title: str | None = None
    excerpt: str = Field(min_length=1, max_length=1200)
    relevance_score: float | None = Field(default=None, ge=0, le=1)
    semantic_score: float | None = Field(default=None, ge=0, le=1)
    lexical_score: float | None = Field(default=None, ge=0, le=1)
    rerank_score: float | None = Field(default=None, ge=0, le=1)


class HealthStatus(StrictModel):
    service: str
    version: str
    status: str
    database: str | None = None
    redis: str | None = None
    migrations: str | None = None
    timestamp: datetime
