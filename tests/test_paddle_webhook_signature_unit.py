import hashlib
import hmac
import json
import time

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import main


def _request_with_signature(body: bytes, timestamp: int, digest: str) -> Request:
    headers = [
        (b"content-type", b"application/json"),
        (b"paddle-signature", f"ts={timestamp};h1={digest}".encode()),
        (b"content-length", str(len(body)).encode()),
    ]

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({
        "type": "http",
        "method": "POST",
        "path": "/api/v1/billing/paddle-webhook",
        "headers": headers,
    }, receive)


@pytest.mark.asyncio
async def test_paddle_webhook_validates_raw_body_signature_without_database_access(monkeypatch):
    secret = "unit-test-webhook-secret"
    timestamp = int(time.time())
    body = json.dumps({
        "event_id": "evt_unit_signature",
        "event_type": "unsupported.test_event",
        "occurred_at": "2026-12-18T00:00:00Z",
        "data": {},
    }, separators=(",", ":")).encode()
    digest = hmac.new(
        secret.encode(),
        str(timestamp).encode() + b":" + body,
        hashlib.sha256,
    ).hexdigest()
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", secret)

    result = await main.paddle_webhook(
        _request_with_signature(body, timestamp, digest),
        db=object(),
    )

    assert result == {"status": "ignored", "event_id": "evt_unit_signature"}


@pytest.mark.asyncio
async def test_paddle_webhook_rejects_bad_signature_before_database_access(monkeypatch):
    secret = "unit-test-webhook-secret"
    timestamp = int(time.time())
    body = b'{"event_id":"evt_bad_sig","event_type":"unsupported.test_event","data":{}}'
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", secret)

    with pytest.raises(HTTPException) as exc:
        await main.paddle_webhook(
            _request_with_signature(body, timestamp, "0" * 64),
            db=object(),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid Paddle signature."
