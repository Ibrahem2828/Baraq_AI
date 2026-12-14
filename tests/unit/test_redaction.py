"""Exceptions must not leak statement parameters or credentials into logs or
the database, and a client-supplied X-Request-ID must not be echoed blindly."""

from __future__ import annotations

import logging
import sys
import uuid

import pytest
import structlog
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.errors import ProviderError, ValidationFailure
from app.core.redaction import (
    MAX_ERROR_CHARS,
    RedactingLogFilter,
    redact_text,
    safe_request_id,
    safe_traceback,
    sanitize_exception,
    structlog_exc_processor,
)
from app.core.sentry import scrub_event

SECRET_TEXT = "the student's private essay about photosynthesis"


def _db_error() -> IntegrityError:
    return IntegrityError(
        "INSERT INTO ai_source_chunks (text) VALUES ($1)",
        {"text": SECRET_TEXT},
        Exception(f"duplicate key violates unique constraint DETAIL: Key (text)=({SECRET_TEXT})"),
    )


# ------------------------------------------------------------ sanitizer


def test_a_sqlalchemy_error_keeps_only_its_class_and_a_generic_message() -> None:
    error = _db_error()
    assert SECRET_TEXT in str(error), "precondition: the raw message does leak"

    text = sanitize_exception(error)

    assert SECRET_TEXT not in text
    assert "INSERT" not in text
    assert text.startswith("IntegrityError")
    assert "withheld" in text


def test_operational_errors_are_covered_too() -> None:
    error = OperationalError("SELECT secret", {"p": SECRET_TEXT}, ConnectionRefusedError("x"))
    text = sanitize_exception(error)
    assert SECRET_TEXT not in text and "SELECT" not in text
    assert "ConnectionRefusedError" in text  # the driver exception *class* is useful


def test_pydantic_validation_errors_do_not_echo_input_values() -> None:
    class Model(BaseModel):
        count: int

    with pytest.raises(ValidationError) as caught:
        Model(count=SECRET_TEXT)
    assert SECRET_TEXT in str(caught.value)
    assert SECRET_TEXT not in sanitize_exception(caught.value)


def test_other_exceptions_keep_a_truncated_message() -> None:
    text = sanitize_exception(RuntimeError("x" * 5000))
    assert text.startswith("RuntimeError: xxx")
    assert len(text) == MAX_ERROR_CHARS


def test_app_errors_keep_their_stable_message_and_class() -> None:
    assert sanitize_exception(ValidationFailure("Unable to read PDF", code="pdf_read_failed")) == (
        "ValidationFailure: Unable to read PDF"
    )
    assert sanitize_exception(ProviderError("upstream 502")) == "ProviderError: upstream 502"


@pytest.mark.parametrize(
    "secret",
    [
        "Bearer abcdefghijklmnop1234567890",
        # Assembled at runtime so scripts/validate_package.py, which fails the
        # build on any key-shaped string in the source tree, stays strict.
        "sk-" + "proj-AbCdEfGhIjKlMnOpQrStUv123456",
        "AIzaSyA1234567890abcdefghijklmnopqrstu",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcdefghijk",
    ],
)
def test_credential_shaped_strings_are_stripped(secret: str) -> None:
    text = sanitize_exception(RuntimeError(f"upstream rejected {secret} for request"))
    assert secret not in text
    assert "upstream rejected" in text


def test_key_value_credentials_and_url_passwords_are_stripped() -> None:
    text = redact_text(
        'api_key="hunter2hunter2" password=swordfish1 url=redis://user:p4ssw0rd@redis:6379/0'
    )
    assert "hunter2hunter2" not in text
    assert "swordfish1" not in text
    assert "p4ssw0rd" not in text


def test_sql_and_parameter_fragments_in_a_plain_exception_are_stripped() -> None:
    wrapped = RuntimeError(
        f"boom [SQL: INSERT INTO t VALUES ($1)] [parameters: ('{SECRET_TEXT}',)]"
    )
    text = sanitize_exception(wrapped)
    assert SECRET_TEXT not in text
    assert "INSERT" not in text


def test_a_broken_dunder_str_does_not_break_error_handling() -> None:
    class Broken(Exception):
        def __str__(self) -> str:
            raise RuntimeError("nope")

    assert sanitize_exception(Broken()) == "Broken"


# ------------------------------------------------------------ tracebacks


def test_safe_traceback_keeps_frames_and_withholds_the_database_message() -> None:
    try:
        try:
            raise _db_error()
        except IntegrityError as inner:
            raise RuntimeError("job failed") from inner
    except RuntimeError as outer:
        rendered = safe_traceback(outer)
    assert "test_safe_traceback_keeps_frames" in rendered
    assert "RuntimeError: job failed" in rendered
    assert "IntegrityError" in rendered
    assert SECRET_TEXT not in rendered and "INSERT" not in rendered


