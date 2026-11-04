"""Redaction for anything an exception can leak into logs or the database.

``str(exc)`` is not safe to persist or log in this service: a SQLAlchemy error
embeds the failing statement *and its bound parameters* (which are learner
content -- source chunks, prompts, results), a pydantic ``ValidationError``
embeds ``input_value=...`` and provider SDK errors can echo request/response
bodies or credentials. Every place that turns an exception into text for a
log line, ``error_message`` or ``extraction_error`` goes through here.

Also validates the client-supplied ``X-Request-ID`` before it is reflected in
a response header or written to a log.
"""

from __future__ import annotations

import logging
import re
import traceback
import uuid
from collections.abc import MutableMapping
from typing import Any

MAX_ERROR_CHARS = 500
_REDACTED = "[redacted]"

# Exception types whose message is never safe: they carry SQL parameters,
# row data or raw input values. Matched by module prefix on any class in the
# MRO so driver-specific subclasses (asyncpg.*, psycopg.*) are covered
# without importing the drivers.
_OPAQUE_MODULE_PREFIXES = (
    "sqlalchemy",
    "asyncpg",
    "psycopg",
    "psycopg2",
    "pydantic",
    "pydantic_core",
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization: Bearer xxx / Basic xxx (also bare "Bearer xxx").
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + _REDACTED),
    # OpenAI-style keys (sk-..., sk-proj-...), Google API keys, Slack/GitHub tokens.
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), _REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), _REDACTED),
    (re.compile(r"\b(?:ghp|gho|ghs|xox[abprs])[-_][A-Za-z0-9-]{16,}"), _REDACTED),
    # JWTs.
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"), _REDACTED),
    # key=value / "key": "value" for credential-looking names.
    (
        re.compile(
            r"(?i)(['\"]?(?:api[_-]?key|secret|token|password|passwd|signature|"
            r"authorization|x-baraq-[a-z-]+)['\"]?\s*[:=]\s*)(['\"]?)[^\s'\",;&}]{4,}\2"
        ),
        r"\1" + _REDACTED,
    ),
    # Credentials embedded in URLs (scheme://user:pass@host).
    (re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"), _REDACTED),
    # SQLAlchemy/psycopg message fragments that carry data, in case the
    # exception arrives wrapped in something that is not a SQLAlchemyError.
    # Everything from the marker to the end is statement text / parameters.
    (re.compile(r"(?is)\[SQL:.*"), "[SQL: " + _REDACTED + "]"),
    (re.compile(r"(?is)\[parameters:.*"), "[parameters: " + _REDACTED + "]"),
    (re.compile(r"(?i)\bDETAIL:.*"), "DETAIL: " + _REDACTED),
    (
        re.compile(r"(?i)input_value=.*?(?=,\s*input_type=|\s*\[type=|$)"),
        "input_value=" + _REDACTED,
    ),
)


def redact_text(text: str) -> str:
    """Strip credential-looking and SQL-parameter content from free text."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _is_opaque(exc: BaseException) -> bool:
    for cls in type(exc).__mro__:
        module = cls.__module__ or ""
        if module.split(".", 1)[0] in _OPAQUE_MODULE_PREFIXES:
            return True
    return False


def sanitize_exception(exc: BaseException, *, max_chars: int = MAX_ERROR_CHARS) -> str:
    """A short, secret-free description of ``exc`` safe for logs and DB columns.

    Database and validation-library errors reduce to their class name and a
    generic message (their text is the leak). Everything else keeps its
    message, scrubbed for credentials and truncated.
    """
    name = type(exc).__name__
    if _is_opaque(exc):
        if _is_sqlalchemy(exc):
            orig = getattr(exc, "orig", None)
            inner = f" ({type(orig).__name__})" if orig is not None else ""
            return f"{name}{inner}: database error (details withheld)"[:max_chars]
        return f"{name}: input validation or driver error (details withheld)"[:max_chars]
    try:
        message = str(exc)
    except Exception:  # a broken __str__ must never break error handling
        message = ""
    message = redact_text(message).strip()
    text = f"{name}: {message}" if message else name
    return text[:max_chars]


def _is_sqlalchemy(exc: BaseException) -> bool:
    return any((cls.__module__ or "").startswith("sqlalchemy") for cls in type(exc).__mro__)


def safe_traceback(exc: BaseException, *, max_chars: int = 8000) -> str:
    """Frames for the whole exception chain, with every message sanitized."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < 5:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    parts: list[str] = []
    for item in reversed(chain):
        frames = "".join(traceback.format_list(traceback.extract_tb(item.__traceback__)))
        parts.append(
            "Traceback (most recent call last):\n"
            + frames
            + sanitize_exception(item, max_chars=MAX_ERROR_CHARS)
        )
    return "\n\nThe above exception was the cause of or occurred during:\n\n".join(parts)[
        :max_chars
    ]


def structlog_exc_processor(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Drop-in replacement for ``structlog.processors.format_exc_info`` that
    renders a sanitized traceback instead of the raw one."""
    exc_info = event_dict.pop("exc_info", None)
    if not exc_info:
        return event_dict
    if exc_info is True:
        import sys

        exc_info = sys.exc_info()
    if isinstance(exc_info, BaseException):
        exc: BaseException | None = exc_info
    elif isinstance(exc_info, tuple) and len(exc_info) == 3:
        exc = exc_info[1]
    else:
        exc = None
    if exc is not None:
        event_dict["exception"] = safe_traceback(exc)
    return event_dict


class RedactingLogFilter(logging.Filter):
    """stdlib logging filter: sanitize ``exc_info`` and free-text arguments.

    Attached to the libraries that log exceptions on our behalf (Celery's
    task-failure logger), which would otherwise print the raw traceback with
    SQL parameters.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and record.exc_info[1] is not None:
            record.exc_text = safe_traceback(record.exc_info[1])
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact_text(record.exc_text)[:8000]
        if isinstance(record.args, dict):
            record.args = {
                key: redact_text(value)[:2000] if isinstance(value, str) else value
                for key, value in record.args.items()
            }
        elif isinstance(record.args, tuple):
            record.args = tuple(
                redact_text(value)[:2000] if isinstance(value, str) else value
                for value in record.args
            )
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        return True


_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def safe_request_id(value: str | None) -> str:
    """Return ``value`` if it is a well-formed request id, else a fresh UUID.

    The id is reflected in a response header and written to logs, so anything
    outside ``[A-Za-z0-9._-]{1,64}`` (control characters, spaces, long
    strings) is replaced rather than echoed.
    """
    if value is not None and _REQUEST_ID_RE.fullmatch(value):
        return value
    return str(uuid.uuid4())
