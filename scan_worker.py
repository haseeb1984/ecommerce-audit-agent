"""Worker that executes persisted Hostinger scan jobs through the audit engine."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import and_, delete, func, inspect, or_, select, update
from sqlalchemy.orm import aliased

from database import AsyncSessionLocal, engine as licensing_engine
from models import (
    AuditLead,
    AuditQuotaReservation,
    BillingMirrorSyncOutbox,
    CustomerLifecycleSyncOutbox,
    PaymentWebhookEvent,
    SaaSPlanPackage,
    SoftwareLicense,
)
from quota import reserve_audit_slot, release_audit_reservation, renew_audit_reservation
from audit_checks import AuditFinding, CheckOutcome, run_phase_one_checks
from browser_audit_client import BrowserAuditUnavailable, run_browser_audit
from crawl_checks import run_bounded_site_crawl
from conversion_checks import run_conversion_paid_traffic_checks
from coverage_manifest import build_coverage_manifest
from unavailable_checks import append_unavailable_check_outcomes
from hostinger_database import HostingerAsyncSessionLocal, hostinger_engine
from hostinger_models import AgencyAccount, AgencyClientWorkspace, AgencyUsageEvent, CustomerAccount, CustomerBillingEvent, CustomerEmailChangeChallenge, CustomerEmailIdentitySyncOutbox, CustomerLoginChallenge, CustomerSession, CustomerWebsite, PlatformSetting, ScanBatch, ScanEvidenceFile, WebsiteScanJob, WebsiteScanResult
from hostinger_storage import (
    HostingerStorageError,
    download_file,
    storage_configured,
    upload_scan_evidence,
)
from report_retention import get_report_retention_days, retention_expiry
from scan_evidence import scan_evidence_id, sanitize_scan_evidence_url, validate_issue_screenshots
from scan_queue import (
    claim_next_scan_job,
    complete_scan_job,
    fail_or_retry_scan_job,
    defer_scan_job,
    renew_scan_job_lease,
)
from ecommerce_agent import UniversalEcommerceAgent
from outbox_retry import outbox_retry_delay_seconds as _outbox_retry_delay_seconds, next_outbox_attempt_count as _next_outbox_attempt_count

logger = logging.getLogger("scan_worker")

_worker_schema_ready = False
_worker_schema_lock = asyncio.Lock()


_WORKER_REQUIRED_POSTGRES_MODELS = (
    SoftwareLicense,
    AuditLead,
    AuditQuotaReservation,
    SaaSPlanPackage,
    CustomerLifecycleSyncOutbox,
    PaymentWebhookEvent,
    BillingMirrorSyncOutbox,
)


def _missing_worker_schema(models, table_names: set[str], columns_by_table: dict[str, set[str]]) -> dict:
    """Describe missing tables and model columns without changing either database."""
    missing_tables = sorted(model.__tablename__ for model in models if model.__tablename__ not in table_names)
    missing_columns = {}
    for model in models:
        if model.__tablename__ not in table_names:
            continue
        actual = columns_by_table.get(model.__tablename__, set())
        required = {column.name for column in model.__table__.columns}
        absent = sorted(required - actual)
        if absent:
            missing_columns[model.__tablename__] = absent
    return {"tables": missing_tables, "columns": missing_columns}


_WORKER_REQUIRED_MODELS = (
    CustomerAccount,
    CustomerLoginChallenge,
    CustomerSession,
    CustomerEmailChangeChallenge,
    CustomerEmailIdentitySyncOutbox,
    CustomerBillingEvent,
    CustomerWebsite,
    AgencyAccount,
    AgencyClientWorkspace,
    AgencyUsageEvent,
    WebsiteScanResult,
    ScanEvidenceFile,
    PlatformSetting,
    ScanBatch,
    WebsiteScanJob,
)


async def ensure_scan_worker_schema() -> None:
    """Validate operational tables required by every scan-worker entry point.

    DDL remains migration-managed; this check never creates or alters production tables.
    """
    global _worker_schema_ready
    if _worker_schema_ready:
        return
    if HostingerAsyncSessionLocal is None or hostinger_engine is None:
        raise RuntimeError("Hostinger operational database is not configured.")

    # The worker runs scan execution, agency usage-ledger writes, customer
    # lifecycle/session revocation, passwordless cleanup, and identity outbox sync.
    # Validate every Hostinger model touched by those paths before processing.
    required_models = _WORKER_REQUIRED_MODELS
    async with _worker_schema_lock:
        if _worker_schema_ready:
            return
        async with hostinger_engine.connect() as connection:
            table_names = await connection.run_sync(
                lambda sync_connection: set(inspect(sync_connection).get_table_names())
            )
            missing_tables = sorted(
                model.__tablename__ for model in required_models
                if model.__tablename__ not in table_names
            )
            if missing_tables:
                raise RuntimeError(
                    "Operational scan schema is incomplete; apply the Hostinger migrations. "
                    "Missing tables: " + ", ".join(missing_tables)
                )
            missing_columns = {}
            for model in required_models:
                actual = await connection.run_sync(
                    lambda sync_connection, table=model.__tablename__: {
                        column["name"]
                        for column in inspect(sync_connection).get_columns(table)
                    }
                )
                required = {column.name for column in model.__table__.columns}
                missing = sorted(required - actual)
                if missing:
                    missing_columns[model.__tablename__] = missing
            if missing_columns:
                details = "; ".join(
                    "{}: {}".format(table, ", ".join(columns))
                    for table, columns in sorted(missing_columns.items())
                )
                raise RuntimeError(
                    "Operational scan schema is incompatible; apply the latest Hostinger migrations. "
                    "Missing columns: " + details
                )
        # PostgreSQL is the canonical licensing/billing database. Validate
        # every table used by queue execution, quota reservations, and the three
        # cross-database outboxes before a worker claims any customer work.
        if licensing_engine is None:
            raise RuntimeError("PostgreSQL licensing database is not configured.")
        async with licensing_engine.connect() as connection:
            pg_table_names = await connection.run_sync(
                lambda sync_connection: set(inspect(sync_connection).get_table_names())
            )
            pg_columns = {}
            for model in _WORKER_REQUIRED_POSTGRES_MODELS:
                if model.__tablename__ not in pg_table_names:
                    continue
                pg_columns[model.__tablename__] = await connection.run_sync(
                    lambda sync_connection, table=model.__tablename__: {
                        column["name"]
                        for column in inspect(sync_connection).get_columns(table)
                    }
                )
        pg_missing = _missing_worker_schema(
            _WORKER_REQUIRED_POSTGRES_MODELS, pg_table_names, pg_columns
        )
        if pg_missing["tables"] or pg_missing["columns"]:
            details = []
            if pg_missing["tables"]:
                details.append("missing tables: " + ", ".join(pg_missing["tables"]))
            if pg_missing["columns"]:
                details.extend(
                    f"{table} missing columns: {', '.join(columns)}"
                    for table, columns in sorted(pg_missing["columns"].items())
                )
            raise RuntimeError(
                "PostgreSQL worker schema is incomplete; apply the reviewed licensing database migrations. "
                + "; ".join(details)
            )
        _worker_schema_ready = True


def _lifecycle_action_applies(action: str, license_is_active: bool | None) -> bool:
    """Ignore stale suspend/reactivate events when canonical license state has moved on."""
    if action == "suspend":
        return license_is_active is False
    if action == "reactivate":
        return license_is_active is True
    return action == "revoke_sessions"

def _license_projection_is_active(license_obj, now: datetime | None = None) -> bool | None:
    """Return canonical effective access state for Hostinger lifecycle projection."""
    if license_obj is None:
        return None
    if not bool(license_obj.is_active):
        return False
    expires_at = license_obj.expires_at
    if expires_at is None:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > (now or datetime.now(timezone.utc))

def _customer_lifecycle_license_lock_query(license_key: str):
    """Lock canonical license state before mirroring lifecycle changes to Hostinger."""
    return (
        select(SoftwareLicense)
        .where(SoftwareLicense.license_key == license_key)
        .with_for_update()
    )


def _mark_billing_mirror_outbox_completed(item, processed_at: datetime) -> None:
    """Retain successful deliveries for bounded cleanup and operational visibility."""
    item.status = "completed"
    item.processed_at = processed_at
    item.last_error = None


async def _backfill_missing_billing_mirror_outbox(
    licensing_db, *, now: datetime, batch_size: int
) -> int:
    """Recreate retry rows for committed billing events whose mirror bookkeeping was lost."""
    has_outbox = select(BillingMirrorSyncOutbox.event_id).where(
        BillingMirrorSyncOutbox.event_id == PaymentWebhookEvent.event_id
    ).exists()
    stale_mirror = or_(
        PaymentWebhookEvent.billing_mirror_synced_at.is_(None),
        PaymentWebhookEvent.billing_mirror_synced_at < PaymentWebhookEvent.updated_at,
    )
    events = list((await licensing_db.execute(
        select(PaymentWebhookEvent)
        .where(
            PaymentWebhookEvent.license_id.is_not(None),
            stale_mirror,
            ~has_outbox,
        )
        .order_by(
            PaymentWebhookEvent.created_at.asc(),
            PaymentWebhookEvent.event_id.asc(),
        )
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )).scalars().all())
    for event in events:
        licensing_db.add(BillingMirrorSyncOutbox(
            event_id=event.event_id,
            status="pending",
            attempts=0,
            next_attempt_at=now,
            created_at=event.created_at,
        ))
    if events:
        await licensing_db.commit()
    return len(events)


def _customer_email_identity_license_lock_query(license_key: str):
    """Lock the canonical tenant before changing its billing identity projection."""
    return (
        select(SoftwareLicense)
        .where(SoftwareLicense.license_key == license_key)
        .with_for_update()
    )


def _customer_email_identity_update_statement(license_id: int, old_email: str, new_email: str):
    """Build a tenant-scoped, case-insensitive billing-recipient identity update."""
    return update(PaymentWebhookEvent).where(
        PaymentWebhookEvent.license_id == license_id,
        func.lower(PaymentWebhookEvent.recipient_email) == old_email.strip().lower(),
    ).values(
        recipient_email=new_email.strip(),
        updated_at=func.now(),
        billing_mirror_synced_at=None,
    )


def _customer_email_identity_ensure_billing_outbox_statement(
    license_id: int, old_email: str, now: datetime
):
    """Ensure every affected canonical event has a mirror row before locking it."""
    from sqlalchemy import literal
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    affected_events = select(
        PaymentWebhookEvent.event_id,
        literal("pending"),
        literal(0),
        literal(now),
        PaymentWebhookEvent.created_at,
    ).where(
        PaymentWebhookEvent.license_id == license_id,
        func.lower(PaymentWebhookEvent.recipient_email) == old_email.strip().lower(),
    )
    return (
        pg_insert(BillingMirrorSyncOutbox)
        .from_select(
            ["event_id", "status", "attempts", "next_attempt_at", "created_at"],
            affected_events,
        )
        .on_conflict_do_nothing(index_elements=[BillingMirrorSyncOutbox.event_id])
    )


def _customer_email_identity_billing_outbox_lock_statement(
    license_id: int, old_email: str
):
    """Lock related mirror outbox rows before the canonical event rows.

    Billing mirror delivery locks outbox then source event. Taking the same
    order prevents an email-identity update from racing a delivery that has
    already read the previous recipient address.
    """
    affected_event_ids = select(PaymentWebhookEvent.event_id).where(
        PaymentWebhookEvent.license_id == license_id,
        func.lower(PaymentWebhookEvent.recipient_email) == old_email.strip().lower(),
    )
    return (
        select(BillingMirrorSyncOutbox)
        .where(BillingMirrorSyncOutbox.event_id.in_(affected_event_ids))
        .with_for_update()
    )


def _customer_email_identity_completed_billing_outbox_cleanup_statement(
    license_id: int, old_email: str
):
    """Remove only completed mirrors before changing canonical billing identity."""
    affected_event_ids = select(PaymentWebhookEvent.event_id).where(
        PaymentWebhookEvent.license_id == license_id,
        func.lower(PaymentWebhookEvent.recipient_email) == old_email.strip().lower(),
    )
    return delete(BillingMirrorSyncOutbox).where(
        BillingMirrorSyncOutbox.status == "completed",
        BillingMirrorSyncOutbox.event_id.in_(affected_event_ids),
    )




def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _coverage_executed_categories(check_outcomes, module_statuses: dict[str, str]) -> list[str]:
    """Return only category groups with explicit successful checker evidence."""
    executed = {
        outcome.category
        for outcome in check_outcomes
        if getattr(outcome, "category", None)
        and getattr(outcome, "outcome", None) not in {"error", "not_assessed"}
    }
    completed_modules = {
        name for name, status in module_statuses.items() if status == "completed"
    }
    if "pagespeed" in completed_modules:
        executed.add("performance")
    if "bounded_crawl" in completed_modules:
        executed.update({"crawlability", "dependency_advisory"})
    if "conversion_paid_traffic" in completed_modules:
        executed.add("conversion_paid_traffic")
    if "browser_rendered" in completed_modules:
        executed.add("mobile_ux")
    return sorted(executed)


async def _execute_audit(target_url: str, *, capture_issue_screenshots: bool = False) -> dict:
    """Run the same evidence-based checker families used by the synchronous audit."""
    result = await run_phase_one_checks(target_url)
    modules = {
        "core_homepage_discovery": "completed",
        "pagespeed": "unavailable",
        "bounded_crawl": "not_started",
        "conversion_paid_traffic": "not_started",
        "browser_rendered": "unavailable",
    }
    metrics = None
    try:
        agent = UniversalEcommerceAgent()
        metrics = await agent.run_audit(target_url)
        modules["pagespeed"] = "completed"
    except Exception as exc:
        modules["pagespeed"] = "error"
        result.limitations.append(
            f"PageSpeed metrics were unavailable for this run ({type(exc).__name__}); no performance score is inferred."
        )

    try:
        crawl_findings, crawl_pages, crawl_limitations = await run_bounded_site_crawl(
            target_url, outcome_records=result.check_outcomes
        )
        result.findings.extend(crawl_findings)
        result.pages_checked = list(dict.fromkeys([*result.pages_checked, *crawl_pages]))
        result.limitations.extend(crawl_limitations)
        modules["bounded_crawl"] = "completed" if crawl_pages else "unavailable"
    except Exception as exc:
        modules["bounded_crawl"] = "error"
        result.limitations.append(
            f"Bounded same-origin crawl was unavailable ({type(exc).__name__}); no crawl pass is inferred."
        )

    try:
        conversion_findings, conversion_pages, conversion_limitations = await run_conversion_paid_traffic_checks(target_url)
        result.findings.extend(conversion_findings)
        result.pages_checked = list(dict.fromkeys([*result.pages_checked, *conversion_pages]))
        result.limitations.extend(conversion_limitations)
        # A diagnostic finding from a failed/non-2xx fetch is not evidence that checks ran.
        modules["conversion_paid_traffic"] = "completed" if conversion_pages else "unavailable"
    except Exception as exc:
        modules["conversion_paid_traffic"] = "error"
        result.limitations.append(
            f"Conversion and paid-traffic checks were unavailable ({type(exc).__name__}); no checkout or attribution outcome is inferred."
        )

    browser_audit_completed = False
    try:
        browser_result = await run_browser_audit(
            target_url,
            capture_issue_screenshots=capture_issue_screenshots,
        )
        result.findings.extend(AuditFinding(**item) for item in browser_result.get("findings", []))
        result.check_outcomes.extend(CheckOutcome(**item) for item in browser_result.get("check_outcomes", []))
        browser_summary = browser_result.get("summary") or {}
        browser_audit_completed = not bool(browser_summary.get("navigation_error"))
        modules["browser_rendered"] = "completed" if browser_audit_completed else "partial"
        if browser_audit_completed:
            result.limitations.append(
                "Rendered-browser diagnostics completed across viewport widths "
                + ", ".join(str(width) for width in browser_summary.get("viewports", []))
                + "px. Core Web Vitals are not measured by this browser worker."
            )
        else:
            result.limitations.append(
                "The browser service responded but could not complete page navigation; rendered DOM and viewport checks remain not assessed."
            )
    except BrowserAuditUnavailable as exc:
        modules["browser_rendered"] = "unavailable"
        result.limitations.append(
            f"Rendered-browser diagnostics were not assessed ({str(exc)}); static HTML signals do not establish rendered mobile behavior."
        )
    except Exception as exc:
        modules["browser_rendered"] = "error"
        result.limitations.append(
            f"Rendered-browser diagnostics failed safely ({type(exc).__name__}); no browser pass is inferred."
        )

    append_unavailable_check_outcomes(result, browser_audit_completed=browser_audit_completed)
    executed_categories = _coverage_executed_categories(result.check_outcomes, modules)
    coverage = build_coverage_manifest(
        target_url=target_url,
        pages_checked=result.pages_checked,
        findings=result.findings,
        limitations=result.limitations,
        executed_categories=executed_categories,
        check_outcomes=result.check_outcomes,
        run_context={"module_statuses": modules},
    )
    finding_data = [item.dict() for item in result.findings]
    outcome_data = [item.dict() for item in result.check_outcomes]
    # Do not label a PageSpeed mobile score as a composite audit score.
    score = None
    summary = {
        "checked_at_utc": result.checked_at_utc,
        "pages_checked": result.pages_checked,
        "limitations": result.limitations,
        "modules": modules,
        "pagespeed": metrics.dict(exclude={"screenshot_data_uri"}) if metrics is not None else None,
    }
    audit_result = {
        "findings": finding_data,
        "check_outcomes": outcome_data,
        "coverage": coverage,
        "summary": summary,
        "overall_score": score,
    }
    if capture_issue_screenshots and browser_audit_completed:
        audit_result["issue_screenshots_by_url"] = (
            browser_result.get("summary", {}).get("issue_screenshots_by_url", {})
            if isinstance(browser_result.get("summary"), dict)
            else {}
        )
        audit_result["screenshot_capture_stats"] = (
            browser_result.get("summary", {}).get("screenshots", {})
            if isinstance(browser_result.get("summary"), dict)
            else {}
        )
    elif browser_audit_completed:
        result.limitations.append(
            "Issue-level screenshots were not captured because private evidence storage is not configured."
        )
        audit_result["summary"]["limitations"] = result.limitations
    return audit_result



async def _run_audit_with_lease_guard(
    target_url: str,
    lease_unconfirmed: asyncio.Event,
    *,
    capture_issue_screenshots: bool = False,
) -> dict:
    """Run an audit only while its queue lease is confirmed, cleaning up both tasks on every exit."""
    audit_task = asyncio.create_task(
        _execute_audit(target_url, capture_issue_screenshots=capture_issue_screenshots)
    )
    lease_check_task = asyncio.create_task(lease_unconfirmed.wait())
    try:
        done, _ = await asyncio.wait(
            {audit_task, lease_check_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if lease_check_task in done and lease_unconfirmed.is_set():
            raise RuntimeError("SCAN_JOB_LEASE_UNCONFIRMED")
        result = audit_task.result()
        if lease_unconfirmed.is_set():
            raise RuntimeError("SCAN_JOB_LEASE_UNCONFIRMED")
        return result
    finally:
        # Audit exceptions and caller cancellation must not leave a waiter or
        # billable audit running after this worker has left the guarded section.
        pending = [task for task in (audit_task, lease_check_task) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

async def _release_scan_reservation(reservation_id: int | None) -> None:
    """Best-effort release of quota held by a worker cancelled before audit commit."""
    if reservation_id is None:
        return
    try:
        async with AsyncSessionLocal() as licensing_db:
            await release_audit_reservation(licensing_db, reservation_id)
    except Exception as cleanup_error:
        logger.warning(
            "Cancelled scan quota reservation cleanup failed (error_type=%s)",
            type(cleanup_error).__name__,
        )


async def _confirm_scan_job_lease(
    job_id: str,
    worker_id: str,
    lease_unconfirmed: asyncio.Event,
) -> bool:
    """Renew and confirm queue ownership immediately before committing billable work."""
    if lease_unconfirmed.is_set():
        return False
    async with HostingerAsyncSessionLocal() as operational_db:
        owned = await renew_scan_job_lease(
            operational_db, job_id=job_id, worker_id=worker_id,
        )
    return bool(owned and not lease_unconfirmed.is_set())


async def _persist_issue_screenshots(
    operational_db,
    *,
    job_id: str,
    license_key: str,
    attempt_count: int,
    target_url: str,
    result: dict,
) -> set[str]:
    """Persist matching screenshots with durable cleanup metadata before object I/O."""
    raw_screenshots = result.pop("issue_screenshots_by_url", {})
    capture_stats = result.pop("screenshot_capture_stats", {})
    validated = validate_issue_screenshots(
        raw_screenshots,
        target_url,
        result.get("findings", []),
    )
    if not validated:
        limitations = result.get("summary", {}).get("limitations")
        capture_attempts = capture_stats.get("capture_attempts") if isinstance(capture_stats, dict) else None
        if (
            isinstance(limitations, list)
            and (
                (isinstance(raw_screenshots, dict) and bool(raw_screenshots))
                or (type(capture_attempts) is int and capture_attempts > 0)
            )
        ):
            limitations.append(
                "No valid screenshot was retained because no bounded capture exactly matched a finding's sanitized page URL."
            )
        return set()

    now = datetime.now(timezone.utc)
    retention_days = await get_report_retention_days(operational_db)
    records: list[tuple[ScanEvidenceFile, object]] = []
    for capture in validated:
        evidence_id = scan_evidence_id(
            job_id,
            attempt_count,
            capture.page_url,
            capture.sha256,
        )
        row = await operational_db.get(ScanEvidenceFile, evidence_id)
        if row is None:
            row = ScanEvidenceFile(
                id=evidence_id,
                job_id=job_id,
                result_id=None,
                license_key=license_key,
                attempt_count=attempt_count,
                page_url=capture.page_url,
                page_url_hash=hashlib.sha256(capture.page_url.encode("utf-8")).hexdigest(),
                finding_ids_json=_json(list(capture.finding_ids)),
                storage_key=f"scan-evidence/{evidence_id}.jpg",
                sha256=capture.sha256,
                mime_type="image/jpeg",
                byte_size=len(capture.image_bytes),
                captured_at_utc=capture.captured_at,
                viewport_width=1365,
                viewport_height=900,
                status="pending_upload",
                created_at=now,
                expires_at=retention_expiry(now, retention_days),
            )
            operational_db.add(row)
        elif (
            row.job_id != job_id
            or row.license_key != license_key
            or row.sha256 != capture.sha256
            or row.page_url != capture.page_url
            or row.deleted_at is not None
        ):
            raise RuntimeError("SCAN_EVIDENCE_ID_CONFLICT")
        else:
            row.finding_ids_json = _json(list(capture.finding_ids))
            if row.status != "available":
                row.status = "pending_upload"
        records.append((row, capture))

    # Every external object key now has a durable owner, checksum, expiry and
    # retry/cleanup record even if the storage request or following DB commit fails.
    await operational_db.commit()

    # Recheck evidence from the prior attempt before re-attaching it. A database
    # row can remain while an external object was deleted, replaced, or truncated
    # outside ordinary worker upload/retry boundaries.
    existing_available = [row for row, _ in records if row.status == "available"]
    existing_verify_results = await asyncio.gather(
        *(
            asyncio.to_thread(download_file, row.storage_key, row.sha256)
            for row in existing_available
        ),
        return_exceptions=True,
    )
    for row, verify_result in zip(existing_available, existing_verify_results):
        if (
            isinstance(verify_result, BaseException)
            or not isinstance(verify_result, bytes)
            or len(verify_result) != row.byte_size
            or len(verify_result) > 256_000
            or not verify_result.startswith(b"\xff\xd8\xff")
        ):
            row.status = "failed"
            logger.warning(
                "Bulk scan screenshot retry verification failed (job_id=%s, evidence_id=%s)",
                job_id,
                row.id,
            )

    upload_results = await asyncio.gather(
        *(
            asyncio.to_thread(upload_scan_evidence, capture.image_bytes, row.id)
            for row, capture in records
            if row.status != "available"
        ),
        return_exceptions=True,
    )
    uploaded_ids: set[str] = {
        row.id for row, _ in records if row.status == "available"
    }
    result_index = 0
    failed_count = 0
    for row, _capture in records:
        if row.status == "available":
            continue
        upload_result = upload_results[result_index]
        result_index += 1
        if isinstance(upload_result, BaseException):
            row.status = "failed"
            row.cleanup_last_attempt_at = None
            failed_count += 1
            logger.warning(
                "Bulk scan screenshot upload failed (job_id=%s, error_type=%s)",
                job_id,
                type(upload_result).__name__,
            )
            continue
        if (
            upload_result.storage_key != row.storage_key
            or upload_result.sha256 != row.sha256
            or upload_result.byte_size != row.byte_size
            or upload_result.mime_type != row.mime_type
        ):
            row.status = "failed"
            failed_count += 1
            logger.error("Bulk scan screenshot receipt mismatch (job_id=%s)", job_id)
            continue
        row.status = "available"
        uploaded_ids.add(row.id)
    await operational_db.commit()

    for row, _capture in records:
        if row.id not in uploaded_ids:
            continue
        try:
            finding_ids = json.loads(row.finding_ids_json or "[]")
        except (TypeError, ValueError):
            continue
        for finding in result.get("findings", []):
            if (
                isinstance(finding, dict)
                and finding.get("finding_id") in finding_ids
                and sanitize_scan_evidence_url(finding.get("source_url"), target_url) == row.page_url
            ):
                finding["screenshot_evidence_id"] = row.id

    limitations = result.get("summary", {}).get("limitations")
    if isinstance(limitations, list):
        limitations.append(
            f"Private issue-level screenshots were retained for {len(uploaded_ids)} exact-page finding group(s); "
            f"{failed_count} capture(s) could not be stored."
        )
    return uploaded_ids


async def process_one_scan(worker_id: str) -> dict:
    if HostingerAsyncSessionLocal is None:
        raise RuntimeError("Hostinger operational database is not configured.")
    async with HostingerAsyncSessionLocal() as operational_db:
        job = await claim_next_scan_job(operational_db, worker_id=worker_id)
        if job is None:
            return {"status": "idle"}
        job_id = job.id
        license_key = job.license_key
        website_id = job.website_id
        target_url = job.target_url
        attempt_count = int(job.attempt_count or 0)

    lease_unconfirmed = asyncio.Event()

    async def _heartbeat():
        while True:
            await asyncio.sleep(240)
            try:
                async with HostingerAsyncSessionLocal() as heartbeat_db:
                    owned = await renew_scan_job_lease(
                        heartbeat_db, job_id=job_id, worker_id=worker_id,
                    )
                if not owned:
                    logger.warning("Scan worker lease ownership lost (job_id=%s)", job_id)
                    lease_unconfirmed.set()
                    return
                # Queue ownership alone is not enough: the PostgreSQL quota hold
                # must remain live for the entire external audit as well.
                if reservation_id is not None:
                    async with AsyncSessionLocal() as licensing_db:
                        reservation_renewed = await renew_audit_reservation(
                            licensing_db, reservation_id,
                        )
                    if not reservation_renewed:
                        logger.warning("Scan quota reservation renewal failed (job_id=%s)", job_id)
                        lease_unconfirmed.set()
                        return
            except Exception as heartbeat_error:
                # If ownership cannot be renewed or confirmed, stop doing billable work.
                # The stale-lease reconciler will safely recover the job after its lease expires.
                logger.warning(
                    "Scan worker heartbeat failed (job_id=%s, error_type=%s)",
                    job_id, type(heartbeat_error).__name__,
                )
                lease_unconfirmed.set()
                return

    heartbeat_task = asyncio.create_task(_heartbeat())
    reservation_id = None
    try:
        async with AsyncSessionLocal() as licensing_db:
            license_obj = await licensing_db.scalar(
                select(SoftwareLicense).where(SoftwareLicense.license_key == license_key)
            )
            if license_obj is None:
                raise HTTPException(status_code=403, detail="LICENSE_NOT_FOUND")
            expiry = license_obj.expires_at
            if expiry is not None and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if not license_obj.is_active or (expiry is not None and expiry <= datetime.now(timezone.utc)):
                raise HTTPException(status_code=403, detail="LICENSE_INACTIVE_OR_EXPIRED")
            existing_lead = await licensing_db.scalar(
                select(AuditLead).where(AuditLead.source_job_id == job_id)
            )
            if existing_lead is None:
                reservation_id, reserved_at = await reserve_audit_slot(licensing_db, license_obj.id)
            else:
                reserved_at = existing_lead.created_at or datetime.now(timezone.utc)

        result = await _run_audit_with_lease_guard(
            target_url,
            lease_unconfirmed,
            capture_issue_screenshots=storage_configured(),
        )

        # The audit guard may return just before a lease expires or ownership is
        # reclaimed. Renew under the operational DB's owner predicate before
        # writing the billable lead to PostgreSQL.
        if not await _confirm_scan_job_lease(job_id, worker_id, lease_unconfirmed):
            raise RuntimeError("SCAN_JOB_LEASE_UNCONFIRMED")

        async with HostingerAsyncSessionLocal() as evidence_db:
            evidence_ids = await _persist_issue_screenshots(
                evidence_db,
                job_id=job_id,
                license_key=license_key,
                attempt_count=attempt_count,
                target_url=target_url,
                result=result,
            )

        # Re-check entitlement after the external audit and serialize the final
        # quota commit with Paddle/admin license transitions. A pause, cancellation,
        # expiry, or admin suspension during a long-running scan must not create a
        # newly billable lead after access has been revoked.
        async with AsyncSessionLocal() as licensing_db:
            current_license = await licensing_db.scalar(
                select(SoftwareLicense)
                .where(SoftwareLicense.license_key == license_key)
                .with_for_update()
            )
            if current_license is None:
                raise HTTPException(status_code=403, detail="LICENSE_NOT_FOUND")
            existing_lead = await licensing_db.scalar(
                select(AuditLead).where(AuditLead.source_job_id == job_id)
            )
            if existing_lead is None:
                current_expiry = current_license.expires_at
                if current_expiry is not None and current_expiry.tzinfo is None:
                    current_expiry = current_expiry.replace(tzinfo=timezone.utc)
                if (
                    not current_license.is_active
                    or (current_expiry is not None and current_expiry <= datetime.now(timezone.utc))
                ):
                    raise HTTPException(status_code=403, detail="LICENSE_INACTIVE_OR_EXPIRED")
                license_obj = current_license
                lead = AuditLead(
                    license_id=license_obj.id,
                    domain=target_url.split("/")[2],
                    mobile_score=result["overall_score"],
                    speed_index_sec=(result["summary"].get("pagespeed") or {}).get("speed_index_sec"),
                    source_channel="bulk_scan",
                    source_job_id=job_id,
                    created_at=reserved_at,
                )
                licensing_db.add(lead)
                if reservation_id is not None:
                    from sqlalchemy import delete
                    from models import AuditQuotaReservation
                    await licensing_db.execute(
                        delete(AuditQuotaReservation).where(AuditQuotaReservation.id == reservation_id)
                    )
                # The queue heartbeat can fail while this transaction waits on
                # the canonical license row lock. Re-check before committing the
                # billable lead so a worker that has lost its lease cannot charge.
                if lease_unconfirmed.is_set():
                    raise RuntimeError("SCAN_JOB_LEASE_UNCONFIRMED")
                await licensing_db.commit()
                reservation_id = None

        async with HostingerAsyncSessionLocal() as operational_db:
            stored = await operational_db.scalar(
                select(WebsiteScanResult).where(WebsiteScanResult.job_id == job_id)
            )
            if stored is None:
                stored = WebsiteScanResult(
                    id=uuid.uuid4().hex,
                    job_id=job_id,
                    license_key=license_key,
                    website_id=website_id,
                    target_url=target_url,
                    status="completed",
                    overall_score=result["overall_score"],
                    finding_count=len(result["findings"]),
                    findings_json=_json(result["findings"]),
                    check_outcomes_json=_json(result["check_outcomes"]),
                    coverage_json=_json(result["coverage"]),
                    summary_json=_json(result["summary"]),
                    created_at=datetime.now(timezone.utc),
                )
                operational_db.add(stored)
            else:
                stored.status = "completed"
                stored.overall_score = result["overall_score"]
                stored.finding_count = len(result["findings"])
                stored.findings_json = _json(result["findings"])
                stored.check_outcomes_json = _json(result["check_outcomes"])
                stored.coverage_json = _json(result["coverage"])
                stored.summary_json = _json(result["summary"])
            evidence_rows = (await operational_db.execute(
                select(ScanEvidenceFile).where(
                    ScanEvidenceFile.job_id == job_id,
                    ScanEvidenceFile.license_key == license_key,
                    ScanEvidenceFile.status == "available",
                    ScanEvidenceFile.deleted_at.is_(None),
                )
            )).scalars().all()
            for evidence_row in evidence_rows:
                if evidence_row.id in evidence_ids:
                    evidence_row.result_id = stored.id
                elif evidence_row.result_id in (None, stored.id):
                    evidence_row.status = "superseded"
                    evidence_row.expires_at = datetime.now(timezone.utc)
            await operational_db.commit()
            completed = await complete_scan_job(
                operational_db,
                job_id=job_id,
                worker_id=worker_id,
                result_reference=stored.id,
                quota_committed=True,
            )
            if not completed:
                raise RuntimeError("SCAN_JOB_LEASE_LOST")
        return {"status": "completed", "job_id": job_id, "finding_count": len(result["findings"])}
    except asyncio.CancelledError:
        # Cancellation bypasses Exception handlers. Release any quota hold before
        # propagating shutdown/request cancellation; the queue lease will recover.
        await _release_scan_reservation(reservation_id)
        raise
    except RuntimeError as exc:
        if str(exc) == "SCAN_JOB_LEASE_UNCONFIRMED":
            if reservation_id is not None:
                async with AsyncSessionLocal() as licensing_db:
                    await release_audit_reservation(licensing_db, reservation_id)
            return {"status": "lease_unconfirmed", "job_id": job_id}
        if reservation_id is not None:
            async with AsyncSessionLocal() as licensing_db:
                await release_audit_reservation(licensing_db, reservation_id)
        logger.warning("Bulk scan worker failed (job_id=%s, error_type=%s)", job_id, type(exc).__name__)
        async with HostingerAsyncSessionLocal() as operational_db:
            outcome = await fail_or_retry_scan_job(
                operational_db, job_id=job_id, worker_id=worker_id,
                error_code=type(exc).__name__.upper(), retry_delay_seconds=60,
            )
        return {"status": outcome, "job_id": job_id, "error_code": type(exc).__name__.upper()}
    except HTTPException as exc:
        if reservation_id is not None:
            async with AsyncSessionLocal() as licensing_db:
                await release_audit_reservation(licensing_db, reservation_id)
        if exc.status_code == 429 and str(exc.detail).startswith("Concurrent audit limit"):
            async with HostingerAsyncSessionLocal() as operational_db:
                deferred = await defer_scan_job(
                    operational_db, job_id=job_id, worker_id=worker_id, delay_seconds=30,
                )
            return {"status": "deferred" if deferred else "lease_lost", "job_id": job_id, "reason": "package_concurrency"}
        error_code = "QUOTA_OR_LICENSE_BLOCKED" if exc.status_code in (402, 403, 429) else "AUDIT_REJECTED"
        async with HostingerAsyncSessionLocal() as operational_db:
            outcome = await fail_or_retry_scan_job(
                operational_db, job_id=job_id, worker_id=worker_id,
                error_code=error_code,
                retry_delay_seconds=300,
                retryable=exc.status_code >= 500 or exc.status_code in (408, 425),
            )
        return {"status": outcome, "job_id": job_id, "error_code": error_code}
    except Exception as exc:
        if reservation_id is not None:
            async with AsyncSessionLocal() as licensing_db:
                await release_audit_reservation(licensing_db, reservation_id)
        logger.warning("Bulk scan worker failed (job_id=%s, error_type=%s)", job_id, type(exc).__name__)
        async with HostingerAsyncSessionLocal() as operational_db:
            outcome = await fail_or_retry_scan_job(
                operational_db, job_id=job_id, worker_id=worker_id,
                error_code=type(exc).__name__.upper(), retry_delay_seconds=60,
            )
        return {"status": outcome, "job_id": job_id, "error_code": type(exc).__name__.upper()}
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)


def _customer_lifecycle_outbox_claim_statement(now: datetime):
    """Claim only the oldest pending lifecycle event for each customer license."""
    older = aliased(CustomerLifecycleSyncOutbox)
    earlier_pending = select(older.id).where(
        older.license_key == CustomerLifecycleSyncOutbox.license_key,
        older.status == "pending",
        or_(
            older.created_at < CustomerLifecycleSyncOutbox.created_at,
            and_(
                older.created_at == CustomerLifecycleSyncOutbox.created_at,
                older.id < CustomerLifecycleSyncOutbox.id,
            ),
        ),
    ).exists()
    return (
        select(CustomerLifecycleSyncOutbox)
        .where(
            CustomerLifecycleSyncOutbox.status == "pending",
            CustomerLifecycleSyncOutbox.next_attempt_at <= now,
            ~earlier_pending,
        )
        .order_by(
            CustomerLifecycleSyncOutbox.created_at.asc(),
            CustomerLifecycleSyncOutbox.id.asc(),
        )
        .limit(1)
        .with_for_update(skip_locked=True)
    )


async def reconcile_customer_lifecycle_outbox(*, batch_size: int = 50) -> dict:
    """Apply canonical PostgreSQL admin lifecycle actions to Hostinger operational records."""
    if batch_size < 1 or batch_size > 200:
        raise ValueError("batch_size must be between 1 and 200.")
    now = datetime.now(timezone.utc)
    counts = {"processed": 0, "deferred": 0}
    async with AsyncSessionLocal() as licensing_db:
        for _ in range(batch_size):
            event = (await licensing_db.execute(
                _customer_lifecycle_outbox_claim_statement(now)
            )).scalar_one_or_none()
            if event is None:
                break
            event_id = event.id
            license_key = event.license_key
            action = event.action
            try:
                # Outbox retries can arrive after a newer admin transition. The
                # canonical license row decides whether suspend/reactivate is
                # still current, preventing an old retry from reversing state.
                canonical_license = await licensing_db.scalar(
                    _customer_lifecycle_license_lock_query(license_key)
                )
                license_is_active = _license_projection_is_active(canonical_license)
                action_applies = _lifecycle_action_applies(action, license_is_active)
                async with HostingerAsyncSessionLocal() as operational_db:
                    if action_applies and action in {"suspend", "reactivate"}:
                        await operational_db.execute(update(CustomerAccount).where(
                            CustomerAccount.license_key == license_key
                        ).values(
                            status="suspended" if action == "suspend" else "active",
                            updated_at=datetime.now(timezone.utc),
                        ))
                    if action_applies and action == "suspend":
                        await operational_db.execute(update(CustomerSession).where(
                            CustomerSession.license_key == license_key,
                            CustomerSession.revoked_at.is_(None),
                        ).values(revoked_at=datetime.now(timezone.utc)))
                    if action_applies and action == "revoke_sessions":
                        # A delayed retry must not terminate sessions created
                        # after the operator requested this one-time revocation.
                        await operational_db.execute(update(CustomerSession).where(
                            CustomerSession.license_key == license_key,
                            CustomerSession.created_at <= event.created_at,
                            CustomerSession.revoked_at.is_(None),
                        ).values(revoked_at=datetime.now(timezone.utc)))
                    await operational_db.commit()
                event.status = "completed"
                event.processed_at = datetime.now(timezone.utc)
                event.last_error = None
                await licensing_db.commit()
                counts["processed"] += 1
            except Exception as exc:
                await licensing_db.rollback()
                retry_event = await licensing_db.get(CustomerLifecycleSyncOutbox, event_id)
                if retry_event is not None:
                    retry_event.attempts = _next_outbox_attempt_count(retry_event.attempts)
                    retry_event.last_error = type(exc).__name__[:120]
                    delay = _outbox_retry_delay_seconds(retry_event.attempts)
                    retry_event.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
                    await licensing_db.commit()
                counts["deferred"] += 1
                logger.warning(
                    "Customer lifecycle sync deferred (event_id=%s, error_type=%s)",
                    event_id, type(exc).__name__,
                )
        # Keep the outbox bounded without deleting pending or retryable actions.
        retention_cutoff = datetime.now(timezone.utc) - timedelta(days=90)
        expired_ids = list((await licensing_db.execute(
            select(CustomerLifecycleSyncOutbox.id).where(
                CustomerLifecycleSyncOutbox.status == "completed",
                CustomerLifecycleSyncOutbox.processed_at < retention_cutoff,
            ).order_by(CustomerLifecycleSyncOutbox.processed_at.asc()).limit(500)
        )).scalars().all())
        if expired_ids:
            await licensing_db.execute(delete(CustomerLifecycleSyncOutbox).where(
                CustomerLifecycleSyncOutbox.id.in_(expired_ids)
            ))
            await licensing_db.commit()
    return counts


def _customer_email_identity_outbox_claim_statement(now: datetime):
    """Claim only the oldest pending identity change for each customer license."""
    older = aliased(CustomerEmailIdentitySyncOutbox)
    earlier_pending = select(older.id).where(
        older.license_key == CustomerEmailIdentitySyncOutbox.license_key,
        older.status == "pending",
        or_(
            older.created_at < CustomerEmailIdentitySyncOutbox.created_at,
            and_(
                older.created_at == CustomerEmailIdentitySyncOutbox.created_at,
                older.id < CustomerEmailIdentitySyncOutbox.id,
            ),
        ),
    ).exists()
    return (
        select(CustomerEmailIdentitySyncOutbox)
        .where(
            CustomerEmailIdentitySyncOutbox.status == "pending",
            CustomerEmailIdentitySyncOutbox.next_attempt_at <= now,
            ~earlier_pending,
        )
        .order_by(
            CustomerEmailIdentitySyncOutbox.created_at.asc(),
            CustomerEmailIdentitySyncOutbox.id.asc(),
        )
        .limit(1)
        .with_for_update(skip_locked=True)
    )


async def reconcile_customer_email_identity_outbox(*, batch_size: int = 50) -> dict:
    """Retry verified email changes into PostgreSQL billing records in per-license order."""
    if batch_size < 1 or batch_size > 200:
        raise ValueError("batch_size must be between 1 and 200.")
    now = datetime.now(timezone.utc)
    counts = {"processed": 0, "deferred": 0}
    async with HostingerAsyncSessionLocal() as operational_db:
        for _ in range(batch_size):
            event = (await operational_db.execute(
                _customer_email_identity_outbox_claim_statement(now)
            )).scalar_one_or_none()
            if event is None:
                break
            event_id = event.id
            try:
                # Email addresses are not globally unique identifiers. Resolve the
                # canonical license and scope the billing-history rewrite to that
                # tenant so a shared/previously-used email cannot cross-update accounts.
                async with AsyncSessionLocal() as licensing_db:
                    canonical_license = await licensing_db.scalar(
                        _customer_email_identity_license_lock_query(event.license_key)
                    )
                    if canonical_license is None:
                        raise RuntimeError("LicenseReferenceUnavailable")
                    # Recreate missing mirror rows in this transaction first.
                    # This closes the race where backfill could insert a row after
                    # the lock query and a worker could mirror the old recipient.
                    await licensing_db.execute(
                        _customer_email_identity_ensure_billing_outbox_statement(
                            canonical_license.id, event.old_email, datetime.now(timezone.utc)
                        )
                    )
                    # Lock every related outbox row next, matching the billing
                    # worker's outbox -> source-event order. If a delivery already
                    # read the old recipient, wait for it to finish, then remove its
                    # completed marker before changing the canonical email. Pending
                    # rows remain queued and will mirror the new recipient.
                    await licensing_db.execute(
                        _customer_email_identity_billing_outbox_lock_statement(
                            canonical_license.id, event.old_email
                        )
                    )
                    await licensing_db.execute(
                        _customer_email_identity_completed_billing_outbox_cleanup_statement(
                            canonical_license.id, event.old_email
                        )
                    )
                    await licensing_db.execute(_customer_email_identity_update_statement(
                        canonical_license.id, event.old_email, event.new_email
                    ))
                    await licensing_db.commit()
                event.status = "completed"
                event.processed_at = datetime.now(timezone.utc)
                event.last_error = None
                await operational_db.commit()
                counts["processed"] += 1
            except Exception as exc:
                await operational_db.rollback()
                # Re-read after rollback; the row lock is released and a retry is
                # scheduled with capped exponential backoff.
                retry_event = await operational_db.get(CustomerEmailIdentitySyncOutbox, event_id)
                if retry_event is not None:
                    retry_event.attempts = _next_outbox_attempt_count(retry_event.attempts)
                    retry_event.last_error = type(exc).__name__[:120]
                    delay = _outbox_retry_delay_seconds(retry_event.attempts)
                    retry_event.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
                    await operational_db.commit()
                counts["deferred"] += 1
                logger.warning(
                    "Customer email identity sync deferred (event_id=%s, error_type=%s)",
                    event_id, type(exc).__name__,
                )
    return counts


def _billing_mirror_source_event_query(event_id: str):
    """Build a row-locking read so mirror retries cannot overwrite newer webhook state."""
    return (
        select(PaymentWebhookEvent)
        .where(PaymentWebhookEvent.event_id == event_id)
        .with_for_update()
    )


def _billing_mirror_outbox_claim_statement(now: datetime):
    """Claim only the oldest pending billing event for each canonical license.

    A deferred earlier event remains an ordering barrier until it is delivered
    or discarded. Events for other licenses remain independently claimable.
    """
    current_event = aliased(PaymentWebhookEvent)
    earlier_outbox = aliased(BillingMirrorSyncOutbox)
    earlier_event = aliased(PaymentWebhookEvent)
    earlier_pending = (
        select(earlier_outbox.event_id)
        .select_from(earlier_outbox)
        .join(earlier_event, earlier_event.event_id == earlier_outbox.event_id)
        .where(
            earlier_event.license_id == current_event.license_id,
            earlier_outbox.status == "pending",
            or_(
                earlier_outbox.created_at < BillingMirrorSyncOutbox.created_at,
                and_(
                    earlier_outbox.created_at == BillingMirrorSyncOutbox.created_at,
                    earlier_outbox.event_id < BillingMirrorSyncOutbox.event_id,
                ),
            ),
        )
        .correlate(current_event, BillingMirrorSyncOutbox)
        .exists()
    )
    return (
        select(BillingMirrorSyncOutbox)
        .outerjoin(
            current_event,
            current_event.event_id == BillingMirrorSyncOutbox.event_id,
        )
        .where(
            BillingMirrorSyncOutbox.status == "pending",
            BillingMirrorSyncOutbox.next_attempt_at <= now,
            or_(current_event.license_id.is_(None), ~earlier_pending),
        )
        .order_by(
            BillingMirrorSyncOutbox.created_at.asc(),
            BillingMirrorSyncOutbox.event_id.asc(),
        )
        .limit(1)
        .with_for_update(skip_locked=True, of=BillingMirrorSyncOutbox)
    )


async def reconcile_billing_mirror_outbox(*, batch_size: int = 50) -> dict:
    """Retry canonical PostgreSQL billing events into Hostinger in per-license order."""
    if batch_size < 1 or batch_size > 200:
        raise ValueError("batch_size must be between 1 and 200.")
    now = datetime.now(timezone.utc)
    counts = {"processed": 0, "deferred": 0, "discarded": 0, "recovered": 0}
    async with AsyncSessionLocal() as licensing_db:
        # A webhook may commit its canonical event and then lose both the direct
        # mirror write and the outbox insert. Recreate those queue rows from the
        # canonical table before claiming work; this is bounded and idempotent.
        counts["recovered"] = await _backfill_missing_billing_mirror_outbox(
            licensing_db, now=now, batch_size=batch_size
        )
        for _ in range(batch_size):
            item = (await licensing_db.execute(
                _billing_mirror_outbox_claim_statement(now)
            )).scalar_one_or_none()
            if item is None:
                break
            event_id = item.event_id
            try:
                event = (await licensing_db.execute(
                    _billing_mirror_source_event_query(event_id)
                )).scalar_one_or_none()
                if event is None or event.license_id is None:
                    await licensing_db.delete(item)
                    await licensing_db.commit()
                    counts["discarded"] += 1
                    continue
                license_key = await licensing_db.scalar(
                    select(SoftwareLicense.license_key).where(SoftwareLicense.id == event.license_id)
                )
                if not license_key:
                    raise RuntimeError("LicenseReferenceUnavailable")
                if HostingerAsyncSessionLocal is None:
                    raise RuntimeError("HostingerUnavailable")
                async with HostingerAsyncSessionLocal() as operational_db:
                    stored = await operational_db.get(CustomerBillingEvent, event_id)
                    if stored is None:
                        operational_db.add(CustomerBillingEvent(
                            event_id=event_id,
                            license_key=license_key,
                            recipient_email=(event.recipient_email or "")[:254],
                            status=(event.status or "unknown")[:40],
                            transaction_id=event.transaction_id,
                            subscription_id=event.subscription_id,
                            paddle_customer_id=event.paddle_customer_id,
                            created_at=event.created_at,
                            updated_at=event.updated_at,
                        ))
                    else:
                        stored.license_key = license_key
                        stored.recipient_email = (event.recipient_email or "")[:254]
                        stored.status = (event.status or "unknown")[:40]
                        stored.transaction_id = event.transaction_id
                        stored.subscription_id = event.subscription_id
                        stored.paddle_customer_id = event.paddle_customer_id
                        stored.updated_at = event.updated_at
                    await operational_db.commit()
                processed_at = datetime.now(timezone.utc)
                event_updated_at = event.updated_at
                if event_updated_at is not None and event_updated_at.tzinfo is None:
                    event_updated_at = event_updated_at.replace(tzinfo=timezone.utc)
                event.billing_mirror_synced_at = max(processed_at, event_updated_at or processed_at)
                _mark_billing_mirror_outbox_completed(item, processed_at)
                await licensing_db.commit()
                counts["processed"] += 1
            except Exception as exc:
                await licensing_db.rollback()
                retry = await licensing_db.get(BillingMirrorSyncOutbox, event_id)
                if retry is not None:
                    retry.attempts = _next_outbox_attempt_count(retry.attempts)
                    retry.last_error = type(exc).__name__[:120]
                    delay = _outbox_retry_delay_seconds(retry.attempts)
                    retry.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
                    await licensing_db.commit()
                counts["deferred"] += 1
                logger.warning(
                    "Billing mirror retry deferred (event_id_hash=%s, error_type=%s)",
                    __import__("hashlib").sha256(event_id.encode()).hexdigest()[:12],
                    type(exc).__name__,
                )
        # Bound completed-record retention independently of pending delivery.
        cutoff = now - timedelta(days=90)
        expired_ids = list((await licensing_db.execute(
            select(BillingMirrorSyncOutbox.event_id)
            .where(
                BillingMirrorSyncOutbox.status == "completed",
                BillingMirrorSyncOutbox.processed_at < cutoff,
            )
            .order_by(BillingMirrorSyncOutbox.processed_at.asc())
            .limit(500)
        )).scalars().all())
        if expired_ids:
            await licensing_db.execute(
                delete(BillingMirrorSyncOutbox).where(BillingMirrorSyncOutbox.event_id.in_(expired_ids))
            )
            await licensing_db.commit()
    return counts


async def cleanup_expired_customer_auth_records(*, batch_size: int = 500) -> dict:
    """Bounded retention cleanup for authentication records and completed sync events."""
    if batch_size < 1 or batch_size > 2000:
        raise ValueError("batch_size must be between 1 and 2000.")
    now = datetime.now(timezone.utc)
    outbox_retention_cutoff = now - timedelta(days=90)
    challenge_expiry_cutoff = now - timedelta(days=7)
    challenge_retention_cutoff = now - timedelta(days=30)
    session_retention_cutoff = now - timedelta(days=30)
    counts = {"login_challenges_deleted": 0, "email_change_challenges_deleted": 0, "sessions_deleted": 0, "email_identity_outbox_deleted": 0}
    async with HostingerAsyncSessionLocal() as operational_db:
        try:
            cleanup_targets = (
                (CustomerLoginChallenge, CustomerLoginChallenge.id, or_(CustomerLoginChallenge.expires_at < challenge_expiry_cutoff, CustomerLoginChallenge.consumed_at < challenge_retention_cutoff), "login_challenges_deleted"),
                (CustomerEmailChangeChallenge, CustomerEmailChangeChallenge.id, or_(CustomerEmailChangeChallenge.expires_at < challenge_expiry_cutoff, CustomerEmailChangeChallenge.consumed_at < challenge_retention_cutoff), "email_change_challenges_deleted"),
                (CustomerSession, CustomerSession.token_hash, or_(CustomerSession.expires_at < session_retention_cutoff, CustomerSession.revoked_at < session_retention_cutoff), "sessions_deleted"),
                (CustomerEmailIdentitySyncOutbox, CustomerEmailIdentitySyncOutbox.id, (CustomerEmailIdentitySyncOutbox.status == "completed") & (CustomerEmailIdentitySyncOutbox.processed_at < outbox_retention_cutoff), "email_identity_outbox_deleted"),
            )
            for model, key_column, condition, count_key in cleanup_targets:
                identifiers = list((await operational_db.execute(select(key_column).where(condition).order_by(key_column).limit(batch_size))).scalars().all())
                if identifiers:
                    result = await operational_db.execute(delete(model).where(key_column.in_(identifiers)))
                    counts[count_key] = max(0, int(result.rowcount or 0))
            await operational_db.commit()
        except Exception:
            await operational_db.rollback()
            raise
    return counts

async def process_scan_queue(*, max_jobs: int = 1, worker_id: str | None = None) -> dict:
    if max_jobs < 1 or max_jobs > 10:
        raise ValueError("max_jobs must be between 1 and 10.")
    worker_id = worker_id or f"vercel-{uuid.uuid4().hex[:24]}"
    await ensure_scan_worker_schema()
    import asyncio

    lifecycle_sync = {"status": "completed", "processed": 0, "deferred": 0}
    try:
        lifecycle_sync.update(await reconcile_customer_lifecycle_outbox())
    except Exception as exc:
        lifecycle_sync = {"status": "deferred", "error_type": type(exc).__name__}
        logger.warning("Customer lifecycle reconciliation failed (error_type=%s)", type(exc).__name__)

    identity_sync = {"status": "completed", "processed": 0, "deferred": 0}
    try:
        identity_sync.update(await reconcile_customer_email_identity_outbox())
    except Exception as exc:
        identity_sync = {"status": "deferred", "error_type": type(exc).__name__}
        logger.warning("Customer email identity reconciliation failed (error_type=%s)", type(exc).__name__)

    billing_mirror_sync = {"status": "completed", "processed": 0, "deferred": 0, "discarded": 0}
    try:
        billing_mirror_sync.update(await reconcile_billing_mirror_outbox())
    except Exception as exc:
        billing_mirror_sync = {"status": "deferred", "error_type": type(exc).__name__}
        logger.warning("Billing mirror reconciliation failed (error_type=%s)", type(exc).__name__)

    cleanup = {"status": "completed"}
    try:
        cleanup.update(await cleanup_expired_customer_auth_records())
    except Exception as exc:
        # Authentication housekeeping must not take the scan queue offline.
        cleanup = {"status": "deferred", "error_type": type(exc).__name__}
        logger.warning("Customer authentication retention cleanup failed (error_type=%s)", type(exc).__name__)

    async def _run_slot(slot: int):
        return await process_one_scan(f"{worker_id}-{slot}")

    slot_results = await asyncio.gather(
        *(_run_slot(slot) for slot in range(max_jobs)),
        return_exceptions=True,
    )
    outcomes = []
    slot_errors = 0
    for slot, result in enumerate(slot_results):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, Exception):
            slot_errors += 1
            logger.error(
                "Scan worker slot failed (slot=%s, error_type=%s)",
                slot,
                type(result).__name__,
            )
            outcomes.append({
                "status": "worker_error",
                "error_code": type(result).__name__.upper(),
            })
        else:
            outcomes.append(result)

    # If every slot failed before it could report idle/work, surface a failed
    # cycle so the HTTP scheduler can retry instead of acknowledging a dead poll.
    if slot_errors == max_jobs:
        raise RuntimeError("All scan worker slots failed before producing outcomes.")

    reported = [item for item in outcomes if item["status"] != "idle"]
    claimed = [item for item in reported if item["status"] != "worker_error"]
    return {
        "worker_id": worker_id,
        "slot_errors": slot_errors,
        "authentication_cleanup": cleanup,
        "customer_email_identity_sync": identity_sync,
        "customer_lifecycle_sync": lifecycle_sync,
        "billing_mirror_sync": billing_mirror_sync,
        "claimed_slots": len(claimed),
        "processed": sum(1 for item in claimed if item["status"] == "completed"),
        "outcomes": reported,
    }
