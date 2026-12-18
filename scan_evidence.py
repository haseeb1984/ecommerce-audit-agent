"""Validation and private rendering helpers for bulk-scan screenshot evidence."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlsplit

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from audit_checks import AuditCheckResult, AuditFinding, CheckOutcome
from hostinger_models import CustomerBranding, ScanEvidenceFile
from hostinger_storage import HostingerStorageError, delete_file, download_file
from report_generator import render_audit_pdf

logger = logging.getLogger("scan_evidence")

MAX_SCAN_EVIDENCE_BYTES = 256_000
MAX_SCAN_EVIDENCE_PER_AUDIT = 6
MAX_CAPTURE_DATA_URI_CHARS = 350_000
_CAPTURE_DATA_URI_RE = re.compile(r"^data:image/jpeg;base64,[A-Za-z0-9+/]*={0,2}$")
_CAPTURED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_EVIDENCE_ID_RE = re.compile(r"^[a-f0-9]{64}$")


def is_evidence_id(value: object) -> bool:
    return isinstance(value, str) and _EVIDENCE_ID_RE.fullmatch(value) is not None


@dataclass(frozen=True)
class ValidatedScreenshot:
    page_url: str
    image_bytes: bytes
    sha256: str
    captured_at: datetime
    finding_ids: tuple[str, ...]


def sanitize_scan_evidence_url(value: object, target_url: str) -> str | None:
    """Keep only credential-free public URLs on the audited host or its www alias."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    try:
        parts = urlsplit(value)
        target = urlsplit(target_url)
        if (
            parts.scheme.lower() not in {"http", "https"}
            or not parts.hostname
            or not target.hostname
            or parts.username is not None
            or parts.password is not None
        ):
            return None
        host = parts.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        target_host = target.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        allowed_hosts = {target_host}
        if target_host.startswith("www."):
            allowed_hosts.add(target_host[4:])
        else:
            allowed_hosts.add("www." + target_host)
        if host not in allowed_hosts:
            return None
        port = parts.port
        if port is not None and port != (80 if parts.scheme.lower() == "http" else 443):
            return None
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".test", ".invalid")):
            return None
        try:
            address = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            return None
        rendered_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        default_port = 80 if parts.scheme.lower() == "http" else 443
        netloc = f"{rendered_host}:{port}" if port and port != default_port else rendered_host
        return parts._replace(
            scheme=parts.scheme.lower(),
            netloc=netloc,
            query="",
            fragment="",
        ).geturl()
    except (UnicodeError, TypeError, ValueError):
        return None


def validate_issue_screenshots(
    raw_screenshots: object,
    target_url: str,
    findings: list[dict],
) -> list[ValidatedScreenshot]:
    """Validate bounded captures and retain only exact-page findings' evidence."""
    if not isinstance(raw_screenshots, dict):
        return []

    findings_by_url: dict[str, set[str]] = {}
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        safe_url = sanitize_scan_evidence_url(finding.get("source_url"), target_url)
        finding_id = finding.get("finding_id")
        if safe_url and isinstance(finding_id, str) and finding_id:
            findings_by_url.setdefault(safe_url, set()).add(finding_id[:128])

    validated: list[ValidatedScreenshot] = []
    for raw_url, capture in list(raw_screenshots.items())[:MAX_SCAN_EVIDENCE_PER_AUDIT]:
        safe_url = sanitize_scan_evidence_url(raw_url, target_url)
        finding_ids = findings_by_url.get(safe_url or "")
        if not safe_url or not finding_ids or not isinstance(capture, dict):
            continue

        data_uri = capture.get("data_uri")
        captured_at = capture.get("captured_at_utc")
        viewport = capture.get("viewport")
        if (
            not isinstance(data_uri, str)
            or len(data_uri) > MAX_CAPTURE_DATA_URI_CHARS
            or not _CAPTURE_DATA_URI_RE.fullmatch(data_uri)
            or not isinstance(captured_at, str)
            or not _CAPTURED_AT_RE.fullmatch(captured_at)
            or not isinstance(viewport, dict)
            or type(viewport.get("width")) is not int
            or type(viewport.get("height")) is not int
            or viewport["width"] != 1365
            or viewport["height"] != 900
        ):
            continue
        try:
            image_bytes = base64.b64decode(data_uri.partition(",")[2], validate=True)
            captured_datetime = datetime.strptime(captured_at, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc
            )
        except (ValueError, TypeError):
            continue
        if (
            not image_bytes.startswith(b"\xff\xd8\xff")
            or not image_bytes
            or len(image_bytes) > MAX_SCAN_EVIDENCE_BYTES
        ):
            continue
        validated.append(ValidatedScreenshot(
            page_url=safe_url,
            image_bytes=image_bytes,
            sha256=hashlib.sha256(image_bytes).hexdigest(),
            captured_at=captured_datetime,
            finding_ids=tuple(sorted(finding_ids)),
        ))
    return validated


