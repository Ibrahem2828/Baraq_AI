"""The 413 body the size gate sends.

This path had no coverage, and the payload is produced by a serializer that
was swapped for the standard library's when ``orjson`` was dropped. The bytes
are asserted exactly, so a future change to the error shape has to be
deliberate rather than silent.
"""

from __future__ import annotations

import json

from starlette.types import Message

from app.core.body_limit import MaxRequestBodyMiddleware


async def test_reject_sends_a_413_with_the_documented_json_body() -> None:
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    await MaxRequestBodyMiddleware._reject(send)

    start, body = sent
    assert start["type"] == "http.response.start"
    assert start["status"] == 413
    assert (b"content-type", b"application/json") in start["headers"]

    assert body["type"] == "http.response.body"
    # Compact separators, exactly as the previous serializer emitted.
    assert body["body"] == (
        b'{"success":false,"error":{"code":"payload_too_large",'
        b'"message":"Request body exceeds the configured size limit",'
        b'"details":null,"request_id":null}}'
    )
    assert json.loads(body["body"])["error"]["code"] == "payload_too_large"
