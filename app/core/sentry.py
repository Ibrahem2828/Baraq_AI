"""Sentry configuration that cannot carry private study content.

Prompts, source text and model output live in local variables and request
bodies, so neither is ever attached to an event: frames are sent without their
variables and request payloads are dropped before the event leaves the process.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.core.redaction import _OPAQUE_MODULE_PREFIXES, MAX_ERROR_CHARS, redact_text

_OPAQUE_MODULES = frozenset(_OPAQUE_MODULE_PREFIXES)
_REDACTED = "[redacted]"
_REQUEST_FIELDS_DROPPED = ("data", "cookies", "query_string")


def scrub_event(event: dict[str, Any], hint: dict[str, Any] | None = None) -> dict[str, Any]:
    request = event.get("request")
    if isinstance(request, dict):
        for field in _REQUEST_FIELDS_DROPPED:
            if field in request:
                request[field] = _REDACTED
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = {
                name: (_REDACTED if name.lower() in _SENSITIVE_HEADERS else value)
                for name, value in headers.items()
            }
    for exception in (event.get("exception") or {}).get("values") or []:
        for frame in (exception.get("stacktrace") or {}).get("frames") or []:
            frame.pop("vars", None)
        # The exception *message* is the other leak: SQLAlchemy/pydantic
        # messages embed bound parameters and input values.
        value = exception.get("value")
        if isinstance(value, str):
            module = str(exception.get("module") or "").split(".", 1)[0]
            exception["value"] = (
                "details withheld"
                if module in _OPAQUE_MODULES
                else redact_text(value)[:MAX_ERROR_CHARS]
            )
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        for field in ("message", "formatted"):
            if isinstance(logentry.get(field), str):
                logentry[field] = redact_text(logentry[field])[:MAX_ERROR_CHARS]
        logentry.pop("params", None)
    if isinstance(event.get("message"), str):
        event["message"] = redact_text(event["message"])[:MAX_ERROR_CHARS]
    for crumb in (event.get("breadcrumbs") or {}).get("values") or []:
        if isinstance(crumb, dict) and crumb.get("data"):
            crumb["data"] = _REDACTED
    return event


_SENSITIVE_HEADERS = frozenset(
    {"authorization", "cookie", "x-signature", "x-baraq-signature", "x-content-sha256"}
)

SENTRY_OPTIONS: dict[str, Any] = {
    "send_default_pii": False,
    "include_local_variables": False,
    "max_request_body_size": "never",
    "before_send": scrub_event,
}


def init_sentry(
    *,
    dsn: str | None,
    environment: str,
    release: str,
    integrations: Sequence[Any] = (),
    traces_sample_rate: float = 0.1,
) -> bool:
    """Initialise the Sentry SDK with the content-scrubbing options.

    Shared by the API process (app/main.py) and the Celery worker children
    (app/workers/celery_app.py) so both report with the same scrubber. A
    no-op returning False when no DSN is configured.
    """
    if not dsn:
        return False
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=release,
        integrations=list(integrations),
        traces_sample_rate=traces_sample_rate,
        **SENTRY_OPTIONS,
    )
    return True