def test_structlog_processor_replaces_exc_info_with_a_sanitized_traceback() -> None:
    try:
        raise _db_error()
    except IntegrityError:
        event = structlog_exc_processor(None, "error", {"event": "x", "exc_info": sys.exc_info()})
    assert "exc_info" not in event
    assert "IntegrityError" in event["exception"]
    assert SECRET_TEXT not in event["exception"]


def test_structlog_processor_handles_exc_info_true_and_absence() -> None:
    assert structlog_exc_processor(None, "info", {"event": "x"}) == {"event": "x"}
    try:
        message = "token=" + "abcdefgh12345678 " + SECRET_TEXT
        raise ValueError(message)
    except ValueError:
        event = structlog_exc_processor(
            None, "error", {"event": "x", "exc_info": True}
        )
    assert "abcdefgh12345678" not in event["exception"]


def test_the_configured_logger_emits_a_sanitized_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import app.core.logging as app_logging

    app_logging.configure_logging()
    try:
        raise _db_error()
    except IntegrityError:
        app_logging.get_logger("t").exception("ai_job_failed", job_id="j1")
    out = caplog.text
    structlog.reset_defaults()
    app_logging.configure_logging()
    assert "ai_job_failed" in out
    assert "IntegrityError" in out
    assert SECRET_TEXT not in out


def test_stdlib_filter_sanitizes_celery_style_failure_records() -> None:
    try:
        raise _db_error()
    except IntegrityError:
        exc_info = sys.exc_info()
    record = logging.LogRecord(
        "celery.app.trace",
        logging.ERROR,
        __file__,
        1,
        "Task %(name)s[%(id)s] raised unexpected: %(exc)s",
        {"name": "process_ai_job", "id": "1", "exc": f"[SQL: x] [parameters: ('{SECRET_TEXT}',)]"},
        exc_info,
    )
    assert RedactingLogFilter().filter(record) is True
    rendered = logging.Formatter("%(message)s").format(record)
    assert SECRET_TEXT not in rendered
    assert "process_ai_job" in rendered


# ------------------------------------------------------------ sentry


def test_sentry_event_messages_are_scrubbed() -> None:
    event = {
        "exception": {
            "values": [
                {"type": "IntegrityError", "module": "sqlalchemy.exc", "value": str(_db_error())},
                {
                    "type": "RuntimeError",
                    "module": "builtins",
                    "value": "bad Bearer abcdefghijklmnop12",
                },
            ]
        },
        "logentry": {"message": "failed password=hunter2hunter2", "params": [SECRET_TEXT]},
    }
    scrubbed = scrub_event(event)
    db, other = scrubbed["exception"]["values"]
    assert db["value"] == "details withheld"
    assert "abcdefghijklmnop12" not in other["value"]
    assert "hunter2hunter2" not in scrubbed["logentry"]["message"]
    assert "params" not in scrubbed["logentry"]


# ------------------------------------------------------------ request ids


@pytest.mark.parametrize("value", ["abc123", "req_1.2-3", "A" * 64, str(uuid.uuid4())])
def test_well_formed_request_ids_are_kept(value: str) -> None:
    assert safe_request_id(value) == value


@pytest.mark.parametrize(
    "value",
    ["", None, "has space", "a" * 65, "line\nbreak", "tab\t", "<script>", "../etc", "été", "id\n"],
)
def test_malformed_request_ids_are_replaced_with_a_uuid(value: str | None) -> None:
    result = safe_request_id(value)
    assert result != value
    uuid.UUID(result)


def test_the_http_layer_never_reflects_a_malformed_request_id() -> None:
    from app.main import app

    with TestClient(app, base_url="http://localhost") as client:
        good = client.get("/metrics", headers={"X-Request-ID": "trace-42.a_b"})
        bad = client.get("/metrics", headers={"X-Request-ID": "bad id with spaces <x>"})
        long = client.get("/metrics", headers={"X-Request-ID": "z" * 200})
        absent = client.get("/metrics")
    assert good.headers["X-Request-ID"] == "trace-42.a_b"
    for response in (bad, long, absent):
        uuid.UUID(response.headers["X-Request-ID"])
    assert bad.headers["X-Request-ID"] != "bad id with spaces <x>"


def test_the_unhandled_error_handler_logs_and_returns_only_sanitized_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.main import app

    async def boom() -> None:
        raise _db_error()

    route_count = len(app.router.routes)
    app.add_api_route("/__redaction_test_boom", boom, methods=["GET"])
    try:
        with (
            caplog.at_level(logging.ERROR),
            TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as c,
        ):
            response = c.get("/__redaction_test_boom", headers={"X-Request-ID": "bad id!"})
    finally:
        del app.router.routes[route_count:]

    assert response.status_code == 500
    body = response.json()
    assert SECRET_TEXT not in response.text
    uuid.UUID(body["error"]["request_id"])
    # Read from the real log output (structlog loggers are cached per process,
    # so structlog.testing.capture_logs is unreliable inside a full test run).
    assert "unhandled_error" in caplog.text
    assert SECRET_TEXT not in caplog.text
    assert "IntegrityError" in caplog.text
