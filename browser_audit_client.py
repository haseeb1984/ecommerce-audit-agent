"""Authenticated client for the separately deployed Playwright audit service."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import uuid
from urllib.parse import urlsplit, urlunsplit

import httpx


class BrowserAuditUnavailable(RuntimeError):
    pass


MAX_BROWSER_RESPONSE_BYTES = 3_000_000


def browser_audit_configured() -> bool:
    """Return whether the isolated browser service has a valid HTTPS origin and strong shared secret."""
    secret = os.getenv("BROWSER_AUDIT_SHARED_SECRET", "").strip()
    if len(secret.encode("utf-8")) < 32:
        return False
    try:
        _browser_service_base_url(os.getenv("BROWSER_AUDIT_SERVICE_URL", ""))
    except BrowserAuditUnavailable:
        return False
    return True


async def _read_bounded_response_body(response: httpx.Response) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        if not content_length.isdecimal():
            raise BrowserAuditUnavailable("Browser service returned an invalid response size")
        if int(content_length) > MAX_BROWSER_RESPONSE_BYTES:
            raise BrowserAuditUnavailable("Browser service response exceeded the size limit")

    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
        if len(body) + len(chunk) > MAX_BROWSER_RESPONSE_BYTES:
            raise BrowserAuditUnavailable("Browser service response exceeded the size limit")
        body.extend(chunk)
    return bytes(body)


def _browser_service_base_url(value: str) -> str:
    """Accept only an HTTPS origin; endpoint paths and URL modifiers are not configuration."""
    candidate = value.strip()
    if not candidate:
        raise BrowserAuditUnavailable("Isolated browser service is not configured")
    try:
        parsed = urlsplit(candidate)
        valid = (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and parsed.path in ("", "/")
            and not parsed.query
            and not parsed.fragment
            and (parsed.port is None or 1 <= parsed.port <= 65535)
            and not parsed.netloc.endswith(":")
            and not any(character.isspace() for character in candidate)
            and "?" not in candidate
            and "#" not in candidate
            and "\\" not in candidate
        )
    except ValueError:
        valid = False
    if not valid:
        raise BrowserAuditUnavailable(
            "Browser service URL must be an HTTPS origin without credentials, path, query, or fragment"
        )
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


async def run_browser_audit(
    target_url: str,
    *,
    timeout_seconds: float = 70.0,
    capture_issue_screenshots: bool = True,
) -> dict:
    configured_url = os.getenv("BROWSER_AUDIT_SERVICE_URL", "")
    secret = os.getenv("BROWSER_AUDIT_SHARED_SECRET", "")
    if len(secret) < 32:
        raise BrowserAuditUnavailable("Isolated browser service is not configured")
    service_url = _browser_service_base_url(configured_url)
    payload = {
        "target_url": target_url,
        "request_id": uuid.uuid4().hex,
        "capture_issue_screenshots": capture_issue_screenshots,
    }
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=5.0), follow_redirects=False) as client:
            async with client.stream(
                "POST",
                f"{service_url}/v1/audit",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Audit-Timestamp": timestamp,
                    "X-Audit-Signature": f"sha256={signature}",
                },
            ) as response:
                if response.status_code in (401, 403, 409, 422):
                    raise BrowserAuditUnavailable(
                        f"Browser service rejected the audit request (HTTP {response.status_code})"
                    )
                response.raise_for_status()
                response_body = await _read_bounded_response_body(response)
        data = json.loads(response_body)
        if not isinstance(data, dict):
            raise BrowserAuditUnavailable("Browser service returned an invalid audit result")
        if data.get("request_id") != payload["request_id"]:
            raise BrowserAuditUnavailable("Browser service response did not match the request")
        if not isinstance(data.get("findings"), list) or not isinstance(data.get("check_outcomes"), list):
            raise BrowserAuditUnavailable("Browser service returned an invalid audit result")
        if "summary" in data and not isinstance(data["summary"], dict):
            raise BrowserAuditUnavailable("Browser service returned an invalid audit result")
        return data
    except BrowserAuditUnavailable:
        raise
    except (httpx.HTTPError, ValueError, TypeError):
        raise BrowserAuditUnavailable("Isolated browser audit service request failed") from None
