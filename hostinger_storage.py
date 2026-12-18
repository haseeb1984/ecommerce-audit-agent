"""Authenticated client for the Hostinger Shared Hosting PHP storage bridge.

The bridge URL and HMAC secret are deployment configuration. Storage keys are
opaque random identifiers and are sent in signed headers, never URL paths.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


_REPORT_KEY_RE = re.compile(r"^reports/[a-f0-9]{64}\.pdf$")
_LOGO_KEY_RE = re.compile(r"^logos/[a-f0-9]{64}\.(?:png|jpg|webp)$")
_SCAN_EVIDENCE_KEY_RE = re.compile(r"^scan-evidence/[a-f0-9]{64}\.jpg$")
_ALLOWED_UPLOADS = {
    "report": ("application/pdf", ".pdf", 25 * 1024 * 1024),
    "logo_png": ("image/png", ".png", 5 * 1024 * 1024),
    "logo_jpeg": ("image/jpeg", ".jpg", 5 * 1024 * 1024),
    "logo_webp": ("image/webp", ".webp", 5 * 1024 * 1024),
    "scan_evidence": ("image/jpeg", ".jpg", 256_000),
}


class HostingerStorageError(RuntimeError):
    """Storage bridge request failed or returned an invalid response."""


class _NoRedirectHandler(HTTPRedirectHandler):
    """Never forward signed storage headers or upload bytes to a redirect target."""

    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def _read_limited_response(response, limit: int) -> bytes:
    """Read at most limit+1 bytes, rejecting oversized or misleading responses."""
    declared_length = response.headers.get("Content-Length")
    if declared_length and declared_length.isdigit() and int(declared_length) > limit:
        raise HostingerStorageError("Hostinger storage response exceeds the allowed size.")
    payload = response.read(limit + 1)
    if len(payload) > limit:
        raise HostingerStorageError("Hostinger storage response exceeds the allowed size.")
    return payload


@dataclass(frozen=True)
class StorageReceipt:
    storage_key: str
    sha256: str
    byte_size: int
    mime_type: str


def storage_configured() -> bool:
    """Return whether both deployment settings are present; never logs their values."""
    return bool(os.getenv("HOSTINGER_STORAGE_BASE_URL", "").strip()
                and os.getenv("HOSTINGER_STORAGE_HMAC_SECRET", ""))


def storage_configuration_valid() -> bool:
    """Return whether the private storage bridge settings pass URL and secret validation."""
    try:
        _storage_config()
    except (HostingerStorageError, ValueError):
        return False
    return True


def _storage_config() -> tuple[str, bytes]:
    base_url = os.getenv("HOSTINGER_STORAGE_BASE_URL", "").strip().rstrip("/")
    secret = os.getenv("HOSTINGER_STORAGE_HMAC_SECRET", "")
    parsed = urlsplit(base_url)
    try:
        valid_port = parsed.port is None or 1 <= parsed.port <= 65535
    except ValueError:
        valid_port = False
    if (parsed.scheme != "https" or not parsed.hostname or not valid_port
            or parsed.path.rstrip("/") != "/eaa-storage/api/index.php"
            or parsed.username or parsed.password):
        raise HostingerStorageError(
            "HOSTINGER_STORAGE_BASE_URL must target the HTTPS /eaa-storage/api/index.php bridge."
        )
    if parsed.query or parsed.fragment:
        raise HostingerStorageError("HOSTINGER_STORAGE_BASE_URL cannot contain a query or fragment.")
    if len(secret.encode("utf-8")) < 32:
        raise HostingerStorageError("HOSTINGER_STORAGE_HMAC_SECRET must contain at least 32 bytes.")
    return base_url, secret.encode("utf-8")


def _validate_key(storage_key: str) -> None:
    if not (
        _REPORT_KEY_RE.fullmatch(storage_key)
        or _LOGO_KEY_RE.fullmatch(storage_key)
        or _SCAN_EVIDENCE_KEY_RE.fullmatch(storage_key)
    ):
        raise HostingerStorageError("Invalid storage key.")


def _canonical_request(timestamp: str, nonce: str, operation: str,
                       storage_key: str, mime_type: str, body: bytes) -> bytes:
    body_hash = hashlib.sha256(body).hexdigest()
    return "\n".join((
        "POST", timestamp, nonce, operation, storage_key, mime_type, body_hash
    )).encode("utf-8")


def _response_limit(operation: str, storage_key: str) -> int:
    """Allow large bodies only for downloads; mutation responses are small JSON receipts."""
    if operation != "download":
        return 64 * 1024
    if _REPORT_KEY_RE.fullmatch(storage_key):
        return 25 * 1024 * 1024
    if _SCAN_EVIDENCE_KEY_RE.fullmatch(storage_key):
        return 256_000
    return 5 * 1024 * 1024


def _request(operation: str, storage_key: str, body: bytes = b"",
             mime_type: str = "application/octet-stream") -> bytes:
    base_url, secret = _storage_config()
    _validate_key(storage_key)
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(24)
    signature = hmac.new(
        secret,
        _canonical_request(timestamp, nonce, operation, storage_key, mime_type, body),
        hashlib.sha256,
    ).hexdigest()
    request = Request(
        base_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": mime_type,
            "Accept": "application/json, application/octet-stream",
            "X-EAA-Timestamp": timestamp,
            "X-EAA-Nonce": nonce,
            "X-EAA-Operation": operation,
            "X-EAA-Storage-Key": storage_key,
            "X-EAA-Mime": mime_type,
            "X-EAA-Signature": signature,
        },
    )
    response_limit = _response_limit(operation, storage_key)
    try:
        opener = build_opener(_NoRedirectHandler)
        with opener.open(request, timeout=30) as response:
            return _read_limited_response(response, response_limit)
    except HTTPError as exc:
        # Do not include response URLs, headers, or request credentials in logs.
        detail = "storage bridge rejected the request"
        try:
            payload = json.loads(exc.read(4096).decode("utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("error"), str):
                detail = payload["error"][:160]
        except Exception:
            pass
        raise HostingerStorageError(f"Hostinger storage {operation} failed: {detail}") from None
    except (URLError, TimeoutError, OSError):
        raise HostingerStorageError(f"Hostinger storage {operation} is unavailable.") from None


def upload_report(pdf_bytes: bytes) -> StorageReceipt:
    return _upload("report", pdf_bytes)


def upload_logo(image_bytes: bytes, mime_type: str) -> StorageReceipt:
    kind_by_mime = {
        "image/png": "logo_png",
        "image/jpeg": "logo_jpeg",
        "image/webp": "logo_webp",
    }
    kind = kind_by_mime.get(mime_type)
    if not kind:
        raise HostingerStorageError("Logo must be PNG, JPEG, or WebP.")
    return _upload(kind, image_bytes)


def upload_scan_evidence(image_bytes: bytes, evidence_id: str) -> StorageReceipt:
    """Idempotently upload one bounded JPEG under its durable evidence-row ID."""
    if not re.fullmatch(r"[a-f0-9]{64}", evidence_id):
        raise HostingerStorageError("Invalid scan evidence identifier.")
    if not isinstance(image_bytes, bytes) or not image_bytes.startswith(b"\xff\xd8\xff"):
        raise HostingerStorageError("Scan evidence payload is not a valid JPEG.")
    return _upload(
        "scan_evidence",
        image_bytes,
        storage_key=f"scan-evidence/{evidence_id}.jpg",
    )


def _upload(kind: str, content: bytes, *, storage_key: str | None = None) -> StorageReceipt:
    config = _ALLOWED_UPLOADS.get(kind)
    if config is None:
        raise HostingerStorageError("Unsupported upload type.")
    mime_type, extension, max_size = config
    if not isinstance(content, bytes) or not content or len(content) > max_size:
        raise HostingerStorageError("Upload is empty or exceeds the allowed size.")
    if kind == "report" and not content.startswith(b"%PDF-"):
        raise HostingerStorageError("Report payload is not a PDF.")
    if kind == "logo_png" and not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HostingerStorageError("Logo payload is not a valid PNG.")
    if kind == "logo_jpeg" and not content.startswith(b"\xff\xd8\xff"):
        raise HostingerStorageError("Logo payload is not a valid JPEG.")
    if kind == "logo_webp" and not (content.startswith(b"RIFF") and content[8:12] == b"WEBP"):
        raise HostingerStorageError("Logo payload is not a valid WebP image.")
    if storage_key is None:
        folder = "reports" if kind == "report" else "logos"
        storage_key = f"{folder}/{secrets.token_hex(32)}{extension}"
    else:
        _validate_key(storage_key)
        expected_prefix = "scan-evidence/" if kind == "scan_evidence" else None
        if expected_prefix is None or not storage_key.startswith(expected_prefix):
            raise HostingerStorageError("Invalid deterministic storage key.")
    try:
        response = _request("upload", storage_key, content, mime_type)
    except HostingerStorageError:
        if kind == "scan_evidence":
            # The evidence row is persisted before I/O, so ambiguous uploads are
            # retried idempotently and otherwise removed by durable retention cleanup.
            raise
        # The bridge may have committed the object before a network failure. A
        # second idempotent request prevents an ambiguous upload from leaking files.
        try:
            _request("delete", storage_key)
        except HostingerStorageError:
            pass
        raise

    try:
        payload = json.loads(response.decode("utf-8"))
        expected_hash = hashlib.sha256(content).hexdigest()
        if (payload.get("storage_key") != storage_key
                or payload.get("sha256") != expected_hash
                or int(payload.get("byte_size", -1)) != len(content)):
            raise ValueError("receipt mismatch")
    except Exception:
        # The object key is ours even when the response is malformed; clean it up.
        try:
            _request("delete", storage_key)
        except HostingerStorageError:
            pass
        raise HostingerStorageError("Hostinger storage returned an invalid upload receipt.") from None
    return StorageReceipt(storage_key, expected_hash, len(content), mime_type)


def download_file(storage_key: str, expected_sha256: str | None = None) -> bytes:
    content = _request("download", storage_key)
    if expected_sha256:
        actual = hashlib.sha256(content).hexdigest()
        if not hmac.compare_digest(actual, expected_sha256):
            raise HostingerStorageError("Stored file integrity check failed.")
    return content


def delete_file(storage_key: str) -> None:
    response = _request("delete", storage_key)
    try:
        payload = json.loads(response.decode("utf-8"))
        if payload.get("deleted") is not True:
            raise ValueError("delete not confirmed")
    except Exception:
        raise HostingerStorageError("Hostinger storage did not confirm file deletion.") from None