def scan_evidence_id(
    job_id: str,
    attempt_count: int,
    page_url: str,
    image_sha256: str,
) -> str:
    """Derive a stable per-job/attempt/page/content identifier for safe retries."""
    material = "\0".join((job_id, str(attempt_count), page_url, image_sha256))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def available_evidence(row: ScanEvidenceFile, now: datetime | None = None) -> bool:
    current = now or datetime.now(timezone.utc)
    expires_at = row.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return bool(
        row.status == "available"
        and row.deleted_at is None
        and expires_at > current
        and row.mime_type == "image/jpeg"
        and 0 < row.byte_size <= MAX_SCAN_EVIDENCE_BYTES
        and is_evidence_id(row.id)
        and row.storage_key == f"scan-evidence/{row.id}.jpg"
    )


def add_private_screenshot_links(
    findings: list[dict],
    evidence_rows: list[ScanEvidenceFile],
    *,
    target_url: str,
    url_for_evidence: Callable[[str], str],
) -> list[dict]:
    """Expose authenticated API paths, never storage keys, only on exact finding matches."""
    evidence_by_id = {row.id: row for row in evidence_rows if available_evidence(row)}
    response_findings = []
    for source_finding in findings:
        if not isinstance(source_finding, dict):
            continue
        finding = dict(source_finding)
        evidence_id = finding.pop("screenshot_evidence_id", None)
        row = evidence_by_id.get(evidence_id) if isinstance(evidence_id, str) else None
        try:
            row_finding_ids = set(json.loads(row.finding_ids_json or "[]")) if row else set()
        except (TypeError, ValueError):
            row_finding_ids = set()
        if (
            row is not None
            and finding.get("finding_id") in row_finding_ids
            and sanitize_scan_evidence_url(finding.get("source_url"), target_url)
            == sanitize_scan_evidence_url(row.page_url, target_url)
        ):
            captured_at = row.captured_at_utc
            if captured_at.tzinfo is None:
                captured_at = captured_at.replace(tzinfo=timezone.utc)
            finding["screenshot_url"] = url_for_evidence(row.id)
            finding["screenshot_captured_at_utc"] = captured_at.astimezone(
                timezone.utc
            ).isoformat()
            finding["screenshot_viewport"] = f"{row.viewport_width}x{row.viewport_height} CSS px"
        response_findings.append(finding)
    return response_findings


async def render_scan_result_pdf(
    db: AsyncSession,
    *,
    job_id: str,
    license_key: str,
    target_url: str,
    result_id: str,
    findings: list[dict],
    check_outcomes: list[dict],
    coverage: dict,
    summary: dict,
    client_name: str | None = None,
    branding_enabled: bool = False,
) -> bytes:
    """Render a scoped scan result using authorized captures and entitled owner branding."""
    branding = None
    if branding_enabled:
        branding = await db.scalar(select(CustomerBranding).where(
            CustomerBranding.license_key == license_key
        ))
    brand_name = branding.brand_name if branding else None
    brand_color = branding.primary_color if branding else None
    brand_logo_storage_key = branding.logo_storage_key if branding else None
    brand_logo_sha256 = branding.logo_sha256 if branding else None
    evidence_ids = {
        finding.get("screenshot_evidence_id")
        for finding in findings
        if isinstance(finding, dict)
        and is_evidence_id(finding.get("screenshot_evidence_id"))
    }
    evidence_rows = []
    if evidence_ids:
        evidence_rows = (await db.execute(
            select(ScanEvidenceFile).where(
                ScanEvidenceFile.id.in_(evidence_ids),
                ScanEvidenceFile.job_id == job_id,
                ScanEvidenceFile.result_id == result_id,
                ScanEvidenceFile.license_key == license_key,
                ScanEvidenceFile.status == "available",
                ScanEvidenceFile.deleted_at.is_(None),
                ScanEvidenceFile.expires_at > datetime.now(timezone.utc),
            )
        )).scalars().all()
    evidence_by_id = {row.id: row for row in evidence_rows if available_evidence(row)}

    matching_rows: dict[str, tuple[ScanEvidenceFile, str]] = {}
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        evidence_id = finding.get("screenshot_evidence_id")
        row = evidence_by_id.get(evidence_id) if isinstance(evidence_id, str) else None
        if row is None:
            continue
        safe_page_url = sanitize_scan_evidence_url(row.page_url, target_url)
        finding_url = sanitize_scan_evidence_url(finding.get("source_url"), target_url)
        if (
            not safe_page_url
            or finding_url != safe_page_url
        ):
            continue
        try:
            row_finding_ids = set(json.loads(row.finding_ids_json or "[]"))
        except (TypeError, ValueError):
            continue
        if finding.get("finding_id") not in row_finding_ids:
            continue
        matching_rows[row.id] = (row, safe_page_url)

    # Release the operational DB transaction before waiting on private storage I/O.
    await db.commit()
    brand_logo_bytes = None
    if brand_logo_storage_key:
        try:
            brand_logo_bytes = await asyncio.to_thread(
                download_file, brand_logo_storage_key, brand_logo_sha256
            )
        except Exception as exc:
            # A branding asset failure must not make an otherwise valid client report unavailable.
            logger.warning(
                "Agency PDF branding logo unavailable (job_id=%s, error_type=%s)",
                job_id,
                type(exc).__name__,
            )

    async def load_image(row: ScanEvidenceFile, page_url: str):
        try:
            image_bytes = await asyncio.to_thread(download_file, row.storage_key, row.sha256)
        except HostingerStorageError as exc:
            logger.warning(
                "Private scan evidence unavailable for PDF (job_id=%s, error_type=%s)",
                job_id,
                type(exc).__name__,
            )
            return page_url, None
        return page_url, (row, image_bytes)

    image_results = await asyncio.gather(
        *(load_image(row, page_url) for row, page_url in matching_rows.values())
    )
    issue_screenshots: dict[str, dict[str, object]] = {}
    for page_url, value in image_results:
        if value is None:
            continue
        row, image_bytes = value
        captured_at = row.captured_at_utc
        if captured_at.tzinfo is None:
            captured_at = captured_at.replace(tzinfo=timezone.utc)
        issue_screenshots[page_url] = {
            "data_uri": "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii"),
            "captured_at_utc": captured_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "viewport": f"{row.viewport_width}x{row.viewport_height} CSS px",
        }

    audit_findings = []
    for item in findings:
        if not isinstance(item, dict):
            continue
        finding = {key: value for key, value in item.items() if key != "screenshot_evidence_id"}
        audit_findings.append(AuditFinding(**finding))
    outcomes = [CheckOutcome(**item) for item in check_outcomes if isinstance(item, dict)]
    audit_result = AuditCheckResult(
        target_url=target_url,
        checked_at_utc=str(summary.get("checked_at_utc") or datetime.now(timezone.utc).isoformat()),
        findings=audit_findings,
        pages_checked=summary.get("pages_checked") if isinstance(summary.get("pages_checked"), list) else [],
        limitations=summary.get("limitations") if isinstance(summary.get("limitations"), list) else [],
        check_outcomes=outcomes,
    )
    return await asyncio.to_thread(
        render_audit_pdf,
        audit_result,
        issue_screenshots_by_url=issue_screenshots,
        coverage_manifest=coverage,
        brand_name=brand_name,
        brand_color=brand_color,
        brand_logo_bytes=brand_logo_bytes,
        client_name=client_name,
    )


async def cleanup_expired_scan_evidence(
    db: AsyncSession,
    *,
    now: datetime,
    retry_after: datetime,
    batch_size: int = 3,
) -> dict[str, int]:
    """Claim a bounded cleanup batch; persist retry state before private object I/O."""
    if not 1 <= batch_size <= 100:
        raise ValueError("batch_size must be between 1 and 100.")
    orphan_cutoff = now - timedelta(hours=1)
    rows = (await db.execute(
        select(ScanEvidenceFile)
        .where(
            ScanEvidenceFile.deleted_at.is_(None),
            ScanEvidenceFile.status.in_(("pending_upload", "available", "failed", "superseded")),
            or_(
                ScanEvidenceFile.expires_at <= now,
                ScanEvidenceFile.result_id.is_(None)
                & (ScanEvidenceFile.created_at <= orphan_cutoff),
            ),
            or_(
                ScanEvidenceFile.cleanup_last_attempt_at.is_(None),
                ScanEvidenceFile.cleanup_last_attempt_at <= retry_after,
            ),
        )
        .order_by(
            case((ScanEvidenceFile.cleanup_last_attempt_at.is_(None), 0), else_=1),
            ScanEvidenceFile.cleanup_last_attempt_at.asc(),
            ScanEvidenceFile.expires_at.asc(),
            ScanEvidenceFile.id.asc(),
        )
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )).scalars().all()
    for row in rows:
        row.cleanup_attempts = int(row.cleanup_attempts or 0) + 1
        row.cleanup_last_attempt_at = now
    await db.commit()

    delete_results = await asyncio.gather(
        *(asyncio.to_thread(delete_file, row.storage_key) for row in rows),
        return_exceptions=True,
    )
    deleted = failed = 0
    for row, delete_result in zip(rows, delete_results):
        if isinstance(delete_result, BaseException):
            failed += 1
            logger.warning(
                "Expired private scan evidence deletion failed (evidence_id=%s, error_type=%s)",
                row.id,
                type(delete_result).__name__,
            )
            continue
        row.status = "deleted"
        row.deleted_at = now
        deleted += 1
    await db.commit()
    return {"processed": len(rows), "deleted": deleted, "failed": failed}
