import asyncio
import math
import ipaddress
import hashlib
import html as html_lib
import hmac
import secrets
import time
import logging
import os
import json
import io
import zipfile
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from email_service import (
    configured_smtp_port as _configured_smtp_port,
    send_email as _send_email_message,
    smtp_configuration_status as _smtp_configuration_status,
)
from pathlib import Path
from datetime import datetime, timezone, timedelta
import re
from urllib.parse import urlsplit

# Configure credential redaction before importing application or framework modules,
# because imports can emit logs as a side effect.
logging.basicConfig(level=logging.INFO)
from log_safety import CredentialRedactionFilter

_redaction_filter = CredentialRedactionFilter()
_seen_handlers = set()
for _logger in [logging.getLogger(), *[
    item for item in logging.Logger.manager.loggerDict.values()
    if isinstance(item, logging.Logger)
]]:
    for _handler in _logger.handlers:
        if id(_handler) not in _seen_handlers:
            _handler.addFilter(_redaction_filter)
            _seen_handlers.add(id(_handler))

from fastapi import FastAPI, Depends, HTTPException, Query, Response, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import Base, get_async_db
from scan_api import router as scan_router
from admin_scan_api import router as admin_scan_router
from scan_worker_api import router as scan_worker_router
from wordpress_identity_api import router as wordpress_identity_router
from ecommerce_agent import UniversalEcommerceAgent, LeadDossier
from models import SoftwareLicense, APIKey, AuditLead, AuditQuotaReservation, AuditReport, PaymentWebhookEvent, PublicContactRequestNonce, SaaSOperationEvent, CustomerLifecycleSyncOutbox, BillingMirrorSyncOutbox
from outbox_retry import outbox_retry_delay_seconds, next_outbox_attempt_count
from auth import verify_license_or_api_key, verify_customer_account, verify_account_credentials_for_key_revocation, verify_customer_account_for_management, verify_customer_account_for_usage, get_customer_session_credentials
from quota import reserve_audit_slot, release_audit_reservation
from audit_checks import AuditCheckResult, AuditFinding, CheckOutcome, MAX_RESPONSE_BYTES, USER_AGENT, run_phase_one_checks
from browser_audit_client import BrowserAuditUnavailable, browser_audit_configured, run_browser_audit
from report_generator import render_audit_pdf
from crawl_checks import run_bounded_site_crawl
from conversion_checks import run_conversion_paid_traffic_checks
from coverage_manifest import build_coverage_manifest
from unavailable_checks import append_unavailable_check_outcomes
from plan_features import plan_features
from hostinger_database import get_hostinger_db, get_optional_hostinger_db, HostingerBase, HostingerAsyncSessionLocal
from hostinger_storage import HostingerStorageError, storage_configured, storage_configuration_valid, upload_report, download_file, delete_file, upload_logo
from hostinger_models import PlatformSetting, CustomerReportFile, CustomerAccount, CustomerLoginThrottle, CustomerEmailChangeThrottle, CustomerLoginChallenge, CustomerSession, CustomerEmailChangeChallenge, CustomerBranding, CustomerBrandingLogoCleanup, WordPressInstallation, CustomerUsageEvent, CustomerActivityEvent, WebsiteScanResult, ScanEvidenceFile, AdminCustomerNote, AdminActionLog, CustomerBillingEvent, CustomerEmailIdentitySyncOutbox, OperationalDiagnosticEvent, WordPressSiteLinkChallenge, AgencyAccount, AgencyClientWorkspace, AgencyClientWebsite, AgencyTeamMember, AgencyWorkspaceAccess, AgencyUsageEvent, AgencyTeamLoginChallenge, AgencyTeamSession, AgencyWebsiteConnectChallenge, ScanBatch, WebsiteScanJob
from report_retention import (
    get_report_retention_days as _shared_report_retention_days,
    report_retention_days_from_environment as _shared_report_retention_days_from_environment,
)
from scan_evidence import (
    add_private_screenshot_links,
    available_evidence,
    cleanup_expired_scan_evidence,
    is_evidence_id,
    render_scan_result_pdf,
)

logger = logging.getLogger("audit_service")


async def _queue_brand_logo_cleanup(operational_db, license_key: str, storage_key: str | None) -> None:
    """Persist detached logo keys so transient storage failures can be retried safely."""
    if not storage_key:
        return
    from sqlalchemy import select
    existing = await operational_db.scalar(select(CustomerBrandingLogoCleanup).where(
        CustomerBrandingLogoCleanup.storage_key == storage_key
    ))
    if existing is None:
        operational_db.add(CustomerBrandingLogoCleanup(
            id=secrets.token_urlsafe(24),
            license_key=license_key,
            storage_key=storage_key,
            attempts=0,
            created_at=datetime.now(timezone.utc),
        ))

MAX_ACTIVE_WORDPRESS_SITES_PER_LICENSE = 1


def _queue_customer_lifecycle_projection(db, license_obj, was_active: bool, now: datetime | None = None) -> bool:
    """Queue Hostinger projection using effective access, including license expiry."""
    is_active = _license_is_current(license_obj, now)
    if bool(was_active) == is_active:
        return False
    queued_at = now or datetime.now(timezone.utc)
    db.add(CustomerLifecycleSyncOutbox(
        id=secrets.token_urlsafe(24),
        license_key=license_obj.license_key,
        action="reactivate" if is_active else "suspend",
        status="pending",
        attempts=0,
        next_attempt_at=queued_at,
        created_at=queued_at,
    ))
    return True


def _license_expiry_allows_reactivation(license_obj, now: datetime | None = None) -> bool:
    """Prevent an admin reactivation from granting access beyond a license expiry."""
    if license_obj is None:
        return False
    expires_at = license_obj.expires_at
    if expires_at is None:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > (now or datetime.now(timezone.utc))


def _license_is_current(license_obj, now: datetime | None = None) -> bool:
    """Return true only for an active, non-expired licensing record."""
    if license_obj is None or not bool(license_obj.is_active):
        return False
    expires_at = license_obj.expires_at
    if expires_at is None:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > (now or datetime.now(timezone.utc))


def _ensure_wordpress_site_capacity(active_count: int, existing_is_active: bool) -> None:
    """Enforce one active store per license while allowing same-site refreshes."""
    if active_count >= MAX_ACTIVE_WORDPRESS_SITES_PER_LICENSE and not existing_is_active:
        raise HTTPException(
            status_code=409,
            detail="This license already has a connected WordPress site. Disconnect it before connecting another site.",
        )


def _normalize_wordpress_registration_url(raw_url: str) -> tuple[str, str]:
    """Validate and canonicalize a standard-port HTTPS WordPress site URL."""
    try:
        parsed = urlsplit(raw_url.strip())
        port = parsed.port
        hostname = parsed.hostname
    except ValueError:
        raise HTTPException(status_code=422, detail="WordPress site URL is malformed.") from None
    if parsed.scheme.lower() != "https" or not hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=422, detail="WordPress site URL must be a valid HTTPS URL.")
    if parsed.query or parsed.fragment or len(hostname) > 253:
        raise HTTPException(status_code=422, detail="WordPress site URL contains unsupported components.")
    if port not in (None, 443):
        raise HTTPException(status_code=422, detail="WordPress site URL must use the standard HTTPS port.")
    try:
        host = hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        raise HTTPException(status_code=422, detail="WordPress site hostname is invalid.") from None
    labels = host.split(".")
    if (
        len(host) > 253
        or any(
            not label
            or len(label) > 63
            or not label[0].isalnum()
            or not label[-1].isalnum()
            or not re.fullmatch(r"[a-z0-9-]+", label)
            for label in labels
        )
    ):
        raise HTTPException(status_code=422, detail="WordPress site hostname is invalid.")
    path = parsed.path.rstrip("/")
    site_url = f"https://{host}{path}/" if path else f"https://{host}/"
    return site_url, host


def _report_retention_days() -> int:
    """Read the shared retention policy; it is evaluated against each report's original creation time."""
    return _shared_report_retention_days_from_environment()


async def _get_report_retention_days(operational_db: AsyncSession) -> int:
    """Read the persisted owner policy, falling back to the deployment default before initialization."""
    return await _shared_report_retention_days(operational_db)


def _report_expires_at(report: AuditReport, retention_days: int) -> datetime:
    created_at = report.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at + timedelta(days=retention_days)


def _report_pdf_available(report: AuditReport, retention_days: int, now: datetime | None = None) -> bool:
    current = now or datetime.now(timezone.utc)
    if report.pdf_deleted_at is not None or _report_expires_at(report, retention_days) <= current:
        return False
    return bool(report.storage_key or report.pdf_bytes is not None)


async def _read_report_pdf(report: AuditReport, retention_days: int) -> bytes:
    """Read a legacy PostgreSQL-linked report while its retention window is active."""
    if not _report_pdf_available(report, retention_days):
        raise HTTPException(
            status_code=410,
            detail="This PDF has expired or is no longer available. The report history remains in your dashboard.",
        )
    if report.storage_key:
        try:
            return await asyncio.to_thread(
                download_file, report.storage_key, report.pdf_sha256
            )
        except HostingerStorageError as exc:
            logger.error("Legacy report storage read failed (error_type=%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail="Report file storage is temporarily unavailable.") from None
    if report.pdf_bytes is not None:
        return bytes(report.pdf_bytes)
    raise HTTPException(status_code=410, detail="The report PDF is no longer available.")


def _report_file_expiry(created_at: datetime, retention_days: int) -> datetime:
    created = created_at.replace(tzinfo=timezone.utc) if created_at.tzinfo is None else created_at
    return created + timedelta(days=retention_days)


def _customer_report_file_available(report_file: CustomerReportFile, now: datetime | None = None) -> bool:
    current = now or datetime.now(timezone.utc)
    expires_at = report_file.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return bool(report_file.storage_key and report_file.deleted_at is None
                and (expires_at is None or expires_at > current))


async def _read_customer_report_file(report_file: CustomerReportFile) -> bytes:
    """Read a customer-owned PDF from Hostinger private storage, checking expiry and integrity."""
    if not _customer_report_file_available(report_file):
        raise HTTPException(
            status_code=410,
            detail="This PDF has expired or is no longer available. The report history remains in your dashboard.",
        )
    try:
        return await asyncio.to_thread(download_file, report_file.storage_key, report_file.pdf_sha256)
    except HostingerStorageError as exc:
        logger.error("Customer report storage read failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Report file storage is temporarily unavailable.") from None

async def _compensate_customer_report_upload(
    operational_db: AsyncSession,
    report_file_data: dict,
) -> None:
    """Delete a failed audit's PDF, or retain an immediately-expiring retry pointer."""
    await operational_db.rollback()
    storage_key = report_file_data["storage_key"]
    try:
        await asyncio.to_thread(delete_file, storage_key)
    except HostingerStorageError as exc:
        logger.error("Report upload compensation delete failed (error_type=%s)", type(exc).__name__)
        try:
            existing = await operational_db.get(CustomerReportFile, report_file_data["id"])
            if existing is None:
                recovery_data = dict(report_file_data)
                recovery_data["expires_at"] = datetime.now(timezone.utc)
                operational_db.add(CustomerReportFile(**recovery_data))
            else:
                existing.expires_at = datetime.now(timezone.utc)
            await operational_db.commit()
        except Exception as recovery_exc:
            await operational_db.rollback()
            logger.error("Retryable report cleanup pointer could not be persisted (error_type=%s)", type(recovery_exc).__name__)
        return

    try:
        existing = await operational_db.get(CustomerReportFile, report_file_data["id"])
        if existing is not None:
            await operational_db.delete(existing)
        await operational_db.commit()
    except Exception as cleanup_exc:
        await operational_db.rollback()
        logger.error("Compensated report metadata cleanup failed (error_type=%s)", type(cleanup_exc).__name__)


app = FastAPI(
    title="AI E-Commerce Audit Engine - Commercial Edition",
    description="Ecommerce Audit Agent SaaS API for Starter, Pro, and Business customers.",
    swagger_ui_parameters={"persistAuthorization": True}
)

agent = UniversalEcommerceAgent()
app.include_router(scan_router)
app.include_router(scan_worker_router)
app.include_router(admin_scan_router)
app.include_router(wordpress_identity_router)


@app.middleware("http")
async def apply_response_security_headers(request: Request, call_next):
    """Apply baseline browser protections and prevent caching authenticated/private responses."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")

    private_paths = (
        "/api/v1/admin/",
        "/api/v1/account/",
        "/api/v1/reports",
        "/admin",
        "/app",
    )
    # Checkout URLs may carry a short-lived Paddle transaction identifier in the
    # query string. Do not let browsers or shared caches retain that launch URL.
    if request.url.path == "/checkout" or request.url.path.startswith(private_paths):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
    return response



class WordPressSiteRegister(BaseModel):
    site_url: str = Field(..., min_length=8, max_length=2048)
    admin_email: str = Field(..., min_length=3, max_length=254)
    wordpress_version: str = Field(default="", max_length=30)
    woocommerce_version: str = Field(default="", max_length=30)
    plugin_version: str = Field(..., min_length=1, max_length=30)


class WordPressInstallationAction(BaseModel):
    site_id: str = Field(..., min_length=20, max_length=64)


class ReportEmailRequest(BaseModel):
    # Bound untrusted request data before the route performs DB lookup or SMTP work.
    recipient_email: str = Field(..., min_length=3, max_length=254)
    recipient_confirmed: bool = False


class PublicContactRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    email: str = Field(..., min_length=3, max_length=254)
    subject: str = Field(..., min_length=1, max_length=160)
    message: str = Field(..., min_length=15, max_length=6000)


class AdminAgencyStatusUpdate(BaseModel):
    status: str = Field(..., pattern="^(active|suspended)$")


def _is_valid_agency_team_email(value: str) -> bool:
    """Accept a conservative unquoted email form and reject control/special separators."""
    pattern = r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?(?:\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+"
    return bool(re.fullmatch(pattern, value, flags=re.IGNORECASE))


class AgencyTeamInviteCreate(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    role: str = Field(default="analyst", pattern="^(admin|analyst|viewer)$")
    workspace_ids: list[str] = Field(default_factory=list, max_length=200)


class AgencyTeamMemberRoleUpdate(BaseModel):
    role: str = Field(..., pattern="^(admin|analyst|viewer)$")


class AgencyWorkspaceAccessUpdate(BaseModel):
    role: str = Field(default="viewer", pattern="^(admin|analyst|viewer)$")


class AgencyTeamLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)


class AgencyTeamLoginVerify(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    code: str = Field(..., min_length=6, max_length=6)


class AgencyTeamScanSubmission(BaseModel):
    urls: list[str] = Field(..., min_length=1, max_length=1000)
    request_id: str = Field(..., min_length=8, max_length=128)


class AgencyInvitationAccept(BaseModel):
    token: str = Field(..., min_length=32, max_length=200)


class AgencyClientWorkspaceCreate(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=160)
    external_reference: str | None = Field(default=None, max_length=120)


class AgencyClientWorkspaceUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=160)
    status: str | None = Field(default=None, pattern="^(active|archived)$")


class WhiteLabelBrandingUpdate(BaseModel):
    brand_name: str = Field(..., min_length=1, max_length=100)
    logo_url: str | None = Field(default=None, max_length=2048)
    primary_color: str = Field(default="#155a8a", min_length=7, max_length=7)


class AccountProfileUpdate(BaseModel):
    """Customer-editable account display name; billing identity stays with the payment provider."""
    client_name: str = Field(..., min_length=1, max_length=255)


class AccountLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)


class AccountLoginVerify(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    code: str = Field(..., min_length=6, max_length=6)


class AccountEmailChangeRequest(BaseModel):
    new_email: str = Field(..., min_length=3, max_length=254)


class AccountEmailChangeVerify(BaseModel):
    challenge_id: str = Field(..., min_length=20, max_length=64)
    code: str = Field(..., min_length=6, max_length=6)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title=app.title,
        version="1.0.0",
        description=app.description,
        routes=app.routes,
    )
    openapi_schema["components"]["securitySchemes"] = {
        "APIKeyAuth": {
            "type": "apiKey",
            "in": "header",
            "name": "X-API-Key",
            "description": "Enter your X-API-Key"
        },
        "LicenseKeyAuth": {
            "type": "apiKey",
            "in": "header",
            "name": "X-License-Key",
            "description": "Enter your X-License-Key"
        },
        "CustomerSessionAuth": {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "opaque session token",
            "description": "Passwordless customer account session"
        }
    }
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi


@app.get("/", include_in_schema=False)
@app.get("/pricing", include_in_schema=False)
async def public_marketing_site():
    """Serve the public marketing, package comparison, and purchase entry point."""
    return FileResponse(Path(__file__).resolve().parent / "marketing.html")


@app.get("/agency", include_in_schema=False)
async def agency_team_portal():
    """Serve the separate, least-privilege agency team member workspace."""
    return FileResponse(Path(__file__).resolve().parent / "agency_portal.html")


@app.get("/health-check")
async def health_check(
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession | None = Depends(get_optional_hostinger_db),
):
    """Check licensing/audit PostgreSQL and SaaS operational MySQL independently."""
    from sqlalchemy import ForeignKeyConstraint, PrimaryKeyConstraint, UniqueConstraint

    def mapped_indexes(tables, postgres: bool) -> set[tuple[str, str]]:
        required = {
            (table.name, index.name)
            for table in tables
            for index in table.indexes
            if index.name
        }
        required.update(
            (table.name, constraint.name)
            for table in tables
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint) and constraint.name
        )
        for table in tables:
            if table.primary_key.columns:
                primary_name = table.primary_key.name or (
                    f"{table.name}_pkey" if postgres else "PRIMARY"
                )
                required.add((table.name, primary_name))
        return required

    def mapped_foreign_keys(tables) -> set[tuple]:
        required = set()
        for table in tables:
            for constraint in table.constraints:
                if not isinstance(constraint, ForeignKeyConstraint):
                    continue
                elements = list(constraint.elements)
                if not elements:
                    continue
                required.add((
                    table.name,
                    tuple(element.parent.name for element in elements),
                    constraint.referred_table.name,
                    tuple(element.column.name for element in elements),
                ))
        return required

    def observed_foreign_keys(rows) -> set[tuple]:
        grouped = {}
        for table_name, constraint_name, column_name, referenced_table, referenced_column, ordinal in rows:
            group = grouped.setdefault(
                (table_name, constraint_name),
                {"columns": [], "referenced_table": referenced_table, "referenced_columns": []},
            )
            group["columns"].append((ordinal, column_name))
            group["referenced_columns"].append((ordinal, referenced_column))
        return {
            (
                table_name,
                tuple(column for _, column in sorted(group["columns"])),
                group["referenced_table"],
                tuple(column for _, column in sorted(group["referenced_columns"])),
            )
            for (table_name, _), group in grouped.items()
        }
    licensing_tables = {
        "software_licenses",
        "api_keys",
        "audit_leads",
        "audit_quota_reservations",
        "audit_reports",
        "saas_plan_packages",
        "payment_webhook_events",
        "customer_lifecycle_sync_outbox",
        "billing_mirror_sync_outbox",
        "public_contact_request_nonces",
        "saas_operation_events",
    }
    licensing_connected = False
    operational_connected = None
    licensing_ready = None
    operational_ready = None
    active_database = "licensing"
    pg_missing_tables = []
    pg_missing_columns = {}
    pg_missing_indexes = []
    pg_missing_foreign_keys = []
    mysql_missing_tables = []
    mysql_missing_columns = {}
    mysql_missing_indexes = []
    mysql_missing_foreign_keys = []
    try:
        pg_ping = await db.execute(text("SELECT 1"))
        licensing_connected = True
        pg_table_result = await db.execute(text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema()"
        ))
        pg_existing_tables = set(pg_table_result.scalars().all())
        pg_missing_tables = sorted(licensing_tables - pg_existing_tables)
        pg_missing_columns = {}
        pg_missing_indexes = []

        if not pg_missing_tables:
            pg_column_result = await db.execute(text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema()"
            ))
            pg_existing_columns = {
                (row[0], row[1]) for row in pg_column_result.all()
            }
            pg_missing_columns = {
                table_name: sorted(
                    column.name
                    for column in Base.metadata.tables[table_name].columns
                    if (table_name, column.name) not in pg_existing_columns
                )
                for table_name in sorted(licensing_tables)
            }
            pg_missing_columns = {
                name: columns for name, columns in pg_missing_columns.items() if columns
            }

            licensing_metadata = [Base.metadata.tables[name] for name in licensing_tables]
            pg_index_result = await db.execute(text(
                "SELECT tablename, indexname FROM pg_indexes WHERE schemaname = current_schema()"
            ))
            pg_existing_indexes = {(row[0], row[1]) for row in pg_index_result.all()}
            pg_required_indexes = mapped_indexes(licensing_metadata, postgres=True)
            pg_required_indexes.add(("saas_plan_packages", "uq_saas_plan_packages_paddle_price_id"))
            pg_missing_indexes = sorted(pg_required_indexes - pg_existing_indexes)

            pg_fk_result = await db.execute(text("""
                SELECT source.relname AS table_name, constraint_row.conname AS constraint_name,
                       source_column.attname AS column_name,
                       target.relname AS referenced_table_name,
                       target_column.attname AS referenced_column_name,
                       key_columns.ordinality
                FROM pg_constraint AS constraint_row
                JOIN pg_class AS source ON source.oid = constraint_row.conrelid
                JOIN pg_namespace AS source_schema ON source_schema.oid = source.relnamespace
                JOIN pg_class AS target ON target.oid = constraint_row.confrelid
                CROSS JOIN LATERAL unnest(constraint_row.conkey, constraint_row.confkey)
                    WITH ORDINALITY AS key_columns(source_attnum, target_attnum, ordinality)
                JOIN pg_attribute AS source_column
                  ON source_column.attrelid = constraint_row.conrelid
                 AND source_column.attnum = key_columns.source_attnum
                JOIN pg_attribute AS target_column
                  ON target_column.attrelid = constraint_row.confrelid
                 AND target_column.attnum = key_columns.target_attnum
                WHERE constraint_row.contype = 'f'
                  AND source_schema.nspname = current_schema()
            """))
            pg_observed_foreign_keys = observed_foreign_keys(pg_fk_result.all())
            pg_required_foreign_keys = mapped_foreign_keys(licensing_metadata)
            pg_missing_foreign_keys = sorted(pg_required_foreign_keys - pg_observed_foreign_keys)

        licensing_ready = not (
            pg_missing_tables or pg_missing_columns or pg_missing_indexes or pg_missing_foreign_keys
        )

        active_database = "operational"
        if operational_db is None:
            operational_connected = False
            raise RuntimeError("Hostinger operational database is not configured.")
        operational_connected = False
        mysql_ping = await operational_db.execute(text("SELECT 1"))
        operational_connected = True
        mysql_table_result = await operational_db.execute(text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = DATABASE()"
        ))
        mysql_existing_tables = set(mysql_table_result.scalars().all())
        operational_tables = set(HostingerBase.metadata.tables)
        mysql_missing_tables = sorted(operational_tables - mysql_existing_tables)
        mysql_missing_columns = {}
        mysql_missing_indexes = []

        if not mysql_missing_tables:
            mysql_column_result = await operational_db.execute(text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = DATABASE()"
            ))
            mysql_existing_columns = {
                (row[0], row[1]) for row in mysql_column_result.all()
            }
            mysql_missing_columns = {
                table_name: sorted(
                    column.name
                    for column in HostingerBase.metadata.tables[table_name].columns
                    if (table_name, column.name) not in mysql_existing_columns
                )
                for table_name in sorted(operational_tables)
            }
            mysql_missing_columns = {
                name: columns for name, columns in mysql_missing_columns.items() if columns
            }
            hostinger_metadata = list(HostingerBase.metadata.tables.values())
            mysql_index_result = await operational_db.execute(text(
                "SELECT DISTINCT table_name, index_name FROM information_schema.statistics "
                "WHERE table_schema = DATABASE()"
            ))
            mysql_existing_indexes = {(row[0], row[1]) for row in mysql_index_result.all()}
            mysql_required_indexes = mapped_indexes(hostinger_metadata, postgres=False)
            mysql_missing_indexes = sorted(mysql_required_indexes - mysql_existing_indexes)

            mysql_fk_result = await operational_db.execute(text("""
                SELECT table_name, constraint_name, column_name,
                       referenced_table_name, referenced_column_name, ordinal_position
                FROM information_schema.key_column_usage
                WHERE table_schema = DATABASE()
                  AND referenced_table_name IS NOT NULL
                ORDER BY table_name, constraint_name, ordinal_position
            """))
            mysql_observed_foreign_keys = observed_foreign_keys(mysql_fk_result.all())
            mysql_required_foreign_keys = mapped_foreign_keys(hostinger_metadata)
            mysql_missing_foreign_keys = sorted(mysql_required_foreign_keys - mysql_observed_foreign_keys)

        operational_ready = not (
            mysql_missing_tables or mysql_missing_columns or mysql_missing_indexes or mysql_missing_foreign_keys
        )
        overall_ready = licensing_ready and operational_ready

        if not overall_ready:
            logger.error(
                "Database readiness failed (licensing_missing_tables=%s, licensing_missing_fks=%s, operational_missing_tables=%s, operational_missing_fks=%s)",
                len(pg_missing_tables),
                len(pg_missing_foreign_keys),
                len(mysql_missing_tables),
                len(mysql_missing_foreign_keys),
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "status": "not_ready",
                    "licensing_database": {
                        "engine": "postgresql",
                        "connected": True,
                        "schema_ready": licensing_ready,
                        "missing_tables": pg_missing_tables,
                        "missing_columns": pg_missing_columns,
                        "missing_indexes": pg_missing_indexes,
                        "missing_foreign_keys": pg_missing_foreign_keys,
                    },
                    "operational_database": {
                        "engine": "mysql",
                        "connected": True,
                        "schema_ready": operational_ready,
                        "missing_tables": mysql_missing_tables,
                        "missing_columns": mysql_missing_columns,
                        "missing_indexes": mysql_missing_indexes,
                        "missing_foreign_keys": mysql_missing_foreign_keys,
                    },
                },
            )

        return {
            "status": "success",
            "licensing_database": {
                "engine": "postgresql",
                "connected": True,
                "schema_ready": True,
                "result": pg_ping.scalar(),
            },
            "operational_database": {
                "engine": "mysql",
                "connected": True,
                "schema_ready": True,
                "result": mysql_ping.scalar(),
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Health check failed (database=%s, error_type=%s)",
            active_database,
            type(exc).__name__,
        )
        failed_database = (
            "The Supabase PostgreSQL licensing/audit database is unavailable."
            if active_database == "licensing"
            else "The Hostinger MySQL operational database is unavailable or not configured."
        )
        raise HTTPException(
            status_code=503,
            detail={
                "status": "not_ready",
                "message": failed_database,
                "licensing_database": {
                    "engine": "postgresql",
                    "connected": licensing_connected,
                    "schema_ready": licensing_ready,
                    "missing_tables": pg_missing_tables if licensing_connected else [],
                    "missing_columns": pg_missing_columns if licensing_connected else {},
                    "missing_indexes": pg_missing_indexes if licensing_connected else [],
                },
                "operational_database": {
                    "engine": "mysql",
                    "connected": operational_connected,
                    "schema_ready": operational_ready,
                    "missing_tables": mysql_missing_tables if operational_connected else [],
                    "missing_columns": mysql_missing_columns if operational_connected else {},
                    "missing_indexes": mysql_missing_indexes if operational_connected else [],
                },
            },
        )

def _normalize_request_audit_target(domain: str) -> str:
    """Reject parameterized targets at API boundaries before reserving quota."""
    raw_target = domain.strip()
    candidate_target = raw_target if "://" in raw_target else "https://" + raw_target
    # Query parameters can contain tokens or customer data. API callers must submit
    # a clean public page URL instead of having the service silently change intent.
    if urlsplit(candidate_target).query:
        raise ValueError(
            "Query strings are not accepted for audit targets; submit the public page URL without parameters."
        )
    return agent._normalize_audit_target(domain)


@app.post("/api/v1/audit-lead", response_model=LeadDossier)
@app.post("/api/v1/audit-lead/", response_model=LeadDossier, include_in_schema=False)
async def audit_lead(
    domain: str = Query(..., min_length=1, max_length=255, description="E-commerce store URL/domain"),
    email: str = Query("", max_length=255, description="User email for audit copy"),
    source: str = Query("web_audit", max_length=50, description="Traffic source tag"),
    license_obj: SoftwareLicense = Depends(verify_license_or_api_key),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    # Conversion dossiers are a premium entitlement; reject before quota reservation or provider calls.
    if not plan_features(license_obj.tier)["conversion_dossier"]:
        raise HTTPException(status_code=403, detail="Conversion dossiers require a Pro or Business plan.")
    # Validate and canonicalize before reserving quota or calling any external provider.
    # This keeps rejected input free of billable audit work and avoids inconsistent URL handling.
    try:
        target_url = _normalize_request_audit_target(domain)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    license_id = license_obj.id
    reservation_id = None
    try:
        # Reserve quota in a short transaction. No row lock is held during external API calls.
        reservation_id, reserved_at = await reserve_audit_slot(db, license_id)

        dossier = await agent.process_lead(domain=target_url, user_email=email, source=source)

        db_lead = AuditLead(
            license_id=license_id,
            domain=dossier.audit.domain,
            mobile_score=dossier.audit.mobile_score,
            speed_index_sec=dossier.audit.speed_index_sec,
            contact_email=dossier.contact.email,
            revenue_leak_hypothesis=dossier.pitch.revenue_leak_hypothesis,
            email_subject=dossier.pitch.email_subject,
            email_body=dossier.pitch.email_body,
            source_channel=source,
            # Attribute usage to the month in which its quota slot was reserved.
            created_at=reserved_at,
        )
        db.add(db_lead)
        await db.execute(
            delete(AuditQuotaReservation).where(AuditQuotaReservation.id == reservation_id)
        )
        await db.commit()
        reservation_id = None

        # PostgreSQL owns quota and the canonical lead; Hostinger owns customer
        # usage/activity history. Keep the audit successful if the secondary
        # operational event write is temporarily unavailable.
        try:
            usage_key = f"legacy-audit:{db_lead.id}"
            operational_db.add(CustomerUsageEvent(
                license_key=license_obj.license_key,
                job_id=None,
                event_key=usage_key,
                event_type="audit_completed",
                quantity=1,
                package_tier=license_obj.tier,
                details_json=json.dumps({
                    "audit_lead_id": db_lead.id,
                    "domain": dossier.audit.domain,
                    "source": source[:50],
                }, separators=(",", ":"), ensure_ascii=True),
                created_at=reserved_at,
            ))
            operational_db.add(CustomerActivityEvent(
                license_key=license_obj.license_key,
                actor_email=email.strip().lower()[:254] or None,
                event_type="audit_completed",
                entity_type="audit_lead",
                entity_id=str(db_lead.id),
                details_json=json.dumps({
                    "domain": dossier.audit.domain,
                    "source": source[:50],
                }, separators=(",", ":"), ensure_ascii=True),
                created_at=reserved_at,
            ))
            await operational_db.commit()
        except Exception as history_exc:
            await operational_db.rollback()
            logger.warning(
                "Customer audit history write failed (error_type=%s, audit_lead_id=%s)",
                type(history_exc).__name__,
                db_lead.id,
            )
        return dossier
    except HTTPException as exc:
        await db.rollback()
        if reservation_id is not None:
            try:
                await release_audit_reservation(db, reservation_id)
            except Exception as release_exc:
                logger.error("Failed to release quota reservation (error_type=%s)", type(release_exc).__name__)
        await _record_operation_event(db, "quota_denied" if exc.status_code == 429 else "audit_rejected",
                                      license_id, _safe_diagnostic_host(domain), f"HTTP_{exc.status_code}")
        raise
    except Exception as exc:
        await db.rollback()
        if reservation_id is not None:
            try:
                await release_audit_reservation(db, reservation_id)
            except Exception as release_exc:
                logger.error("Failed to release quota reservation (error_type=%s)", type(release_exc).__name__)
        await _record_operation_event(db, "audit_failed", license_id, _safe_diagnostic_host(domain), type(exc).__name__)
        logger.error("Audit execution failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(
            status_code=500,
            detail="Audit execution failed. Check server logs for diagnostic details."
        )


async def verify_license_with_optional_wordpress_site(
    request: Request,
    license_obj: SoftwareLicense = Depends(verify_license_or_api_key),
    db: AsyncSession = Depends(get_async_db), operational_db: AsyncSession = Depends(get_hostinger_db),
) -> SoftwareLicense:
    """Authenticate normal SaaS clients and additionally enforce a supplied WordPress site identity."""
    site_id = request.headers.get("X-WordPress-Site-ID", "").strip()
    if site_id:
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", site_id):
            raise HTTPException(status_code=403, detail="Invalid WordPress site connection.")
        from sqlalchemy import select
        site = (await operational_db.execute(select(WordPressInstallation.id).where(
            WordPressInstallation.id == site_id,
            WordPressInstallation.license_key == license_obj.license_key,
            WordPressInstallation.status == "active",
        ))).scalar_one_or_none()
        if site is None:
            raise HTTPException(status_code=403, detail="This WordPress site is disconnected or not linked to the authenticated license.")
    return license_obj


@app.post("/api/v1/comprehensive-audit", response_class=Response)
async def comprehensive_audit_pdf(
    domain: str = Query(..., min_length=1, max_length=2048, description="Public website URL or domain"),
    license_obj: SoftwareLicense = Depends(verify_license_with_optional_wordpress_site),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Create an evidence report as a PDF, using the existing license quota."""
    if not plan_features(license_obj.tier)["standard_audits"]:
        raise HTTPException(status_code=403, detail="Standard audits are not included in this plan.")
    try:
        target_url = _normalize_request_audit_target(domain)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if not storage_configured():
        raise HTTPException(status_code=503, detail="Private report storage is not configured; the audit report was not generated.")
    license_id = license_obj.id
    reservation_id = None
    uploaded_storage_key = None
    uploaded_report_file_id = None
    uploaded_report_file_data = None
    try:
        audit_started_at_utc = datetime.now(timezone.utc).isoformat()
        module_statuses = {
            "core_homepage_discovery": "running",
            "pagespeed": "not_started",
            "bounded_crawl": "not_started",
            "conversion_paid_traffic": "not_started",
            "browser_rendered": "not_started",
        }
        reservation_id, reserved_at = await reserve_audit_slot(db, license_id)

        # Run audit families independently. A failure in the phase-one checker must not
        # discard findings from the bounded crawl, conversion checks, or PageSpeed.
        try:
            result = await run_phase_one_checks(target_url)
            module_statuses["core_homepage_discovery"] = "completed"
        except Exception as phase_one_exc:
            module_statuses["core_homepage_discovery"] = "error"
            result = AuditCheckResult(
                target_url=target_url,
                checked_at_utc=datetime.now(timezone.utc).isoformat(),
                findings=[],
                pages_checked=[],
                limitations=[
                    f"Core homepage/discovery checks were unavailable ({type(phase_one_exc).__name__}); other audit families were attempted independently."
                ],
                check_outcomes=[],
            )
            result.check_outcomes.append(CheckOutcome(
                check_id="phase_one.core",
                category="technical_seo",
                page_url=target_url,
                outcome="error",
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="bounded homepage and discovery-file checks",
                evidence=f"The phase-one checker stopped with {type(phase_one_exc).__name__}; no pass or issue is inferred.",
                evidence_ref="phase_one.core",
            ))
            result.findings.append(AuditFinding(
                category="technical_seo",
                title="Core homepage and discovery checks could not be completed",
                status="not_tested",
                severity="info",
                evidence=f"The core checker stopped with {type(phase_one_exc).__name__}; no homepage SEO or discovery-file result is inferred.",
                explanation="The audit will retain results from independent checker families where available. This failure does not imply that the site passed or failed the skipped checks.",
                recommendation="Retry the audit. If the failure persists, review public endpoint availability and the audit service's bounded request logs.",
                verification_steps=["Retry the audit.", "Check the public homepage and robots.txt/sitemap responses independently."],
                source_url=target_url,
            ))
        metrics = None
        module_statuses["pagespeed"] = "running"
        try:
            metrics = await agent.run_audit(target_url)
            module_statuses["pagespeed"] = "completed" if metrics is not None else "unavailable"
        except Exception as pagespeed_exc:
            module_statuses["pagespeed"] = "error"
            result.limitations.append(
                f"Google PageSpeed metrics were unavailable for this run ({type(pagespeed_exc).__name__}); "
                "performance measurements are not inferred and other audit modules continue."
            )

        # Keep the audit modular: a failure in an additional checker must not erase
        # valid results already collected by the core page/discovery checks.
        crawl_completed = False
        conversion_completed = False
        module_statuses["bounded_crawl"] = "running"
        try:
            crawl_findings, crawl_pages, crawl_limitations = await run_bounded_site_crawl(
                target_url, outcome_records=result.check_outcomes
            )
            # A normal return can still mean the homepage was non-HTML/unavailable;
            # count the bounded crawl as completed only when it recorded a page.
            crawl_completed = bool(crawl_pages)
            module_statuses["bounded_crawl"] = "completed" if crawl_completed else "unavailable"
            result.findings.extend(crawl_findings)
            result.pages_checked = list(dict.fromkeys([*result.pages_checked, *crawl_pages]))
            result.limitations.extend(crawl_limitations)
        except Exception as crawl_exc:
            module_statuses["bounded_crawl"] = "error"
            result.check_outcomes.append(CheckOutcome(
                check_id="crawl.bounded_crawl",
                category="crawlability",
                page_url=target_url,
                outcome="error",
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="bounded same-origin crawl",
                evidence=f"The crawler stopped with {type(crawl_exc).__name__}; no page-level pass or issue is inferred.",
                evidence_ref="crawl.bounded_crawl",
            ))
            result.findings.append(AuditFinding(
                category="crawl",
                title="Bounded crawl could not be completed",
                status="not_tested",
                severity="info",
                evidence=f"The optional bounded crawl stopped with {type(crawl_exc).__name__}; no crawl result is inferred.",
                explanation="The core audit may still contain valid homepage and discovery-file observations, but the additional page crawl did not complete.",
                recommendation="Retry the audit and review the site's availability, response limits, and crawl restrictions if the issue persists.",
                verification_steps=["Retry the audit.", "Review the affected public URLs and HTTP responses."],
                source_url=target_url,
            ))
            result.limitations.append(
                f"Bounded same-origin crawl results are unavailable for this run ({type(crawl_exc).__name__}); other completed checks are retained."
            )

        module_statuses["conversion_paid_traffic"] = "running"
        try:
            conversion_findings, conversion_pages, conversion_limitations = await run_conversion_paid_traffic_checks(target_url)
            conversion_completed = True
            module_statuses["conversion_paid_traffic"] = "completed"
            result.findings.extend(conversion_findings)
            result.pages_checked = list(dict.fromkeys([*result.pages_checked, *conversion_pages]))
            result.limitations.extend(conversion_limitations)
            campaign_finding_titles = {"Campaign efficiency and live conversion events not measured"}
            static_conversion_findings = [
                item for item in conversion_findings
                if str(getattr(item, "title", "")) not in campaign_finding_titles
            ]
            verified_defects = [
                item for item in static_conversion_findings
                if str(getattr(item, "status", "")).casefold() == "verified"
                and str(getattr(item, "severity", "")).casefold() != "info"
            ]
            manual_review_signals = [
                item for item in static_conversion_findings
                if str(getattr(item, "status", "")).casefold() == "manual_review_required"
            ]
            static_outcome = (
                "not_assessed" if not conversion_pages
                else "issue" if verified_defects
                else "warning" if manual_review_signals
                else "pass"
            )
            result.check_outcomes.append(CheckOutcome(
                check_id="conversion.homepage_static_signals",
                category="conversion_paid_traffic",
                page_url=conversion_pages[0] if conversion_pages else target_url,
                outcome=static_outcome,
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="bounded public homepage HTML form, navigation, policy, contact and accessibility-signal inspection",
                evidence=(
                    f"Static homepage conversion inspection checked {len(conversion_pages)} page(s), "
                    f"recorded {len(static_conversion_findings)} source signal(s), "
                    f"{len(verified_defects)} confirmed source-level defect signal(s), and "
                    f"{len(manual_review_signals)} manual-review signal(s). "
                    "This does not measure completed orders, conversion rate, or revenue."
                ),
                evidence_ref="conversion.homepage_static_signals",
            ))
            tag_finding = next(
                (
                    item for item in conversion_findings
                    if str(getattr(item, "title", "")) == "Publicly detectable marketing tags"
                ),
                None,
            )
            tag_detected = bool(
                tag_finding
                and str(getattr(tag_finding, "status", "")).casefold() == "verified"
            )
            repeated_tag_detected = any(
                str(getattr(item, "title", "")) == "Repeated marketing tag signatures need review"
                for item in conversion_findings
            )
            result.check_outcomes.append(CheckOutcome(
                check_id="pixel_analytics.vendor_tag_signatures",
                category="pixel_analytics",
                page_url=conversion_pages[0] if conversion_pages else target_url,
                outcome=(
                    "not_assessed" if not conversion_pages or not tag_finding or not tag_detected
                    else "warning"
                ),
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="bounded static homepage script-host and inline-signature inspection",
                evidence=(
                    "Known analytics/advertising vendor signatures were detected in initial HTML"
                    + ("; repeated signatures were also observed." if repeated_tag_detected else ".")
                    + " Presence does not prove event delivery, consent handling, or attribution."
                    if tag_detected else
                    "No known vendor signature was detected in initial HTML; JavaScript-loaded or consent-gated tags may be absent from this source sample."
                ),
                evidence_ref="pixel_analytics.vendor_tag_signatures",
            ))
            result.check_outcomes.append(CheckOutcome(
                check_id="conversion.campaign_attribution",
                category="conversion_paid_traffic",
                page_url=conversion_pages[0] if conversion_pages else target_url,
                outcome="not_assessed",
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="campaign and analytics account data not connected",
                evidence="Ad spend, clicks, CPC, CPA, ROAS, attributed orders, and live conversion-event delivery were not supplied or queried; no campaign-efficiency or revenue-loss conclusion is inferred.",
                evidence_ref="conversion.campaign_attribution",
            ))
        except Exception as conversion_exc:
            module_statuses["conversion_paid_traffic"] = "error"
            result.check_outcomes.append(CheckOutcome(
                check_id="conversion_paid_traffic.checker",
                category="conversion_paid_traffic",
                page_url=target_url,
                outcome="error",
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="bounded public HTML conversion/paid-traffic checks",
                evidence=f"The checker stopped with {type(conversion_exc).__name__}; checkout success and attribution are not inferred.",
                evidence_ref="conversion_paid_traffic.checker",
            ))
            result.findings.append(AuditFinding(
                category="conversion_paid_traffic",
                title="Conversion and paid-traffic checks could not be completed",
                status="not_tested",
                severity="info",
                evidence=f"The conversion/paid-traffic checker stopped with {type(conversion_exc).__name__}; no campaign or checkout outcome is inferred.",
                explanation="This module could not complete, so its absence of findings must not be interpreted as a healthy checkout, working analytics, or efficient campaigns.",
                recommendation="Retry the audit. Use authorized test access for checkout and event-flow verification; public tag detection alone cannot confirm attribution.",
                verification_steps=["Retry the audit.", "Where authorized, verify checkout and analytics events in a test environment without submitting real orders."],
                source_url=target_url,
            ))
            result.limitations.append(
                f"Conversion and paid-traffic checks are unavailable for this run ({type(conversion_exc).__name__}); other completed checks are retained."
            )

        # Rendered browser diagnostics are an independent audit family. They run
        # only through the isolated, signed browser service; unavailable browser
        # infrastructure must not discard valid static/crawl findings.
        browser_audit_completed = False
        issue_screenshots_by_url: dict[str, str] = {}
        module_statuses["browser_rendered"] = "running"
        try:
            browser_result = await run_browser_audit(target_url)
            browser_findings = browser_result.get("findings", [])
            browser_outcomes = browser_result.get("check_outcomes", [])
            if not isinstance(browser_findings, list) or not isinstance(browser_outcomes, list):
                raise BrowserAuditUnavailable("Browser service returned invalid finding data")
            result.findings.extend(AuditFinding(**item) for item in browser_findings)
            result.check_outcomes.extend(CheckOutcome(**item) for item in browser_outcomes)
            browser_summary = browser_result.get("summary")
            if not isinstance(browser_summary, dict):
                browser_summary = {}
            raw_blocked_form_submissions = browser_summary.get("blocked_form_submissions", 0)
            blocked_form_submissions = (
                raw_blocked_form_submissions
                if type(raw_blocked_form_submissions) is int and raw_blocked_form_submissions >= 0
                else 0
            )
            if blocked_form_submissions:
                result.limitations.append(
                    f"The read-only browser guard blocked {blocked_form_submissions} automatic form-submission attempt(s); no form data or orders were submitted."
                )
            screenshot_stats = browser_summary.get("screenshots")
            screenshot_capture_failures = (
                screenshot_stats.get("capture_failures", 0)
                if isinstance(screenshot_stats, dict)
                and type(screenshot_stats.get("capture_failures", 0)) is int
                and screenshot_stats.get("capture_failures", 0) >= 0
                else 0
            )
            raw_issue_screenshots = browser_summary.get("issue_screenshots_by_url", {})
            if isinstance(raw_issue_screenshots, dict):
                for screenshot_url, capture in list(raw_issue_screenshots.items())[:6]:
                    safe_screenshot_url = _safe_audit_metadata_url(screenshot_url)
                    screenshot_data_uri = capture.get("data_uri") if isinstance(capture, dict) else None
                    captured_at_utc = capture.get("captured_at_utc") if isinstance(capture, dict) else None
                    viewport = capture.get("viewport") if isinstance(capture, dict) else None
                    if (
                        safe_screenshot_url
                        and isinstance(screenshot_data_uri, str)
                        and len(screenshot_data_uri) <= 350_000
                        and re.fullmatch(
                            r"data:image/jpeg;base64,[A-Za-z0-9+/]*={0,2}",
                            screenshot_data_uri,
                        )
                        and isinstance(captured_at_utc, str)
                        and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", captured_at_utc)
                        and isinstance(viewport, dict)
                        and type(viewport.get("width")) is int
                        and type(viewport.get("height")) is int
                        and viewport["width"] == 1365
                        and viewport["height"] == 900
                    ):
                        issue_screenshots_by_url[safe_screenshot_url] = {
                            "data_uri": screenshot_data_uri,
                            "captured_at_utc": captured_at_utc,
                            "viewport": "1365x900 CSS px",
                        }
            rendered_pages = browser_summary.get("rendered_pages", [])
            browser_audit_completed = (
                isinstance(rendered_pages, list)
                and bool(rendered_pages)
                and not bool(browser_summary.get("navigation_error"))
            )
            if isinstance(rendered_pages, list):
                safe_rendered_pages = [
                    _safe_audit_metadata_url(url)
                    for url in rendered_pages
                    if isinstance(url, str)
                ]
                result.pages_checked = list(dict.fromkeys([
                    *result.pages_checked, *(url for url in safe_rendered_pages if url)
                ]))
            if browser_audit_completed:
                module_statuses["browser_rendered"] = "completed"
                viewports = browser_summary.get("viewports", [])
                viewport_text = ", ".join(str(width) for width in viewports) if isinstance(viewports, list) else "configured"
                result.limitations.append(
                    "Rendered-browser diagnostics completed through the isolated browser service at viewport widths "
                    + viewport_text
                    + "px. Up to six bounded live JPEG captures are embedded only on issue cards whose affected URL exactly "
                    "matches a captured page; no standalone screenshot library is retained. Captured screenshots: "
                    + str(len(issue_screenshots_by_url))
                    + "; capture failures or size omissions: "
                    + str(screenshot_capture_failures)
                    + ". Core Web Vitals field data and INP are not measured by this browser worker."
                )
            else:
                module_statuses["browser_rendered"] = "partial"
                result.check_outcomes.append(CheckOutcome(
                    check_id="browser.rendered_viewport",
                    category="mobile_ux",
                    page_url=target_url,
                    outcome="not_assessed",
                    observed_at_utc=datetime.now(timezone.utc).isoformat(),
                    method="isolated rendered-browser diagnostics",
                    evidence="The browser service responded but did not render a page successfully; rendered DOM and viewport checks were not assessed.",
                    evidence_ref="browser.rendered_viewport",
                ))
                result.limitations.append(
                    "The isolated browser service responded but could not complete page navigation; rendered DOM and viewport checks remain not assessed."
                )
        except BrowserAuditUnavailable as browser_exc:
            module_statuses["browser_rendered"] = "unavailable"
            result.check_outcomes.append(CheckOutcome(
                check_id="browser.rendered_viewport",
                category="mobile_ux",
                page_url=target_url,
                outcome="not_assessed",
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="isolated rendered-browser diagnostics",
                evidence=f"Rendered-browser checks were not assessed because the browser service was unavailable ({type(browser_exc).__name__}).",
                evidence_ref="browser.rendered_viewport",
            ))
            result.limitations.append(
                f"Rendered-browser diagnostics were not assessed ({str(browser_exc)}); static HTML signals do not establish rendered mobile behavior."
            )
        except Exception as browser_exc:
            module_statuses["browser_rendered"] = "error"
            result.check_outcomes.append(CheckOutcome(
                check_id="browser.rendered_viewport",
                category="mobile_ux",
                page_url=target_url,
                outcome="not_assessed",
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="isolated rendered-browser diagnostics",
                evidence=f"Rendered-browser checks were not assessed after a safe failure ({type(browser_exc).__name__}).",
                evidence_ref="browser.rendered_viewport",
            ))
            result.limitations.append(
                f"Rendered-browser diagnostics failed safely ({type(browser_exc).__name__}); no browser pass is inferred."
            )

        performance_completed = metrics is not None
        if metrics is not None:
            # PageSpeed successfully returned a lab result. Record an explicit
            # outcome instead of relying on the presence of a summary finding.
            # These thresholds describe the measured Lighthouse score only; they
            # do not establish field Core Web Vitals or business outcomes.
            score = getattr(metrics, "mobile_score", None)
            if isinstance(score, (int, float)) and not isinstance(score, bool):
                performance_outcome = "issue" if score < 50 else "warning" if score < 90 else "pass"
                performance_evidence = (
                    f"Google PageSpeed Insights returned a mobile Lighthouse score of {score}/100. "
                    "This is a lab measurement, not a field Core Web Vitals result or a business-impact measurement."
                )
            else:
                performance_outcome = "not_assessed"
                performance_evidence = (
                    "PageSpeed returned a response, but its mobile Lighthouse score was missing or invalid; "
                    "no pass or issue is inferred."
                )
            result.check_outcomes.append(CheckOutcome(
                check_id="performance.pagespeed_api",
                category="performance",
                page_url=target_url,
                outcome=performance_outcome,
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="Google PageSpeed Insights API mobile Lighthouse lab run",
                evidence=performance_evidence,
                evidence_ref="performance.pagespeed_api",
            ))
            lab_metric_parts = [
                f"Mobile Lighthouse performance score: {metrics.mobile_score}/100",
                f"Speed Index: {metrics.speed_index_sec} seconds",
            ]
            for metric_label, metric_value, unit in (
                ("Largest Contentful Paint (LCP)", getattr(metrics, "lcp_sec", None), "seconds"),
                ("Cumulative Layout Shift (CLS)", getattr(metrics, "cls_score", None), ""),
                ("Total Blocking Time (TBT)", getattr(metrics, "tbt_ms", None), "ms"),
                ("Time to First Byte (TTFB)", getattr(metrics, "ttfb_ms", None), "ms"),
            ):
                if isinstance(metric_value, (int, float)):
                    lab_metric_parts.append(f"{metric_label}: {metric_value}{(' ' + unit) if unit else ''}")
            field_metric_parts = []
            field_data_context = getattr(metrics, "field_data_context", {}) or {}
            if isinstance(field_data_context, dict):
                for context_name in (
                    "provider", "collection_window", "sample_size", "device_scope",
                    "url_overall_category", "origin_overall_category",
                ):
                    context_value = field_data_context.get(context_name)
                    if isinstance(context_value, str) and context_value.strip():
                        field_metric_parts.append(f"{context_name}: {context_value[:500]}")
            field_metrics = getattr(metrics, "field_metrics", {}) or {}
            if isinstance(field_metrics, dict):
                for metric_name, metric_data in field_metrics.items():
                    if not isinstance(metric_data, dict):
                        continue
                    percentile = metric_data.get("percentile")
                    normalized_value = metric_data.get("normalized_value", percentile)
                    unit = metric_data.get("unit")
                    category = metric_data.get("category")
                    if isinstance(percentile, (int, float)) and not isinstance(percentile, bool):
                        field_metric_parts.append(
                            f"{metric_name}: p75={normalized_value}"
                            + (f" {unit}" if isinstance(unit, str) else "")
                            + (f", category={category}" if isinstance(category, str) else "")
                        )
                    distribution = metric_data.get("distribution")
                    if isinstance(distribution, list):
                        distribution_bands = []
                        for band in distribution[:5]:
                            if not isinstance(band, dict):
                                continue
                            minimum = band.get("min")
                            maximum = band.get("max")
                            proportion = band.get("proportion")
                            if (
                                isinstance(minimum, bool) or not isinstance(minimum, (int, float))
                                or not math.isfinite(float(minimum))
                                or isinstance(proportion, bool) or not isinstance(proportion, (int, float))
                                or not math.isfinite(float(proportion)) or not 0 <= proportion <= 1
                            ):
                                continue
                            if maximum is not None and (
                                isinstance(maximum, bool) or not isinstance(maximum, (int, float))
                                or not math.isfinite(float(maximum)) or maximum < minimum
                            ):
                                continue
                            range_label = (
                                f"{minimum}–{maximum}" if maximum is not None else f"≥{minimum}"
                            )
                            distribution_bands.append(f"{range_label}: {proportion * 100:.1f}%")
                        if distribution_bands:
                            field_metric_parts.append(
                                f"{metric_name} distribution ({unit or 'provider unit'}): "
                                + "; ".join(distribution_bands)
                            )
            field_metric_check_specs = (
                ("lcp", "Largest Contentful Paint (LCP)", "LARGEST_CONTENTFUL_PAINT_MS"),
                ("cls", "Cumulative Layout Shift (CLS)", "CUMULATIVE_LAYOUT_SHIFT_SCORE"),
                ("inp", "Interaction to Next Paint (INP)", "INTERACTION_TO_NEXT_PAINT"),
            )
            field_outcome_by_category = {
                "GOOD": "pass",
                "NEEDS_IMPROVEMENT": "warning",
                "POOR": "issue",
            }
            for scope_key, scope_label in (("url", "URL-level"), ("origin", "origin-level")):
                for metric_short, metric_label, provider_metric_key in field_metric_check_specs:
                    metric_data = field_metrics.get(f"{scope_key}:{provider_metric_key}") if isinstance(field_metrics, dict) else None
                    metric_check_id = f"performance.field_{metric_short}_{scope_key}"
                    if not isinstance(metric_data, dict):
                        metric_outcome = "not_assessed"
                        metric_evidence = (
                            f"No {scope_label.lower()} Chrome UX Report field data for {metric_label} "
                            "was returned by PageSpeed Insights in this run; this is not a pass."
                        )
                    else:
                        percentile = metric_data.get("percentile")
                        normalized_value = metric_data.get("normalized_value", percentile)
                        unit = metric_data.get("unit")
                        category_value = metric_data.get("category")
                        normalized_category = category_value.strip().upper() if isinstance(category_value, str) else ""
                        if (
                            isinstance(percentile, (int, float))
                            and not isinstance(percentile, bool)
                            and math.isfinite(float(percentile))
                            and isinstance(normalized_value, (int, float))
                            and not isinstance(normalized_value, bool)
                            and math.isfinite(float(normalized_value))
                            and normalized_category in field_outcome_by_category
                        ):
                            metric_outcome = field_outcome_by_category[normalized_category]
                            metric_evidence = (
                                f"{scope_label} PageSpeed/Chrome UX Report {metric_label}: "
                                f"p75={normalized_value}{(' ' + unit) if isinstance(unit, str) else ''}; "
                                f"field category={normalized_category}. "
                                + str(field_data_context.get("collection_window") if isinstance(field_data_context, dict) and field_data_context.get("collection_window") else "Collection window not exposed.")
                                + " Sample count and exact collection dates are not exposed by this response."
                            )
                        else:
                            metric_outcome = "not_assessed"
                            metric_evidence = (
                                f"{scope_label} PageSpeed response included {metric_label} data, but its "
                                "percentile or field category was missing/invalid; no pass or issue is inferred."
                            )
                    result.check_outcomes.append(CheckOutcome(
                        check_id=metric_check_id,
                        category="performance",
                        page_url=target_url,
                        outcome=metric_outcome,
                        observed_at_utc=datetime.now(timezone.utc).isoformat(),
                        method="PageSpeed Insights loadingExperience/originLoadingExperience Chrome UX Report field data",
                        evidence=metric_evidence[:1800],
                        evidence_ref=metric_check_id,
                    ))
            performance_evidence = (
                "Google PageSpeed Insights lab measurements: " + "; ".join(lab_metric_parts) + ". "
                + (
                    "Available URL-level and/or origin-level PageSpeed field metrics: " + "; ".join(field_metric_parts) + ". "
                    "These are provider-reported field percentiles/categories; the response does not include a precise sample count or collection-window boundaries in this report. "
                    if field_metric_parts else
                    "No PageSpeed loadingExperience field metrics were returned for this URL/origin in this run. "
                )
                + (
                    f"Lighthouse version: {getattr(metrics, 'lighthouse_version', None)}; "
                    f"fetch time: {getattr(metrics, 'page_fetch_time', None)}; "
                    f"form factor: {getattr(metrics, 'form_factor', None)}; "
                    f"final displayed URL: {_safe_audit_metadata_url(getattr(metrics, 'final_url', None)) or 'not available'}. "
                    if getattr(metrics, "lighthouse_version", None) or getattr(metrics, "page_fetch_time", None)
                    else ""
                )
                + "Lab measurements are not field measurements; unavailable field metrics must not be inferred."
            )
            score_is_valid = isinstance(getattr(metrics, "mobile_score", None), (int, float)) and not isinstance(getattr(metrics, "mobile_score", None), bool)
            result.findings.insert(0, AuditFinding(
                category="performance",
                title=(
                    "Google PageSpeed mobile performance snapshot"
                    if score_is_valid else
                    "Google PageSpeed performance score unavailable"
                ),
                status="verified" if score_is_valid else "not_tested",
                severity=(
                    "medium" if metrics.mobile_score < 50 else "low" if metrics.mobile_score < 90 else "info"
                ) if score_is_valid else "info",
                evidence=performance_evidence,
                explanation=(
                    "The performance score summarizes a Lighthouse lab run and is not a direct "
                    "measurement of revenue, conversion rate, or search ranking."
                ),
                recommendation=(
                    "Review the full PageSpeed Insights report for opportunities relevant to this page, "
                    "then prioritize changes based on measured diagnostics and retest."
                ),
                verification_steps=[
                    "Open https://pagespeed.web.dev/ and test the exact target URL.",
                    "Compare the mobile strategy, test time, score, Speed Index, and available field data.",
                ],
                source_url=target_url,
                test_method="Google PageSpeed Insights API mobile Lighthouse lab run",
                evidence_confidence="moderate",
                standard_references=["https://web.dev/articles/vitals", "https://pagespeed.web.dev/"],
            ))
            if not metrics.screenshot_data_uri:
                result.limitations.append(
                    "No usable actual-page screenshot was supplied by the Google PageSpeed response for this run; "
                    "the report uses explanatory vector illustrations only and does not fabricate website screenshots."
                )
        else:
            result.check_outcomes.append(CheckOutcome(
                check_id="performance.pagespeed_api",
                category="performance",
                page_url=target_url,
                outcome="error",
                observed_at_utc=datetime.now(timezone.utc).isoformat(),
                method="Google PageSpeed Insights API request",
                evidence="No usable Lighthouse measurement was returned; no performance score or Core Web Vital is inferred.",
                evidence_ref="performance.pagespeed_api",
            ))
            result.findings.insert(0, AuditFinding(
                category="performance",
                title="Google PageSpeed performance measurements unavailable",
                status="not_tested",
                severity="info",
                evidence="The PageSpeed provider did not return a usable Lighthouse measurement for this run. No score, Core Web Vital, or speed value is inferred.",
                explanation="Performance results are unavailable for this run. Other completed audit modules remain valid within their stated scope.",
                recommendation="Retry PageSpeed Insights for the same URL and compare lab results with available URL-level and origin-level field data.",
                verification_steps=[
                    "Open https://pagespeed.web.dev/ and test the exact target URL.",
                    "Check provider availability and API quota if the failure persists.",
                ],
                source_url=target_url,
                test_method="PageSpeed API request attempted; no usable metrics returned",
                evidence_confidence="limited",
                standard_references=["https://web.dev/articles/vitals", "https://pagespeed.web.dev/"],
            ))
        # Explicitly disclose verification modes unavailable in this deployment; absence of
        # browser/authorized/external data must never read as a pass.
        append_unavailable_check_outcomes(result, browser_audit_completed=browser_audit_completed)

        # Convert each emitted finding into a durable explicit outcome record. This
        # records observed issues/review-needed/not-assessed states only; absence of a
        # finding is never converted into a pass. Checker-specific positive outcomes
        # must still be emitted by the checker that actually evaluated that condition.
        existing_finding_outcome_refs = {
            outcome.evidence_ref for outcome in result.check_outcomes if outcome.evidence_ref
        }
        for finding in result.findings:
            outcome_ref = f"finding.{finding.finding_id}"
            if outcome_ref in existing_finding_outcome_refs:
                continue
            # The PageSpeed summary already has a checker-authored outcome above.
            # Do not add a second inferred outcome for the same summary finding,
            # which would otherwise count one measured score twice in coverage.
            if (
                finding.title in {
                    "Google PageSpeed mobile performance snapshot",
                    "Google PageSpeed performance score unavailable",
                }
                and any(
                    outcome.check_id == "performance.pagespeed_api"
                    and outcome.page_url == (finding.source_url or target_url)
                    for outcome in result.check_outcomes
                )
            ):
                continue
            finding_status = str(finding.status or "").casefold()
            finding_severity = str(finding.severity or "").casefold()
            if finding_status in {"not_tested", "not tested", "insufficient_data"}:
                explicit_outcome = "not_assessed"
            elif finding_status == "manual_review_required":
                explicit_outcome = "warning"
            elif finding_status == "verified" and finding_severity == "info":
                # A directly observed informational signal is not itself a warning.
                explicit_outcome = "pass"
            elif finding_severity == "info":
                explicit_outcome = "warning"
            else:
                explicit_outcome = "issue"
            result.check_outcomes.append(CheckOutcome(
                check_id=outcome_ref,
                category=finding.category or "uncategorized",
                page_url=finding.source_url or target_url,
                outcome=explicit_outcome,
                observed_at_utc=finding.observed_at_utc or datetime.now(timezone.utc).isoformat(),
                method=finding.test_method or "finding evidence emitted by the responsible audit checker",
                evidence=(finding.evidence or "Finding emitted without additional evidence text.")[:2000],
                evidence_ref=outcome_ref,
            ))
            existing_finding_outcome_refs.add(outcome_ref)

        # Calculate coverage before PDF rendering so the same manifest appears in the PDF,
        # the saved report metadata, and the customer dashboard.
        # Derive completed coverage only from explicit outcome records and checker
        # calls that returned successfully. A recorded outcome proves that category
        # was evaluated; it does not imply every check in that category passed.
        executed_categories = {
            outcome.category for outcome in result.check_outcomes
            if outcome.category and outcome.outcome not in {"error", "not_assessed"}
        }
        # These functions returned normally above, so their bounded checker groups
        # completed. Keep their coverage labels separate from unrelated audit groups.
        if performance_completed:
            executed_categories.add("performance")
        if crawl_completed:
            executed_categories.add("crawlability")
        if conversion_completed:
            executed_categories.add("conversion_paid_traffic")
        if crawl_completed:
            # The dependency version checker is invoked as part of the successful
            # homepage crawl even when no advisory signal is found.
            executed_categories.add("dependency_advisory")
        elif any(
            finding.category in {"dependency_advisory", "security_dependency"}
            for finding in result.findings
        ):
            executed_categories.add("dependency_advisory")
        coverage_manifest = build_coverage_manifest(
            target_url=target_url,
            pages_checked=result.pages_checked,
            findings=result.findings,
            limitations=result.limitations,
            executed_categories=sorted(executed_categories),
            check_outcomes=result.check_outcomes,
            run_context={
                "started_at_utc": audit_started_at_utc,
                "completed_at_utc": datetime.now(timezone.utc).isoformat(),
                "target_scope": "Public unauthenticated HTTP(S) audit; bounded same-origin crawl; no active penetration testing or authenticated checkout actions.",
                "user_agent": USER_AGENT,
                "module_statuses": module_statuses,
                "limits": {
                    "max_crawl_pages": 12,
                    "max_links_from_homepage": 100,
                    "max_response_bytes": MAX_RESPONSE_BYTES,
                    "max_saved_check_outcomes": 500,
                    "max_saved_findings": 150,
                },
                "measurement_context": {
                    "performance": "PageSpeed Insights lab metrics and any provider-returned field data are reported separately; absent field data is not inferred.",
                    "rendered_browser": "The isolated signed Playwright service is invoked when configured; bounded same-run JPEG screenshots are attached only to findings with an exact matching affected URL. Field Core Web Vitals and INP are not measured.",
                    "authorization": "Only unauthenticated public checks are attempted by default.",
                },
            },
        )
        # Apply the authenticated customer's saved white-label settings to the PDF.
        # Logo bytes are fetched from private storage only for plans entitled to branding;
        # they remain in memory and are never persisted as a separate file.
        pdf_brand_name = None
        pdf_brand_color = None
        pdf_brand_logo_bytes = None
        if plan_features(license_obj.tier)["white_label_branding"]:
            from sqlalchemy import select
            branding = await operational_db.scalar(select(CustomerBranding).where(
                CustomerBranding.license_key == license_obj.license_key
            ))
            if branding is not None:
                pdf_brand_name = branding.brand_name
                pdf_brand_color = branding.primary_color
                if branding.logo_storage_key:
                    try:
                        pdf_brand_logo_bytes = await asyncio.to_thread(
                            download_file, branding.logo_storage_key, branding.logo_sha256
                        )
                    except HostingerStorageError as exc:
                        # A logo outage must not block an otherwise valid audit report.
                        logger.warning("PDF branding logo unavailable (error_type=%s)", type(exc).__name__)
        pdf_bytes = render_audit_pdf(
            result,
            screenshot_data_uri=getattr(metrics, "screenshot_data_uri", None),
            issue_screenshots_by_url=issue_screenshots_by_url,
            coverage_manifest=coverage_manifest,
            brand_name=pdf_brand_name,
            brand_color=pdf_brand_color,
            brand_logo_bytes=pdf_brand_logo_bytes,
        )
        report_generated_at = datetime.now(timezone.utc)
        report_retention_days = await _get_report_retention_days(operational_db)
        # Persist the explicit bounded outcome records beside the conservative
        # coverage manifest so saved-report history retains the evidence behind PDF counts.
        report_metadata = {
            **coverage_manifest,
            "check_outcomes": [
                {
                    **outcome.dict(),
                    "page_url": _safe_audit_metadata_url(outcome.page_url),
                    "evidence": _redact_audit_metadata_text(outcome.evidence, limit=2000),
                    "evidence_ref": _redact_audit_metadata_text(outcome.evidence_ref, limit=300),
                }
                for outcome in result.check_outcomes[:500]
            ],
            "findings": [
                {
                    "finding_id": finding.finding_id,
                    "category": finding.category,
                    "title": _redact_audit_metadata_text(finding.title, limit=240),
                    "status": finding.status,
                    "severity": finding.severity,
                    "severity_rationale": _redact_audit_metadata_text(finding.severity_rationale, limit=500),
                    "evidence": _redact_audit_metadata_text(finding.evidence, limit=2000),
                    "explanation": _redact_audit_metadata_text(finding.explanation, limit=1200),
                    "recommendation": _redact_audit_metadata_text(finding.recommendation, limit=1200),
                    "potential_benefit": _redact_audit_metadata_text(finding.potential_benefit, limit=1000),
                    "risk_if_unresolved": _redact_audit_metadata_text(finding.risk_if_unresolved, limit=1000),
                    "verification_steps": [
                        _redact_audit_metadata_text(step, limit=500)
                        for step in finding.verification_steps[:12]
                    ],
                    "source_url": _safe_audit_metadata_url(finding.source_url),
                    "observed_at_utc": finding.observed_at_utc,
                    "test_method": _redact_audit_metadata_text(finding.test_method, limit=300),
                    "evidence_confidence": finding.evidence_confidence,
                    "standard_references": [
                        _safe_audit_metadata_url(reference)
                        for reference in finding.standard_references[:8]
                        if _safe_audit_metadata_url(reference)
                    ],
                    "estimated_effort": finding.estimated_effort,
                    "effort_basis": _redact_audit_metadata_text(finding.effort_basis, limit=300),
                    "dependencies": [
                        _redact_audit_metadata_text(dependency, limit=500)
                        for dependency in finding.dependencies[:8]
                    ],
                }
                for finding in result.findings[:150]
            ],
            "evidence_storage_limits": {
                "max_check_outcomes": 500,
                "max_findings": 150,
                "max_evidence_text_chars": 2000,
                "query_strings_and_fragments_removed_from_evidence_urls": True,
            },
        }
        try:
            storage_receipt = await asyncio.to_thread(upload_report, pdf_bytes)
            uploaded_storage_key = storage_receipt.storage_key
        except HostingerStorageError as exc:
            logger.error("Report storage upload failed (error_type=%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail="Report storage is not available; the audit report was not saved.") from None

        report_domain = urlsplit(target_url).hostname or (metrics.domain if metrics else "website")
        report = AuditReport(
            license_id=license_id,
            domain=report_domain,
            # PostgreSQL retains audit evidence/history; PDF binary and pointer
            # are authoritative in Hostinger MySQL + private file storage.
            pdf_bytes=None,
            storage_key=None,
            pdf_sha256=None,
            pdf_byte_size=storage_receipt.byte_size,
            coverage_json=json.dumps(report_metadata, separators=(",", ":")),
            finding_count=len(result.findings),
            created_at=report_generated_at,
        )
        db.add(report)
        await db.flush()
        report_id = report.id

        uploaded_report_file_id = secrets.token_urlsafe(32)
        uploaded_report_file_data = {
            "id": uploaded_report_file_id,
            "report_id": report_id,
            "license_key": license_obj.license_key,
            "report_name": f"ecommerce-audit-{report_domain[:180]}-{report_id}.pdf",
            "domain": report_domain[:253],
            "finding_count": len(result.findings),
            "storage_key": storage_receipt.storage_key,
            "storage_key_hash": hashlib.sha256(storage_receipt.storage_key.encode("utf-8")).hexdigest(),
            "pdf_sha256": storage_receipt.sha256,
            "mime_type": storage_receipt.mime_type,
            "byte_size": storage_receipt.byte_size,
            "created_at": report_generated_at,
            "expires_at": _report_file_expiry(report_generated_at, report_retention_days),
        }
        operational_db.add(CustomerReportFile(**uploaded_report_file_data))
        # If the PostgreSQL transaction later fails, the exception handler
        # compensates by deleting this metadata row and its private object.
        await operational_db.commit()

        db.add(AuditLead(
            license_id=license_id,
            domain=urlsplit(target_url).hostname or (metrics.domain if metrics else "website"),
            mobile_score=metrics.mobile_score if metrics is not None else None,
            speed_index_sec=metrics.speed_index_sec if metrics is not None else None,
            contact_email=None,
            revenue_leak_hypothesis=None,
            email_subject=None,
            email_body=None,
            source_channel="comprehensive_audit",
            created_at=reserved_at,
        ))
        await db.execute(
            delete(AuditQuotaReservation).where(AuditQuotaReservation.id == reservation_id)
        )
        await db.commit()
        reservation_id = None
        uploaded_storage_key = None
        uploaded_report_file_id = None
        uploaded_report_file_data = None

        hostname = urlsplit(target_url).hostname or "website"
        safe_hostname = re.sub(r"[^a-zA-Z0-9.-]", "-", hostname)[:180]
        return Response(
            content=pdf_bytes,            media_type="application/pdf",
            headers={                "Content-Disposition": f'attachment; filename="ecommerce-audit-{safe_hostname}.pdf"',
                "X-Audit-Report-ID": str(report_id),
                "Cache-Control": "no-store, private",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
            },
        )
    except HTTPException as exc:
        await db.rollback()
        await operational_db.rollback()
        if uploaded_report_file_data is not None:
            await _compensate_customer_report_upload(operational_db, uploaded_report_file_data)
            uploaded_storage_key = None
        elif uploaded_storage_key:
            try:
                await asyncio.to_thread(delete_file, uploaded_storage_key)
            except HostingerStorageError as cleanup_exc:
                logger.error("Uncommitted report cleanup failed (error_type=%s)", type(cleanup_exc).__name__)
            uploaded_storage_key = None
        if reservation_id is not None:
            try:
                await release_audit_reservation(db, reservation_id)
            except Exception as release_exc:
                logger.error("Failed to release quota reservation (error_type=%s)", type(release_exc).__name__)
        await _record_operation_event(db, "quota_denied" if exc.status_code == 429 else "audit_rejected",
                                      license_id, _safe_diagnostic_host(target_url), f"HTTP_{exc.status_code}")
        raise
    except Exception as exc:
        await db.rollback()
        await operational_db.rollback()
        if uploaded_report_file_data is not None:
            # The operational metadata may already be committed while the
            # PostgreSQL transaction fails. Reuse durable compensation so a
            # failed object delete leaves an immediately-expiring retry pointer.
            await _compensate_customer_report_upload(operational_db, uploaded_report_file_data)
            uploaded_storage_key = None
            uploaded_report_file_id = None
            uploaded_report_file_data = None
        elif uploaded_storage_key:
            try:
                await asyncio.to_thread(delete_file, uploaded_storage_key)
            except HostingerStorageError as cleanup_exc:
                logger.error("Uncommitted report cleanup failed (error_type=%s)", type(cleanup_exc).__name__)
            uploaded_storage_key = None
        if reservation_id is not None:
            try:
                await release_audit_reservation(db, reservation_id)
            except Exception as release_exc:
                logger.error("Failed to release quota reservation (error_type=%s)", type(release_exc).__name__)
        await _record_operation_event(db, "audit_failed", license_id, _safe_diagnostic_host(target_url), type(exc).__name__)
        logger.error("Comprehensive audit report generation failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(
            status_code=500,
            detail="Comprehensive audit report generation failed. Check server logs for diagnostics.",
        ) from exc

 

@app.get("/checkout", response_class=HTMLResponse, include_in_schema=False)
async def paddle_checkout_page(request: Request):
    """Launch a Paddle-hosted transaction from the configured payment link."""
    client_token = os.getenv("PADDLE_CLIENT_TOKEN", "").strip()
    environment = os.getenv("PADDLE_ENVIRONMENT", "sandbox").strip().lower()
    if environment not in {"sandbox", "production"}:
        environment = "sandbox"
    token_json = json.dumps(client_token)
    environment_js = "Paddle.Environment.set('sandbox');" if environment == "sandbox" else ""
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Secure checkout | E-Commerce Audit Agent</title>
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;margin:0;background:#f5f7fb;color:#172033;min-height:100vh;display:grid;place-items:center}}
main{{background:#fff;padding:2rem;border-radius:16px;max-width:520px;margin:1rem;box-shadow:0 12px 40px #17203312}}
h1{{margin-top:0}}p{{line-height:1.6;color:#46536a}}#status{{font-weight:600}}
</style>
<script src="https://cdn.paddle.com/paddle/v2/paddle.js"></script>
</head><body><main>
<h1>Secure checkout</h1><p id="status">Preparing your secure Paddle checkout…</p>
<p>You will complete payment on Paddle's secure checkout. Do not refresh this page while checkout opens.</p>
</main>
<script>
(async function() {{
  const status = document.getElementById("status");
  const token = {token_json};
  const params = new URLSearchParams(window.location.search);
  const transactionId = params.get("_ptxn") || params.get("transaction_id");
  if (!token) {{ status.textContent = "Checkout is not configured yet. Please contact support."; return; }}
  if (!transactionId || !/^txn_[A-Za-z0-9]+$/.test(transactionId)) {{
    status.textContent = "No valid checkout transaction was supplied. Please return to the plans page and try again.";
    return;
  }}
  try {{
    {environment_js}
    Paddle.Initialize({{ token: token }});
    status.textContent = "Opening secure checkout…";
    Paddle.Checkout.open({{ transactionId: transactionId }});
  }} catch (error) {{
    status.textContent = "Checkout could not be opened. Please return to the plans page and try again.";
  }}
}})();
</script></body></html>"""
    return HTMLResponse(content=html)

@app.get("/app", include_in_schema=False)
async def customer_portal():
    """Serve the lightweight, API-backed customer portal bundled with this repository."""
    return FileResponse(Path(__file__).resolve().parent / "customer_portal.html")


async def _lock_customer_login_email(operational_db: AsyncSession, email: str) -> None:
    """Serialize login-code issuance, verification, and global session revocation by email."""
    from sqlalchemy import select
    from sqlalchemy.dialects.mysql import insert as mysql_insert

    await operational_db.execute(
        mysql_insert(CustomerLoginThrottle)
        .values(email=email)
        .on_duplicate_key_update(email=CustomerLoginThrottle.email)
    )
    await operational_db.scalar(select(CustomerLoginThrottle).where(
        CustomerLoginThrottle.email == email,
    ).with_for_update())


@app.post("/api/v1/account/login", status_code=202)
@app.post("/api/v1/account/auth/request-code", status_code=202)
async def request_account_login_code(payload: AccountLoginRequest, response: Response, db: AsyncSession = Depends(get_async_db), operational_db: AsyncSession = Depends(get_hostinger_db)):
    """Send a short-lived sign-in code without disclosing whether an email owns an account."""
    from sqlalchemy import select, func
    email = payload.email.strip().lower()
    if not _is_valid_agency_team_email(email):
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    now = datetime.now(timezone.utc)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    # Share the per-email lock with OTP verification and logout-all.
    await _lock_customer_login_email(operational_db, email)
    recent_count = int((await operational_db.execute(select(func.count(CustomerLoginChallenge.id)).where(
        CustomerLoginChallenge.email == email,
        CustomerLoginChallenge.created_at >= now - timedelta(hours=1),
    ))).scalar_one() or 0)
    latest = (await operational_db.execute(select(CustomerLoginChallenge).where(
        CustomerLoginChallenge.email == email,
    ).order_by(CustomerLoginChallenge.created_at.desc()).limit(1))).scalar_one_or_none()
    if recent_count >= 5 or (latest is not None and latest.created_at >= now - timedelta(seconds=60)):
        return {"status": "accepted", "message": "If an account exists for this email, a sign-in code will be sent."}

    # One verified customer email owns exactly one SaaS license. Union the
    # operational mirror and legacy billing ledger during migration, then fail
    # closed if historical data links this email to more than one license.
    operational_license_keys = set((await operational_db.execute(
        select(CustomerBillingEvent.license_key).where(
            func.lower(CustomerBillingEvent.recipient_email) == email,
            CustomerBillingEvent.license_key.is_not(None),
        ).distinct().limit(2)
    )).scalars().all())
    legacy_license_keys = set((await db.execute(
        select(SoftwareLicense.license_key)
        .join(PaymentWebhookEvent, PaymentWebhookEvent.license_id == SoftwareLicense.id)
        .where(
            func.lower(PaymentWebhookEvent.recipient_email) == email,
            SoftwareLicense.license_key.is_not(None),
        ).distinct().limit(2)
    )).scalars().all())
    linked_license_keys = operational_license_keys | legacy_license_keys
    if len(linked_license_keys) != 1:
        if len(linked_license_keys) > 1:
            logger.warning("Customer sign-in blocked because the verified email maps to multiple licenses.")
        return {"status": "accepted", "message": "If an account exists for this email, a sign-in code will be sent."}
    linked_license_key = next(iter(linked_license_keys))

    auth_secret = os.getenv("ACCOUNT_AUTH_SECRET", "").strip()
    if len(auth_secret) < 32:
        logger.error("Customer account sign-in is unavailable because ACCOUNT_AUTH_SECRET is not configured.")
        raise HTTPException(status_code=503, detail="Customer sign-in is temporarily unavailable.")
    # A newly issued code supersedes every older outstanding code for this email.
    from sqlalchemy import update
    await operational_db.execute(update(CustomerLoginChallenge).where(
        CustomerLoginChallenge.email == email,
        CustomerLoginChallenge.consumed_at.is_(None),
    ).values(consumed_at=now))
    code = f"{secrets.randbelow(1000000):06d}"
    challenge_id = secrets.token_urlsafe(24)
    digest = hmac.new(auth_secret.encode(), f"{challenge_id}:{email}:{code}".encode(), hashlib.sha256).hexdigest()
    linked_license = await db.scalar(select(SoftwareLicense).where(SoftwareLicense.license_key == linked_license_key))
    if linked_license is None or not _license_is_current(linked_license, now):
        # Preserve the same response for unknown and suspended accounts.
        return {"status": "accepted", "message": "If an account exists for this email, a sign-in code will be sent."}
    challenge = CustomerLoginChallenge(
        id=challenge_id, email=email, license_key=linked_license.license_key, code_hash=digest,
        expires_at=now + timedelta(minutes=10), attempts=0, created_at=now,
    )
    operational_db.add(challenge)
    await operational_db.commit()
    try:
        await asyncio.to_thread(_send_account_login_code, email, code)
    except Exception as exc:
        challenge.consumed_at = datetime.now(timezone.utc)
        await operational_db.commit()
        logger.warning("Customer sign-in email delivery failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Unable to deliver a sign-in code right now.") from exc
    return {"status": "accepted", "message": "If an account exists for this email, a sign-in code will be sent."}


@app.post("/api/v1/account/login/verify")
@app.post("/api/v1/account/auth/verify-code")
async def verify_account_login_code(payload: AccountLoginVerify, request: Request, response: Response, db: AsyncSession = Depends(get_async_db), operational_db: AsyncSession = Depends(get_hostinger_db)):
    """Consume a one-time code and issue an opaque 30-day customer session."""
    from sqlalchemy import select
    email = payload.email.strip().lower()
    if not re.fullmatch(r"\d{6}", payload.code):
        raise HTTPException(status_code=422, detail="Sign-in code must contain six digits.")
    auth_secret = os.getenv("ACCOUNT_AUTH_SECRET", "").strip()
    if len(auth_secret) < 32:
        raise HTTPException(status_code=503, detail="Customer sign-in is temporarily unavailable.")
    now = datetime.now(timezone.utc)
    # Lock email before challenge, matching issuance and logout-all.
    await _lock_customer_login_email(operational_db, email)
    challenge = (await operational_db.execute(select(CustomerLoginChallenge).where(
        CustomerLoginChallenge.email == email,
        CustomerLoginChallenge.consumed_at.is_(None),
    ).order_by(CustomerLoginChallenge.created_at.desc()).limit(1).with_for_update())).scalar_one_or_none()
    if challenge is None:
        raise HTTPException(status_code=401, detail="Sign-in code is invalid or expired.")
    expiry = challenge.expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if expiry <= now or challenge.attempts >= 5:
        challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Sign-in code is invalid or expired.")
    expected = hmac.new(auth_secret.encode(), f"{challenge.id}:{email}:{payload.code}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, challenge.code_hash):
        challenge.attempts += 1
        if challenge.attempts >= 5:
            challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Sign-in code is invalid or expired.")
    license_obj = (await db.execute(select(SoftwareLicense).where(
        SoftwareLicense.license_key == challenge.license_key,
    ))).scalar_one_or_none()
    if license_obj is None or not _license_is_current(license_obj, now):
        challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Customer account is unavailable.")
    challenge.consumed_at = now
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    session = CustomerSession(
        token_hash=token_hash, license_key=license_obj.license_key, email=email,
        expires_at=now + timedelta(days=30), created_at=now,
        public_id=secrets.token_urlsafe(24),
        user_agent=(request.headers.get("user-agent") or "")[:500],
    )
    operational_db.add(session)
    existing_account = await operational_db.scalar(select(CustomerAccount).where(
        CustomerAccount.license_key == license_obj.license_key,
        CustomerAccount.email == email,
    ))
    if existing_account is None:
        operational_db.add(CustomerAccount(
            id=secrets.token_urlsafe(24), license_key=license_obj.license_key,
            email=email, display_name=license_obj.client_name, status="active",
            created_at=now, updated_at=now,
        ))
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "authenticated",
        "access_token": raw_token,
        "token_type": "Bearer",
        "expires_at": session.expires_at.isoformat(),
        "account": {"client_name": license_obj.client_name, "tier": license_obj.tier},
    }



def _customer_email_change_operational_updates(
    *, license_key: str, old_email: str, new_email: str, current_token_hash: str, now: datetime
):
    """Build operational identity updates that are always scoped to one license."""
    from sqlalchemy import func, update

    return (
        update(CustomerAccount).where(
            CustomerAccount.license_key == license_key,
            func.lower(CustomerAccount.email) == old_email,
        ).values(email=new_email, updated_at=now),
        update(CustomerBillingEvent).where(
            CustomerBillingEvent.license_key == license_key,
            func.lower(CustomerBillingEvent.recipient_email) == old_email,
        ).values(recipient_email=new_email),
        update(WordPressInstallation).where(
            WordPressInstallation.license_key == license_key,
            func.lower(WordPressInstallation.customer_email) == old_email,
        ).values(customer_email=new_email),
        update(CustomerLoginChallenge).where(
            CustomerLoginChallenge.license_key == license_key,
            func.lower(CustomerLoginChallenge.email) == old_email,
            CustomerLoginChallenge.consumed_at.is_(None),
        ).values(consumed_at=now),
        update(CustomerSession).where(
            CustomerSession.license_key == license_key,
            func.lower(CustomerSession.email) == old_email,
            CustomerSession.token_hash != current_token_hash,
            CustomerSession.created_at <= now,
            CustomerSession.revoked_at.is_(None),
        ).values(revoked_at=now),
    )


async def _lock_customer_email_change_license(operational_db: AsyncSession, license_key: str) -> None:
    """Serialize email-change requests/verifications across every device for one license."""
    from sqlalchemy import select
    from sqlalchemy.dialects.mysql import insert as mysql_insert

    # A stable per-license row exists even when a customer has multiple active
    # sessions. The upsert creates it on first use and obtains the MySQL row lock.
    await operational_db.execute(
        mysql_insert(CustomerEmailChangeThrottle)
        .values(license_key=license_key)
        .on_duplicate_key_update(license_key=CustomerEmailChangeThrottle.license_key)
    )
    await operational_db.scalar(select(CustomerEmailChangeThrottle).where(
        CustomerEmailChangeThrottle.license_key == license_key,
    ).with_for_update())


@app.post("/api/v1/account/email-change", status_code=202)
@app.post("/api/v1/account/auth/email-change/request-code", status_code=202)
async def request_customer_email_change(
    payload: AccountEmailChangeRequest,
    response: Response,
    credentials=Depends(get_customer_session_credentials),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Challenge a proposed address without changing the existing verified account identity."""
    from sqlalchemy import select, func, update
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Customer session is required.")
    new_email = payload.new_email.strip().lower()
    if not _is_valid_agency_team_email(new_email):
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    token_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    candidate = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == token_hash,
        CustomerSession.revoked_at.is_(None),
    ))
    if candidate is None:
        raise HTTPException(status_code=401, detail="Customer session is invalid.")
    await _lock_customer_email_change_license(operational_db, candidate.license_key)
    current = (await operational_db.execute(select(CustomerSession).where(
        CustomerSession.token_hash == token_hash,
        CustomerSession.license_key == candidate.license_key,
        CustomerSession.revoked_at.is_(None),
    ).with_for_update())).scalar_one_or_none()
    if current is None:
        raise HTTPException(status_code=401, detail="Customer session is invalid.")
    old_email = current.email.strip().lower()
    if hmac.compare_digest(old_email, new_email):
        raise HTTPException(status_code=422, detail="The new email must be different from the current email.")
    now = datetime.now(timezone.utc)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    current_license_id = await db.scalar(select(SoftwareLicense.id).where(
        SoftwareLicense.license_key == current.license_key
    ))
    if current_license_id is None:
        raise HTTPException(status_code=401, detail="Customer account is unavailable.")
    email_has_other_license = await _billing_email_has_other_license(db, operational_db, new_email, current_license_id)
    if email_has_other_license:
        raise HTTPException(status_code=409, detail="That email is already linked to a different customer account.")
    recent_count = int((await operational_db.execute(select(func.count(CustomerEmailChangeChallenge.id)).where(
        CustomerEmailChangeChallenge.license_key == current.license_key,
        CustomerEmailChangeChallenge.old_email == old_email,
        CustomerEmailChangeChallenge.created_at >= now - timedelta(hours=1),
    ))).scalar_one() or 0)
    latest = (await operational_db.execute(select(CustomerEmailChangeChallenge).where(
        CustomerEmailChangeChallenge.license_key == current.license_key,
        CustomerEmailChangeChallenge.old_email == old_email,
    ).order_by(CustomerEmailChangeChallenge.created_at.desc()).limit(1))).scalar_one_or_none()
    if recent_count >= 5 or (latest is not None and latest.created_at >= now - timedelta(seconds=60)):
        raise HTTPException(status_code=429, detail="Please wait before requesting another email verification code.")
    auth_secret = os.getenv("ACCOUNT_AUTH_SECRET", "").strip()
    if len(auth_secret) < 32:
        raise HTTPException(status_code=503, detail="Customer account security is temporarily unavailable.")
    await operational_db.execute(update(CustomerEmailChangeChallenge).where(
        CustomerEmailChangeChallenge.license_key == current.license_key,
        CustomerEmailChangeChallenge.old_email == old_email,
        CustomerEmailChangeChallenge.consumed_at.is_(None),
    ).values(consumed_at=now))
    code = f"{secrets.randbelow(1000000):06d}"
    challenge_id = secrets.token_urlsafe(24)
    digest = hmac.new(auth_secret.encode(), f"email-change:{challenge_id}:{old_email}:{new_email}:{code}".encode(), hashlib.sha256).hexdigest()
    challenge = CustomerEmailChangeChallenge(
        id=challenge_id, license_key=current.license_key, old_email=old_email, new_email=new_email,
        code_hash=digest, expires_at=now + timedelta(minutes=10), attempts=0, created_at=now,
    )
    operational_db.add(challenge)
    await operational_db.commit()
    try:
        await asyncio.to_thread(_send_account_email_change_code, new_email, code)
    except Exception as exc:
        challenge.consumed_at = datetime.now(timezone.utc)
        await operational_db.commit()
        logger.warning("Customer email-change verification delivery failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Unable to deliver an email verification code right now.") from exc
    return {
        "status": "verification_sent",
        "challenge_id": challenge_id,
        "message": "A verification code was sent to the new email. Your current account email remains unchanged until verification succeeds.",
        "expires_in_seconds": 600,
    }


@app.post("/api/v1/account/email-change/confirm")
@app.post("/api/v1/account/auth/email-change/verify-code")
async def verify_customer_email_change(
    payload: AccountEmailChangeVerify,
    response: Response,
    credentials=Depends(get_customer_session_credentials),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Move the verified customer email and queue durable cross-database billing synchronization."""
    from sqlalchemy import select, update, func
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Customer session is required.")
    if not re.fullmatch(r"\d{6}", payload.code):
        raise HTTPException(status_code=422, detail="Verification code must contain six digits.")
    auth_secret = os.getenv("ACCOUNT_AUTH_SECRET", "").strip()
    if len(auth_secret) < 32:
        raise HTTPException(status_code=503, detail="Customer account security is temporarily unavailable.")
    token_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    candidate = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == token_hash,
        CustomerSession.revoked_at.is_(None),
    ))
    if candidate is None:
        raise HTTPException(status_code=401, detail="Customer session is invalid.")
    await _lock_customer_email_change_license(operational_db, candidate.license_key)
    # The candidate was read before the per-license lock and may have been
    # renamed while this request waited. Re-read the identity under the license
    # lock, then serialize against OTP activity for that current email.
    email_lock_candidate = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == token_hash,
        CustomerSession.license_key == candidate.license_key,
        CustomerSession.revoked_at.is_(None),
    ))
    if email_lock_candidate is None:
        raise HTTPException(status_code=401, detail="Customer session is invalid.")
    locked_email = email_lock_candidate.email.strip().lower()
    # Share the current-email lock with login OTP issuance, verification, and logout-all.
    await _lock_customer_login_email(operational_db, locked_email)
    current = (await operational_db.execute(select(CustomerSession).where(
        CustomerSession.token_hash == token_hash,
        CustomerSession.license_key == candidate.license_key,
        CustomerSession.revoked_at.is_(None),
    ).with_for_update())).scalar_one_or_none()
    if current is None:
        raise HTTPException(status_code=401, detail="Customer session is invalid.")
    old_email = current.email.strip().lower()
    if old_email != locked_email:
        raise HTTPException(status_code=409, detail="Customer email changed; restart verification.")
    challenge = (await operational_db.execute(select(CustomerEmailChangeChallenge).where(
        CustomerEmailChangeChallenge.id == payload.challenge_id,
        CustomerEmailChangeChallenge.license_key == current.license_key,
        CustomerEmailChangeChallenge.old_email == old_email,
        CustomerEmailChangeChallenge.consumed_at.is_(None),
    ).with_for_update())).scalar_one_or_none()
    if challenge is None:
        raise HTTPException(status_code=401, detail="Verification code is invalid or expired.")
    expiry = challenge.expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if expiry <= now or challenge.attempts >= 5:
        challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Verification code is invalid or expired.")
    expected = hmac.new(
        auth_secret.encode(),
        f"email-change:{challenge.id}:{old_email}:{challenge.new_email}:{payload.code}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, challenge.code_hash):
        challenge.attempts += 1
        if challenge.attempts >= 5:
            challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Verification code is invalid or expired.")
    # Serialize claims for the same proposed address so two different accounts
    # cannot both pass the collision check concurrently on PostgreSQL.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:email))"), {"email": challenge.new_email})
    current_license_id = await db.scalar(select(SoftwareLicense.id).where(
        SoftwareLicense.license_key == current.license_key
    ))
    if current_license_id is None:
        raise HTTPException(status_code=401, detail="Customer account is unavailable.")
    email_has_other_license = await _billing_email_has_other_license(db, operational_db, challenge.new_email, current_license_id)
    if email_has_other_license:
        challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=409, detail="That email is now linked to a different customer account.")
    # All account-side operational writes share the authenticated license scope.
    for statement in _customer_email_change_operational_updates(
        license_key=current.license_key,
        old_email=old_email,
        new_email=challenge.new_email,
        current_token_hash=token_hash,
        now=now,
    ):
        await operational_db.execute(statement)
    # PostgreSQL is a separate transaction boundary. Persist a durable outbox
    # record in the same Hostinger transaction as the verified account/email changes;
    # the scheduled worker applies the billing identity update idempotently.
    operational_db.add(CustomerEmailIdentitySyncOutbox(
        id=challenge.id,
        license_key=current.license_key,
        old_email=old_email,
        new_email=challenge.new_email,
        status="pending",
        attempts=0,
        next_attempt_at=now,
        created_at=now,
    ))
    current.email = challenge.new_email
    current.last_seen_at = now
    challenge.consumed_at = now
    await operational_db.commit()
    # Release the PostgreSQL advisory lock after the durable Hostinger outbox
    # record exists. The worker owns the eventual PostgreSQL billing mirror update.
    await db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "email_updated",
        "email": challenge.new_email,
        "sessions_revoked": True,
        "billing_identity_sync": "pending",
        "message": "Your verified account email has been updated. Other device sessions were signed out; billing identity synchronization is queued.",
    }


def _customer_session_is_expired(session: CustomerSession, now: datetime | None = None) -> bool:
    """Fail closed for expired or malformed customer sessions."""
    expires_at = getattr(session, "expires_at", None)
    if expires_at is None:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= (now or datetime.now(timezone.utc))


@app.get("/api/v1/account/sessions")
@app.get("/api/v1/account/auth/sessions")
async def list_customer_device_sessions(
    response: Response,
    credentials=Depends(get_customer_session_credentials),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """List active Hostinger-backed devices without exposing token digests."""
    from sqlalchemy import select
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Customer session is required.")
    token_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    current = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == token_hash,
        CustomerSession.revoked_at.is_(None),
    ))
    if current is None or _customer_session_is_expired(current, now):
        raise HTTPException(status_code=401, detail="Customer session is invalid or expired.")
    sessions = (await operational_db.execute(
        select(CustomerSession).where(
            CustomerSession.email == current.email,
            CustomerSession.revoked_at.is_(None),
            CustomerSession.expires_at > now,
            CustomerSession.public_id.is_not(None),
        ).order_by(CustomerSession.last_seen_at.desc().nullslast(), CustomerSession.created_at.desc())
        .limit(100)
    )).scalars().all()
    license_keys = list({item.license_key for item in sessions})
    licenses = (await db.execute(select(SoftwareLicense).where(
        SoftwareLicense.license_key.in_(license_keys)
    ))).scalars().all() if license_keys else []
    names = {item.license_key: item.client_name for item in licenses}
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"items": [{
        "id": session.public_id,
        "client_name": names.get(session.license_key, "Customer account"),
        "user_agent": session.user_agent or "Unknown device",
        "created_at": session.created_at.isoformat() if session.created_at else None,
        "last_seen_at": session.last_seen_at.isoformat() if session.last_seen_at else None,
        "expires_at": session.expires_at.isoformat() if session.expires_at else None,
        "current": session.token_hash == token_hash,
    } for session in sessions]}


@app.delete("/api/v1/account/sessions/{session_id}")
@app.delete("/api/v1/account/auth/sessions/{session_id}")
async def revoke_customer_device_session(
    session_id: str,
    response: Response,
    credentials=Depends(get_customer_session_credentials),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Revoke one other active device belonging to the same customer license."""
    from sqlalchemy import select
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Customer session is required.")
    token_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    current = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == token_hash,
        CustomerSession.revoked_at.is_(None),
    ))
    if current is None or _customer_session_is_expired(current, now):
        raise HTTPException(status_code=401, detail="Customer session is invalid or expired.")
    target = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.public_id == session_id,
        CustomerSession.email == current.email,
        CustomerSession.revoked_at.is_(None),
    ).with_for_update())
    if target is None:
        raise HTTPException(status_code=404, detail="Active customer device was not found.")
    if target.token_hash == token_hash:
        raise HTTPException(status_code=422, detail="Use sign out to end the current device session.")
    target.revoked_at = datetime.now(timezone.utc)
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "revoked", "session_id": target.public_id}


@app.post("/api/v1/account/logout")
@app.post("/api/v1/account/auth/logout")
async def logout_account_session(
    response: Response,
    credentials=Depends(get_customer_session_credentials),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Revoke the current Hostinger-backed customer session immediately."""
    from sqlalchemy import select
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Customer session is required.")
    digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    session = await operational_db.scalar(select(CustomerSession).where(CustomerSession.token_hash == digest))
    if session is not None and session.revoked_at is None:
        session.revoked_at = datetime.now(timezone.utc)
        await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    return {"status": "logged_out"}


@app.post("/api/v1/account/sessions/revoke-others")
async def revoke_other_customer_sessions(
    response: Response,
    credentials=Depends(get_customer_session_credentials),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Revoke other active devices while keeping the current customer session alive."""
    from sqlalchemy import select, update

    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Customer session is required.")
    digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    current = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == digest,
        CustomerSession.revoked_at.is_(None),
    ))
    if current is None or _customer_session_is_expired(current, now):
        raise HTTPException(status_code=401, detail="Customer session is invalid or expired.")
    # Serialize with OTP verification so a newly minted session cannot slip
    # into the account after the revoke-others snapshot.
    email = current.email.strip().lower()
    await _lock_customer_login_email(operational_db, email)
    current = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == digest,
        CustomerSession.email == email,
        CustomerSession.revoked_at.is_(None),
    ).with_for_update())
    now = datetime.now(timezone.utc)
    if current is None or _customer_session_is_expired(current, now):
        raise HTTPException(status_code=401, detail="Customer session is invalid or expired.")
    result = await operational_db.execute(update(CustomerSession).where(
        CustomerSession.email == email,
        CustomerSession.token_hash != digest,
        CustomerSession.revoked_at.is_(None),
    ).values(revoked_at=now))
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "sessions_revoked", "revoked_count": int(result.rowcount or 0)}


@app.post("/api/v1/account/auth/logout-all")
async def logout_all_account_sessions(
    response: Response,
    credentials=Depends(get_customer_session_credentials),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Revoke every active browser session for the verified email across linked licenses."""
    from sqlalchemy import select, update
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Customer session is required.")
    digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    candidate = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == digest,
        CustomerSession.revoked_at.is_(None),
    ))
    if candidate is None or _customer_session_is_expired(candidate, now):
        raise HTTPException(status_code=401, detail="Customer session is invalid or expired.")
    # Email changes take the same license-then-email lock order. Acquire the
    # license lock and refresh the identity before locking OTP activity, so a
    # concurrent verified email change cannot make logout-all target a stale address.
    await _lock_customer_email_change_license(operational_db, candidate.license_key)
    refreshed = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == digest,
        CustomerSession.license_key == candidate.license_key,
        CustomerSession.revoked_at.is_(None),
    ))
    now = datetime.now(timezone.utc)
    if refreshed is None or _customer_session_is_expired(refreshed, now):
        raise HTTPException(status_code=401, detail="Customer session is invalid or expired.")
    email = refreshed.email.strip().lower()
    # Serialize with OTP verification: no pending code may mint a new session
    # after this logout-all transaction has consumed challenges and revoked devices.
    await _lock_customer_login_email(operational_db, email)
    current = await operational_db.scalar(select(CustomerSession).where(
        CustomerSession.token_hash == digest,
        CustomerSession.license_key == candidate.license_key,
        CustomerSession.email == email,
        CustomerSession.revoked_at.is_(None),
    ).with_for_update())
    now = datetime.now(timezone.utc)
    if current is None or _customer_session_is_expired(current, now):
        raise HTTPException(status_code=401, detail="Customer session is invalid or expired.")
    await operational_db.execute(update(CustomerLoginChallenge).where(
        CustomerLoginChallenge.email == email,
        CustomerLoginChallenge.consumed_at.is_(None),
    ).values(consumed_at=now))
    result = await operational_db.execute(
        update(CustomerSession).where(
            CustomerSession.email == current.email,
            CustomerSession.revoked_at.is_(None),
        ).values(revoked_at=now).execution_options(synchronize_session=False)
    )
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "sessions_revoked", "revoked_count": int(result.rowcount or 0)}


@app.post("/api/v1/integrations/wordpress/sites/register", status_code=201)
async def register_wordpress_site(
    payload: WordPressSiteRegister,
    request: Request,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_license_or_api_key),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Register or refresh one WordPress installation in Hostinger."""
    from sqlalchemy import select, func as sql_func
    # Serialize registrations for the same license across requests, including
    # first-time CustomerAccount creation where no Hostinger row exists to lock.
    # The PostgreSQL row lock remains held until this request's DB session closes,
    # while the Hostinger transaction performs the account/site/cap updates.
    locked_license_id = await db.scalar(select(SoftwareLicense.id).where(
        SoftwareLicense.id == license_obj.id,
        SoftwareLicense.license_key == license_obj.license_key,
    ).with_for_update())
    if locked_license_id is None:
        raise HTTPException(status_code=404, detail="The license is no longer available for WordPress registration.")
    site_url, host = _normalize_wordpress_registration_url(payload.site_url)
    admin_email = payload.admin_email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", admin_email):
        raise HTTPException(status_code=422, detail="WordPress administrator email is invalid.")
    now = datetime.now(timezone.utc)
    owner_email = await operational_db.scalar(select(CustomerBillingEvent.recipient_email).where(
        CustomerBillingEvent.license_key == license_obj.license_key,
    ).order_by(CustomerBillingEvent.updated_at.desc()).limit(1))
    if not owner_email:
        owner_email = await db.scalar(select(PaymentWebhookEvent.recipient_email).where(
            PaymentWebhookEvent.license_id == license_obj.id,
            PaymentWebhookEvent.recipient_email.is_not(None),
        ).order_by(PaymentWebhookEvent.updated_at.desc()).limit(1))
    account = await operational_db.scalar(select(CustomerAccount).where(
        CustomerAccount.license_key == license_obj.license_key
    ).with_for_update())
    if account is None:
        account = CustomerAccount(
            id=secrets.token_urlsafe(24), license_key=license_obj.license_key,
            email=(owner_email or admin_email).strip().lower(),
            display_name=license_obj.client_name, status="active",
            created_at=now, updated_at=now,
        )
        operational_db.add(account)
        await operational_db.flush()
    existing = await operational_db.scalar(select(WordPressInstallation).where(
        WordPressInstallation.license_key == license_obj.license_key,
        WordPressInstallation.site_host == host,
    ).with_for_update())
    active_count = int((await operational_db.execute(select(sql_func.count(WordPressInstallation.id)).where(
        WordPressInstallation.license_key == license_obj.license_key,
        WordPressInstallation.status == "active",
    ))).scalar_one() or 0)
    _ensure_wordpress_site_capacity(
        active_count,
        existing_is_active=existing is not None and existing.status == "active",
    )
    if existing is None:
        existing = WordPressInstallation(
            id=secrets.token_urlsafe(24), license_key=license_obj.license_key,
            site_url=site_url, site_host=host, admin_email=admin_email,
            customer_email=owner_email.strip().lower() if owner_email else None,
            plugin_version=payload.plugin_version.strip(),
            wordpress_version=payload.wordpress_version.strip() or None,
            woocommerce_version=payload.woocommerce_version.strip() or None,
            status="active", created_at=now, last_seen_at=now,
        )
        operational_db.add(existing)
    else:
        existing.site_url = site_url
        existing.admin_email = admin_email
        existing.customer_email = owner_email.strip().lower() if owner_email else None
        existing.plugin_version = payload.plugin_version.strip()
        existing.wordpress_version = payload.wordpress_version.strip() or None
        existing.woocommerce_version = payload.woocommerce_version.strip() or None
        existing.status = "active"
        existing.disconnected_at = None
        existing.last_seen_at = now
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "connected",
        "site_id": existing.id,
        "site_url": existing.site_url,
        "site_host": existing.site_host,
        "customer_email": existing.customer_email,
        "license": {"id": license_obj.id, "client_name": license_obj.client_name, "tier": license_obj.tier},
        "connected_at": existing.created_at.isoformat() if existing.created_at else None,
    }


@app.get("/api/v1/integrations/wordpress/sites/status")
async def wordpress_site_status(
    response: Response,
    site_id: str = Query(..., min_length=20, max_length=64),
    license_obj: SoftwareLicense = Depends(verify_account_credentials_for_key_revocation),
    db: AsyncSession = Depends(get_async_db), operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return the connected site's current license entitlement without revealing secrets."""
    from sqlalchemy import select
    site = (await operational_db.execute(select(WordPressInstallation).where(
        WordPressInstallation.id == site_id,
        WordPressInstallation.license_key == license_obj.license_key,
        WordPressInstallation.status == "active",
    ))).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=404, detail="WordPress site connection not found.")
    site.last_seen_at = datetime.now(timezone.utc)
    await operational_db.commit()
    expires_at = license_obj.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "connected",
        "site_id": site.id,
        "site_url": site.site_url,
        "site_host": site.site_host,
        "license": {
            "id": license_obj.id,
            "client_name": license_obj.client_name,
            "tier": license_obj.tier,
            "is_active": bool(license_obj.is_active),
            "expires_at": expires_at.isoformat() if expires_at else None,
            "billing_period_ends_at": license_obj.billing_period_ends_at.isoformat() if license_obj.billing_period_ends_at else None,
            "entitlement_state": "inactive" if not license_obj.is_active else ("expired" if expires_at and expires_at <= now else "active"),
        },
        "last_seen_at": site.last_seen_at.isoformat() if site.last_seen_at else None,
        "plugin_version": site.plugin_version,
        "wordpress_version": site.wordpress_version,
        "woocommerce_version": site.woocommerce_version,
    }


@app.post("/api/v1/integrations/wordpress/sites/disconnect")
async def disconnect_wordpress_site(
    payload: WordPressInstallationAction,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_account_credentials_for_key_revocation),
    db: AsyncSession = Depends(get_async_db), operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Disconnect a site without deleting license, customer, billing, or audit history."""
    from sqlalchemy import select, update
    # Keep the same cross-database lock order as identity claims so a disconnect
    # cannot race a claim while holding the Hostinger installation row first.
    locked_license = await db.scalar(
        select(SoftwareLicense).where(SoftwareLicense.id == license_obj.id).with_for_update()
    )
    if locked_license is None:
        raise HTTPException(status_code=404, detail="Customer license not found.")
    site = (await operational_db.execute(select(WordPressInstallation).where(
        WordPressInstallation.id == payload.site_id,
        WordPressInstallation.license_key == license_obj.license_key,
    ).with_for_update())).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=404, detail="WordPress site connection not found.")
    if site.status == "active":
        disconnected_at = datetime.now(timezone.utc)
        site.status = "disconnected"
        site.disconnected_at = disconnected_at
        await operational_db.execute(
            update(WordPressSiteLinkChallenge)
            .where(
                WordPressSiteLinkChallenge.license_key == license_obj.license_key,
                WordPressSiteLinkChallenge.consumed_at.is_(None),
            )
            .values(consumed_at=disconnected_at)
        )
        await operational_db.commit()
        result_status = "disconnected"
    else:
        # Retried disconnects are successful no-ops after ambiguous network failures.
        result_status = "already_disconnected"
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": result_status, "site_id": site.id}


@app.get("/wordpress-plugin-guide", response_class=HTMLResponse)
async def wordpress_plugin_guide():
    """Public installation guide for the downloadable WordPress integration."""
    return HTMLResponse("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>WordPress Plugin Setup · Ecommerce Audit Agent</title>
<style>body{font:16px/1.6 system-ui,sans-serif;color:#172334;background:#f4f7fb;margin:0}.wrap{max-width:820px;margin:36px auto;padding:28px;background:white;border:1px solid #dce5ef;border-radius:14px}h1,h2{line-height:1.2}a.button{display:inline-block;background:#155a8a;color:white;padding:12px 18px;border-radius:8px;text-decoration:none;font-weight:700}.muted{color:#586b7e}li{margin:8px 0}</style></head>
<body><main class="wrap"><h1>Connect WordPress or WooCommerce</h1>
<p class="muted">Install the official Ecommerce Audit Agent plugin, connect your SaaS license, and manage audits from WordPress.</p>
<p><a class="button" href="/wordpress-plugin.zip">Download WordPress plugin (.zip)</a></p>
<h2>Requirements</h2><ul><li>WordPress 6.2 or newer</li><li>PHP 7.4 or newer with OpenSSL enabled</li><li>HTTPS configured on your WordPress site</li><li>Outbound HTTPS requests allowed by your hosting provider</li><li>A valid Ecommerce Audit Agent SaaS license</li><li>WooCommerce is optional</li></ul>
<h2>Installation</h2><ol><li>Download the plugin ZIP above.</li><li>In WordPress, open Plugins → Add New Plugin → Upload Plugin.</li><li>Choose the ZIP, install it, and activate Ecommerce Audit Agent.</li><li>Open Ecommerce Audit in the WordPress admin menu.</li><li>For a standard Starter or Pro account, paste your SaaS license key and save. The plugin registers this WordPress site to that license.</li><li>For a Business agency client, generate a one-time connection token for the client workspace in the SaaS customer portal and paste it into the plugin's agency connection section. Do not share the agency owner's license key with client sites.</li><li>Standard license connections can view quota, run audits and download saved reports. Agency client connections use a separate site credential and can queue page audits under the shared Business allowance; audit progress and structured findings appear in the SaaS agency dashboard.</li></ol>
<h2>Account management</h2><p>Sign in to your SaaS customer portal to view all connected WordPress installations and disconnect a site. Disconnecting a site does not delete your license, billing history, or saved audit reports.</p>
<p class="muted">The plugin sends its license credential only from your WordPress server to the configured HTTPS SaaS API. It encrypts the saved key at rest and never exposes it to public storefront visitors.</p>
</main></body></html>""", headers={"Cache-Control":"public, max-age=300"})


@app.get("/wordpress-plugin.zip")
async def download_wordpress_plugin():
    """Build a WordPress-installable ZIP with the expected top-level plugin folder."""
    plugin_dir = Path(__file__).resolve().parent / "wordpress-plugin" / "ecommerce-audit-agent"
    required_files = ("ecommerce-audit-agent.php", "readme.txt", "uninstall.php")
    if any(not (plugin_dir / filename).is_file() for filename in required_files):
        raise HTTPException(status_code=503, detail="The WordPress plugin package is not available on this deployment.")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, mode="w", compression=zipfile.ZIP_DEFLATED) as package:
        for filename in required_files:
            package.write(plugin_dir / filename, arcname=f"ecommerce-audit-agent/{filename}")
    return Response(
        content=archive.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="ecommerce-audit-agent.zip"',
            "Cache-Control": "public, max-age=300",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/v1/account/wordpress-sites")
async def list_account_wordpress_sites(
    response: Response,
    limit: int = Query(100, ge=1, le=100),
    offset: int = Query(0, ge=0),
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """List a bounded page of WordPress installations linked to the customer license."""
    from sqlalchemy import case, func, select
    site_filter = WordPressInstallation.license_key == license_obj.license_key
    total = await operational_db.scalar(
        select(func.count()).select_from(WordPressInstallation).where(site_filter)
    )
    # Keep active installations visible before history, but use immutable
    # creation order within each group. last_seen_at changes on every heartbeat
    # and would reshuffle offset-paginated pages while a customer loads more.
    site_order = (
        case((WordPressInstallation.status == "active", 0), else_=1),
        WordPressInstallation.created_at.desc(),
        WordPressInstallation.id.desc(),
    )
    rows = (await operational_db.execute(
        select(WordPressInstallation).where(site_filter)
        .order_by(*site_order).offset(offset).limit(limit)
    )).scalars().all()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    now = datetime.now(timezone.utc)
    items = []
    for row in rows:
        last_seen = row.last_seen_at
        if last_seen is not None and last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        stale = bool(
            row.status == "active"
            and (last_seen is None or last_seen < now - timedelta(days=7))
        )
        items.append({
            "site_id": row.id, "site_url": row.site_url, "site_host": row.site_host,
            "admin_email": row.admin_email, "wordpress_user_id": row.wordpress_user_id, "wordpress_user_login": row.wordpress_user_login, "wordpress_version": row.wordpress_version,
            "woocommerce_version": row.woocommerce_version, "plugin_version": row.plugin_version,
            "status": row.status,
            "connection_health": "stale" if stale else ("healthy" if row.status == "active" else row.status),
            "stale_after_days": 7,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None,
            "disconnected_at": row.disconnected_at.isoformat() if row.disconnected_at else None,
        })
    return {
        "items": items,
        "page": {
            "limit": limit,
            "offset": offset,
            "total": total or 0,
            "has_more": offset + len(items) < (total or 0),
        },
    }


@app.post("/api/v1/account/wordpress-sites/{site_id}/disconnect")
async def customer_disconnect_wordpress_site(
    site_id: str,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Disconnect an owned site and revoke link codes issued before the disconnect."""
    from sqlalchemy import select, update
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", site_id):
        raise HTTPException(status_code=422, detail="Invalid WordPress site identifier.")
    # Match the identity-claim lock order: canonical PostgreSQL license first,
    # then Hostinger operational rows. This also serializes disconnect against
    # a claim already in flight across the two independent databases.
    locked_license = await db.scalar(
        select(SoftwareLicense).where(SoftwareLicense.id == license_obj.id).with_for_update()
    )
    if locked_license is None:
        raise HTTPException(status_code=404, detail="Customer license not found.")
    site = (await operational_db.execute(select(WordPressInstallation).where(
        WordPressInstallation.id == site_id,
        WordPressInstallation.license_key == license_obj.license_key,
    ).with_for_update())).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=404, detail="Connected WordPress site not found.")
    if site.status == "active":
        disconnected_at = datetime.now(timezone.utc)
        site.status = "disconnected"
        site.disconnected_at = disconnected_at
        # A code generated before disconnect must not silently reconnect this
        # or another store after the customer believes the connection is revoked.
        await operational_db.execute(
            update(WordPressSiteLinkChallenge)
            .where(
                WordPressSiteLinkChallenge.license_key == license_obj.license_key,
                WordPressSiteLinkChallenge.consumed_at.is_(None),
            )
            .values(consumed_at=disconnected_at)
        )
        await operational_db.commit()
        result_status = "disconnected"
    else:
        # Make portal retries safe after an ambiguous network failure.
        result_status = "already_disconnected"
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": result_status, "site_id": site.id}


@app.get("/api/v1/account/profile")
async def get_account_profile(
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return customer profile from Hostinger and licensing status from Supabase."""
    from sqlalchemy import select
    profile = await operational_db.scalar(select(CustomerAccount).where(
        CustomerAccount.license_key == license_obj.license_key,
        CustomerAccount.status == "active",
    ))
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    now = datetime.now(timezone.utc)
    expires_at = license_obj.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at is None:
        account_status = "active" if license_obj.is_active else "inactive"
    elif expires_at <= now:
        account_status = "expired"
    else:
        account_status = "active" if license_obj.is_active else "inactive"
    return {
        "client_name": profile.display_name if profile and profile.display_name else license_obj.client_name,
        "email": profile.email if profile else None,
        "tier": license_obj.tier,
        "account_status": account_status,
        "created_at": profile.created_at.isoformat() if profile and profile.created_at else None,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "billing_period_ends_at": license_obj.billing_period_ends_at.isoformat() if license_obj.billing_period_ends_at else None,
    }


@app.patch("/api/v1/account/profile")
async def update_account_profile(
    payload: AccountProfileUpdate,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Update the operational customer display name in Hostinger."""
    from sqlalchemy import select
    client_name = payload.client_name.strip()
    if not client_name:
        raise HTTPException(status_code=422, detail="Account name cannot be blank.")
    if len(client_name) > 255:
        raise HTTPException(status_code=422, detail="Account name must be 255 characters or fewer.")
    profile = await operational_db.scalar(select(CustomerAccount).where(
        CustomerAccount.license_key == license_obj.license_key,
    ).with_for_update())
    if profile is None:
        raise HTTPException(status_code=404, detail="Customer profile was not found.")
    profile.display_name = client_name
    profile.updated_at = datetime.now(timezone.utc)
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"client_name": profile.display_name, "updated": True}


@app.post("/api/v1/account/agency")
async def create_or_get_business_agency(
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Provision the single agency tenant attached to a Business license."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency management is available on the Business plan.")
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    account = await operational_db.scalar(
        select(CustomerAccount).where(CustomerAccount.license_key == license_obj.license_key)
        .order_by(CustomerAccount.updated_at.desc()).limit(1)
    )
    if account is None:
        raise HTTPException(status_code=409, detail="Complete verified customer account sign-in before creating an agency.")
    # Serialize workspace creation with agency suspension and other lifecycle
    # mutations. The agency row is always the first lock in this workflow.
    agency = await operational_db.scalar(
        select(AgencyAccount).where(
            AgencyAccount.owner_license_key == license_obj.license_key
        ).with_for_update()
    )
    if agency is not None and agency.status != "active":
        raise HTTPException(status_code=403, detail="This Business agency has been suspended by the platform administrator.")
    if agency is None:
        agency = AgencyAccount(
            id=secrets.token_urlsafe(24),
            owner_license_key=license_obj.license_key,
            owner_email=account.email.strip().lower(),
            status="active",
        )
        operational_db.add(agency)
        try:
            await operational_db.commit()
        except IntegrityError:
            await operational_db.rollback()
            agency = await operational_db.scalar(
                select(AgencyAccount).where(AgencyAccount.owner_license_key == license_obj.license_key)
            )
            if agency is None:
                raise HTTPException(status_code=409, detail="Agency account could not be provisioned. Please retry.")
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "id": agency.id,
        "owner_email": agency.owner_email,
        "status": agency.status,
        "created_at": agency.created_at.isoformat() if agency.created_at else None,
    }


async def require_agency_team_session(
    credentials=Depends(get_customer_session_credentials),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Authenticate an accepted agency teammate while serializing access revocation."""
    from sqlalchemy import select
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Agency team sign-in is required.")
    token_hash = hashlib.sha256(credentials.credentials.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    # Resolve identifiers without locks, then serialize every authorization check
    # with suspension and member revocation. The shared order is agency -> member
    # -> session, matching the write paths that revoke sessions.
    candidate = await operational_db.scalar(select(AgencyTeamSession).where(
        AgencyTeamSession.token_hash == token_hash,
        AgencyTeamSession.revoked_at.is_(None),
        AgencyTeamSession.expires_at > now,
    ))
    if candidate is None:
        raise HTTPException(status_code=401, detail="Agency team session is invalid or expired.")
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.id == candidate.agency_id,
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=403, detail="Agency team access is no longer active.")
    member = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.id == candidate.team_member_id,
        AgencyTeamMember.agency_id == agency.id,
        AgencyTeamMember.status == "active",
    ).with_for_update())
    if member is None:
        raise HTTPException(status_code=403, detail="Agency team access is no longer active.")
    session = await operational_db.scalar(select(AgencyTeamSession).where(
        AgencyTeamSession.id == candidate.id,
        AgencyTeamSession.token_hash == token_hash,
        AgencyTeamSession.agency_id == agency.id,
        AgencyTeamSession.team_member_id == member.id,
        AgencyTeamSession.revoked_at.is_(None),
        AgencyTeamSession.expires_at > datetime.now(timezone.utc),
    ).with_for_update())
    if session is None:
        raise HTTPException(status_code=401, detail="Agency team session is invalid or expired.")
    owner_license = await db.scalar(select(SoftwareLicense).where(
        SoftwareLicense.license_key == agency.owner_license_key
    ))
    if not _license_is_current(owner_license) or not plan_features(owner_license.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="The agency Business subscription is not active.")
    return {"session": session, "member": member, "agency": agency, "owner_license": owner_license}


async def _agency_team_scan_job_scope(
    operational_db: AsyncSession,
    identity: dict,
    workspace_id: str,
    job_id: str,
):
    """Resolve an audit only through an active workspace grant and the agency owner license."""
    from sqlalchemy import select

    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == identity["agency"].id,
        AgencyClientWorkspace.status == "active",
    ).with_for_update())
    if workspace is None:
        raise HTTPException(status_code=404, detail="Active client workspace not found.")
    grant = await operational_db.scalar(select(AgencyWorkspaceAccess).where(
        AgencyWorkspaceAccess.agency_id == identity["agency"].id,
        AgencyWorkspaceAccess.team_member_id == identity["member"].id,
        AgencyWorkspaceAccess.workspace_id == workspace.id,
    ).with_for_update())
    if grant is None:
        raise HTTPException(status_code=403, detail="You do not have access to this client workspace.")
    job = await operational_db.scalar(
        select(WebsiteScanJob)
        .join(ScanBatch, ScanBatch.id == WebsiteScanJob.batch_id)
        .where(
            WebsiteScanJob.id == job_id,
            WebsiteScanJob.license_key == identity["agency"].owner_license_key,
            ScanBatch.license_key == identity["agency"].owner_license_key,
            ScanBatch.workspace_id == workspace.id,
        )
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Scan job not found.")
    result = await operational_db.scalar(select(WebsiteScanResult).where(
        WebsiteScanResult.job_id == job.id,
        WebsiteScanResult.license_key == identity["agency"].owner_license_key,
    ))
    return workspace, job, result


@app.get("/api/v1/account/agency/usage")
async def get_business_agency_usage(
    response: Response,
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000000),
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return the shared Business license quota and completed audit usage by client workspace."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency usage reporting is available on the Business plan.")
    from sqlalchemy import select, func as sql_func
    # Keep the same agency -> member -> grant lock order as grant creation
    # and member revocation so access cannot be re-added during a revoke.
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key,
        AgencyAccount.status == "active",
    ).with_for_update())
    if agency is None:
        raise HTTPException(status_code=404, detail="Active Business agency workspace not found.")
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = month_start.replace(year=month_start.year + 1, month=1) if month_start.month == 12 else month_start.replace(month=month_start.month + 1)
    used = int((await db.execute(select(sql_func.count(AuditLead.id)).where(
        AuditLead.license_id == license_obj.id,
        AuditLead.created_at >= month_start,
    ))).scalar_one() or 0)
    pending = int((await db.execute(select(sql_func.count(AuditQuotaReservation.id)).where(
        AuditQuotaReservation.license_id == license_obj.id,
        AuditQuotaReservation.created_at >= month_start,
        AuditQuotaReservation.expires_at > now,
    ))).scalar_one() or 0)
    package = (await db.execute(text("""
        SELECT monthly_audit_allowance, max_concurrent_audits, is_active
        FROM saas_plan_packages WHERE tier=:tier
    """), {"tier": str(license_obj.tier or "starter").strip().lower()})).mappings().first()
    package_limit = package["monthly_audit_allowance"] if package is not None else None
    monthly_limit = max(0, int(
        package_limit if package_limit is not None else (license_obj.max_monthly_audits or 0)
    ))
    concurrent_limit = max(0, int(
        package["max_concurrent_audits"] if package is not None and package["max_concurrent_audits"] is not None else 0
    ))
    active_reservations = int((await db.execute(select(sql_func.count(AuditQuotaReservation.id)).where(
        AuditQuotaReservation.license_id == license_obj.id,
        AuditQuotaReservation.expires_at > now,
    ))).scalar_one() or 0)
    workspace_total = int((await operational_db.execute(
        select(sql_func.count(AgencyClientWorkspace.id)).where(
            AgencyClientWorkspace.agency_id == agency.id
        )
    )).scalar_one() or 0)
    workspaces = (await operational_db.execute(
        select(AgencyClientWorkspace).where(
            AgencyClientWorkspace.agency_id == agency.id
        ).order_by(
            AgencyClientWorkspace.display_name.asc(),
            AgencyClientWorkspace.id.asc(),
        ).offset(offset).limit(limit)
    )).scalars().all()
    workspace_ids = [workspace.id for workspace in workspaces]
    usage_by_workspace = {}
    if workspace_ids:
        usage_rows = (await operational_db.execute(
            select(AgencyUsageEvent.workspace_id, sql_func.coalesce(sql_func.sum(AgencyUsageEvent.quantity), 0))
            .where(
                AgencyUsageEvent.agency_id == agency.id,
                AgencyUsageEvent.period_start == month_start,
                AgencyUsageEvent.event_type == "audit_completed",
                AgencyUsageEvent.workspace_id.in_(workspace_ids),
            ).group_by(AgencyUsageEvent.workspace_id)
        )).all()
        usage_by_workspace = {
            workspace_id: int(quantity or 0) for workspace_id, quantity in usage_rows
        }
    agency_completed = int((await operational_db.execute(
        select(sql_func.coalesce(sql_func.sum(AgencyUsageEvent.quantity), 0)).where(
            AgencyUsageEvent.agency_id == agency.id,
            AgencyUsageEvent.period_start == month_start,
            AgencyUsageEvent.event_type == "audit_completed",
        )
    )).scalar_one() or 0)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    consumed = used + pending
    return {
        "tier": license_obj.tier,
        "period_start": month_start.isoformat(),
        "period_end": next_month.isoformat(),
        "monthly_limit": monthly_limit,
        "concurrent_limit": concurrent_limit,
        "active_concurrent_audits": active_reservations,
        "account_used_and_pending": consumed,
        "account_remaining": max(0, monthly_limit - consumed),
        "agency_completed": agency_completed,
        "items": [{
            "workspace_id": workspace.id,
            "workspace_name": workspace.display_name,
            "status": workspace.status,
            "completed_audits": usage_by_workspace.get(workspace.id, 0),
        } for workspace in workspaces],
        "page": {
            "limit": limit,
            "offset": offset,
            "total": workspace_total,
            "has_more": offset + len(workspaces) < workspace_total,
        },
        "shared_quota_note": "All agency client audits and personal account audits consume the same Business license allowance and concurrency limit.",
    }


@app.get("/api/v1/account/agency/clients/{workspace_id}/website")
async def get_agency_client_website(workspace_id: str, response: Response,
                                    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
                                    operational_db: AsyncSession = Depends(get_hostinger_db)):
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency website connections are available on the Business plan.")
    from sqlalchemy import select
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key,
        AgencyAccount.status == "active",
    ))
    if agency is None:
        raise HTTPException(status_code=404, detail="Active Business agency workspace not found.")
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == agency.id,
    ))
    if workspace is None:
        raise HTTPException(status_code=404, detail="Client workspace not found.")
    site = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.agency_id == agency.id,
        AgencyClientWebsite.workspace_id == workspace.id,
        AgencyClientWebsite.status == "active",
    ))
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    checked_at = datetime.now(timezone.utc)
    if site is None:
        return {
            "connected": False,
            "workspace_id": workspace.id,
            "connection_health": "not_connected",
            "health_checked_at": checked_at.isoformat(),
        }
    last_seen = site.last_seen_at
    if last_seen is not None and last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    stale_before = checked_at - timedelta(days=7)
    connection_health = "healthy" if last_seen is not None and last_seen >= stale_before else "stale"
    return {
        "connected": True,
        "workspace_id": workspace.id,
        "site_id": site.id,
        "site_url": site.site_url,
        "site_host": site.site_host,
        "admin_email": site.admin_email,
        "plugin_version": site.plugin_version,
        "connected_at": site.connected_at.isoformat() if site.connected_at else None,
        "last_seen_at": site.last_seen_at.isoformat() if site.last_seen_at else None,
        "connection_health": connection_health,
        "health_checked_at": checked_at.isoformat(),
    }


@app.post("/api/v1/account/agency/clients/{workspace_id}/website/disconnect")
async def disconnect_agency_client_website(workspace_id: str, response: Response,
                                            license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
                                            operational_db: AsyncSession = Depends(get_hostinger_db)):
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency website management is available on the Business plan.")
    from sqlalchemy import select, update
    # Serialize with workspace archival, agency suspension and token issuance.
    # The shared lifecycle lock order is agency -> workspace -> website -> challenge.
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=404, detail="Active Business agency workspace not found.")
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == agency.id,
    ).with_for_update())
    if workspace is None or workspace.status != "active":
        raise HTTPException(status_code=404, detail="Active client workspace not found.")
    # Select the latest tenant-scoped connection, not only an active row, so
    # retries after a lost disconnect response remain safe and deterministic.
    site = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.agency_id == agency.id,
        AgencyClientWebsite.workspace_id == workspace.id,
    ).order_by(
        AgencyClientWebsite.connected_at.desc(),
        AgencyClientWebsite.id.desc(),
    ).limit(1).with_for_update())
    if site is None:
        raise HTTPException(status_code=404, detail="Client website connection not found.")
    if site.status == "disconnected":
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return {"status": "already_disconnected", "site_id": site.id}
    if site.status != "active":
        raise HTTPException(status_code=409, detail="Client website connection is not active.")
    now = datetime.now(timezone.utc)
    site.status = "disconnected"
    site.disconnected_at = now
    site.site_token_hash = None
    await operational_db.execute(update(AgencyWebsiteConnectChallenge).where(
        AgencyWebsiteConnectChallenge.agency_id == agency.id,
        AgencyWebsiteConnectChallenge.workspace_id == workspace.id,
        AgencyWebsiteConnectChallenge.consumed_at.is_(None),
    ).values(consumed_at=now))
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "disconnected", "site_id": site.id}


@app.post("/api/v1/account/agency/clients/{workspace_id}/website-connection-token")
async def create_agency_website_connection_token(
    workspace_id: str,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Issue a short-lived, single-use token for an owner-authorized client WordPress site."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency website connections are available on the Business plan.")
    from sqlalchemy import select, update
    # Serialize token issuance with other workspace connection mutations and
    # agency suspension. All agency-site lifecycle writers lock agency first.
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key,
        AgencyAccount.status == "active",
    ).with_for_update())
    if agency is None:
        raise HTTPException(status_code=404, detail="Active Business agency workspace not found.")
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == agency.id,
        AgencyClientWorkspace.status == "active",
    ).with_for_update())
    if workspace is None:
        raise HTTPException(status_code=404, detail="Active client workspace not found.")
    existing_site = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.agency_id == agency.id,
        AgencyClientWebsite.workspace_id == workspace.id,
        AgencyClientWebsite.status == "active",
    ))
    if existing_site is not None:
        raise HTTPException(status_code=409, detail="This client already has an active WordPress connection. Disconnect it before replacing the site.")
    now = datetime.now(timezone.utc)
    await operational_db.execute(update(AgencyWebsiteConnectChallenge).where(
        AgencyWebsiteConnectChallenge.agency_id == agency.id,
        AgencyWebsiteConnectChallenge.workspace_id == workspace.id,
        AgencyWebsiteConnectChallenge.consumed_at.is_(None),
    ).values(consumed_at=now))
    raw_token = secrets.token_urlsafe(36)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    challenge = AgencyWebsiteConnectChallenge(
        id=secrets.token_urlsafe(24), agency_id=agency.id, workspace_id=workspace.id,
        token_hash=token_hash, expires_at=now + timedelta(hours=24), created_at=now,
    )
    operational_db.add(challenge)
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"workspace_id": workspace.id, "workspace_name": workspace.display_name,
            "connection_token": raw_token, "expires_at": challenge.expires_at.isoformat(),
            "instructions": "Paste this one-time token into the Ecommerce Audit Agent WordPress plugin on the client's site. It can be used once within 24 hours."}


@app.post("/api/v1/integrations/wordpress/agency/sites/register", status_code=201)
async def register_agency_wordpress_site(
    payload: WordPressSiteRegister,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Consume an owner-issued workspace token and establish a separate client-site credential."""
    from sqlalchemy import select
    raw_token = (request.headers.get("x-agency-connect-token") or "").strip()
    if len(raw_token) < 32 or len(raw_token) > 200:
        raise HTTPException(status_code=401, detail="A valid agency client connection token is required.")
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    # Resolve the token's tenant without taking its row lock, then use the
    # same agency -> workspace -> challenge lock order as owner token issuance.
    # This serializes competing tokens for one workspace and avoids deadlocks
    # with issuance, which revokes any previously pending challenge.
    candidate = await operational_db.scalar(select(AgencyWebsiteConnectChallenge).where(
        AgencyWebsiteConnectChallenge.token_hash == token_hash,
        AgencyWebsiteConnectChallenge.consumed_at.is_(None),
    ))
    if candidate is None:
        raise HTTPException(status_code=401, detail="Agency connection token is invalid or already used.")
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.id == candidate.agency_id, AgencyAccount.status == "active"
    ).with_for_update())
    if agency is None:
        raise HTTPException(status_code=409, detail="Agency or client workspace is no longer active.")
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == candidate.workspace_id,
        AgencyClientWorkspace.agency_id == candidate.agency_id,
        AgencyClientWorkspace.status == "active",
    ).with_for_update())
    if workspace is None:
        raise HTTPException(status_code=409, detail="Agency or client workspace is no longer active.")
    challenge = await operational_db.scalar(select(AgencyWebsiteConnectChallenge).where(
        AgencyWebsiteConnectChallenge.id == candidate.id,
        AgencyWebsiteConnectChallenge.token_hash == token_hash,
        AgencyWebsiteConnectChallenge.consumed_at.is_(None),
    ).with_for_update())
    if challenge is None:
        raise HTTPException(status_code=401, detail="Agency connection token is invalid or already used.")
    if agency is None or workspace is None:
        challenge.consumed_at = datetime.now(timezone.utc)
        await operational_db.commit()
        raise HTTPException(status_code=409, detail="Agency or client workspace is no longer active.")
    owner_license = await db.scalar(select(SoftwareLicense).where(
        SoftwareLicense.license_key == agency.owner_license_key
    ))
    # Evaluate expiry as late as possible after tenant, challenge, and canonical
    # entitlement lookups; any of those operations may wait on database locks.
    now = datetime.now(timezone.utc)
    expires = challenge.expires_at
    if expires.tzinfo is None: expires = expires.replace(tzinfo=timezone.utc)
    if expires <= now:
        challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Agency connection token has expired.")
    if not _license_is_current(owner_license) or not plan_features(owner_license.tier)["agency_management"]:
        challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=403, detail="The agency Business subscription is not active.")
    site_url, host = _normalize_wordpress_registration_url(payload.site_url)
    admin_email = payload.admin_email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", admin_email):
        raise HTTPException(status_code=422, detail="WordPress administrator email is invalid.")
    agency_host_owner = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.agency_id == agency.id,
        AgencyClientWebsite.site_host == host,
        AgencyClientWebsite.workspace_id != workspace.id,
    ))
    if agency_host_owner is not None:
        raise HTTPException(status_code=409, detail="This website is already assigned to another client workspace in this agency. Contact the agency owner before moving it.")
    active_site = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.agency_id == agency.id,
        AgencyClientWebsite.workspace_id == workspace.id,
        AgencyClientWebsite.status == "active",
    ).with_for_update())
    if active_site is not None:
        raise HTTPException(status_code=409, detail="This client workspace already has an active website connection.")
    existing = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.workspace_id == workspace.id,
        AgencyClientWebsite.site_host == host,
    ).with_for_update())
    site_token = secrets.token_urlsafe(40)
    site_token_hash = hashlib.sha256(site_token.encode("utf-8")).hexdigest()
    if existing is None:
        existing = AgencyClientWebsite(
            id=secrets.token_urlsafe(24), agency_id=agency.id, workspace_id=workspace.id,
            site_url=site_url, site_host=host, admin_email=admin_email,
            connection_type="wordpress_plugin", status="active",
            site_token_hash=site_token_hash, plugin_version=payload.plugin_version.strip(),
            wordpress_version=payload.wordpress_version.strip() or None,
            woocommerce_version=payload.woocommerce_version.strip() or None,
            connected_at=now, last_seen_at=now,
        )
        operational_db.add(existing)
    else:
        existing.agency_id = agency.id
        existing.site_url = site_url
        existing.admin_email = admin_email
        existing.connection_type = "wordpress_plugin"
        existing.status = "active"
        existing.site_token_hash = site_token_hash
        existing.plugin_version = payload.plugin_version.strip()
        existing.wordpress_version = payload.wordpress_version.strip() or None
        existing.woocommerce_version = payload.woocommerce_version.strip() or None
        existing.connected_at = now
        existing.last_seen_at = now
        existing.disconnected_at = None
    challenge.consumed_at = now
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"site_id": existing.id, "workspace_id": workspace.id,
            "workspace_name": workspace.display_name, "site_url": existing.site_url,
            "agency_site_token": site_token, "connected_at": now.isoformat(),
            "message": "Client WordPress site connected. Store the returned site credential securely; it is shown only once."}


@app.get("/api/v1/integrations/wordpress/agency/sites/status")
async def get_agency_wordpress_site_status(request: Request, response: Response,
                                           db: AsyncSession = Depends(get_async_db),
                                           operational_db: AsyncSession = Depends(get_hostinger_db)):
    from sqlalchemy import select
    raw_token = (request.headers.get("x-agency-site-token") or "").strip()
    if len(raw_token) < 32 or len(raw_token) > 200:
        raise HTTPException(status_code=401, detail="Agency site authentication is required.")
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    # Resolve the credential first, then serialize the heartbeat with suspension,
    # workspace archival and disconnect using agency -> workspace -> website locks.
    candidate = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.site_token_hash == token_hash,
        AgencyClientWebsite.status == "active",
    ))
    if candidate is None:
        raise HTTPException(status_code=404, detail="Agency WordPress connection is no longer active.")
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.id == candidate.agency_id,
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=403, detail="Agency Business subscription or client workspace is inactive.")
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == candidate.workspace_id,
        AgencyClientWorkspace.agency_id == agency.id,
    ).with_for_update())
    if workspace is None or workspace.status != "active":
        raise HTTPException(status_code=403, detail="Agency Business subscription or client workspace is inactive.")
    site = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.id == candidate.id,
        AgencyClientWebsite.agency_id == agency.id,
        AgencyClientWebsite.workspace_id == workspace.id,
        AgencyClientWebsite.site_token_hash == token_hash,
        AgencyClientWebsite.status == "active",
    ).with_for_update())
    if site is None:
        raise HTTPException(status_code=404, detail="Agency WordPress connection is no longer active.")
    owner_license = await db.scalar(select(SoftwareLicense).where(
        SoftwareLicense.license_key == agency.owner_license_key
    ))
    if not _license_is_current(owner_license) or not plan_features(owner_license.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency Business subscription or client workspace is inactive.")
    site.last_seen_at = datetime.now(timezone.utc)
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "connected", "site_id": site.id, "site_url": site.site_url,
            "workspace_id": workspace.id, "workspace_name": workspace.display_name,
            "agency_entitlement": "active", "last_seen_at": site.last_seen_at.isoformat()}


@app.post("/api/v1/integrations/wordpress/agency/sites/disconnect")
async def disconnect_agency_wordpress_site(request: Request, response: Response,
                                           operational_db: AsyncSession = Depends(get_hostinger_db)):
    from sqlalchemy import select, update
    raw_token = (request.headers.get("x-agency-site-token") or "").strip()
    if len(raw_token) < 32 or len(raw_token) > 200:
        raise HTTPException(status_code=401, detail="Agency site authentication is required.")
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    # Resolve tenant identity without a row lock, then follow the same
    # agency -> workspace -> website order used by heartbeat, token issuance,
    # archive and suspension. This prevents cross-workflow lock inversion.
    candidate = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.site_token_hash == token_hash,
        AgencyClientWebsite.status == "active",
    ))
    if candidate is None:
        raise HTTPException(status_code=404, detail="Agency WordPress connection not found.")
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.id == candidate.agency_id,
    ).with_for_update())
    if agency is None:
        raise HTTPException(status_code=404, detail="Agency WordPress connection not found.")
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == candidate.workspace_id,
        AgencyClientWorkspace.agency_id == agency.id,
    ).with_for_update())
    if workspace is None:
        raise HTTPException(status_code=404, detail="Agency WordPress connection not found.")
    site = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.id == candidate.id,
        AgencyClientWebsite.agency_id == agency.id,
        AgencyClientWebsite.workspace_id == workspace.id,
        AgencyClientWebsite.site_token_hash == token_hash,
        AgencyClientWebsite.status == "active",
    ).with_for_update())
    if site is None:
        raise HTTPException(status_code=404, detail="Agency WordPress connection not found.")
    disconnected_at = datetime.now(timezone.utc)
    site.status = "disconnected"
    site.disconnected_at = disconnected_at
    site.site_token_hash = None
    # A pending connection token must not be usable after the currently
    # connected site is disconnected; issuance and claim share these locks.
    await operational_db.execute(update(AgencyWebsiteConnectChallenge).where(
        AgencyWebsiteConnectChallenge.agency_id == agency.id,
        AgencyWebsiteConnectChallenge.workspace_id == workspace.id,
        AgencyWebsiteConnectChallenge.consumed_at.is_(None),
    ).values(consumed_at=disconnected_at))
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "disconnected", "site_id": site.id}


@app.post("/api/v1/agency/team/auth/request-code")
async def request_agency_team_login(payload: AgencyTeamLoginRequest, response: Response,
                                    db: AsyncSession = Depends(get_async_db),
                                    operational_db: AsyncSession = Depends(get_hostinger_db)):
    """Send an OTP only to an accepted, active agency teammate; response is enumeration-safe."""
    from sqlalchemy import select, update
    email = payload.email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    generic = {"status": "accepted", "message": "If an active agency team account exists, a sign-in code will be sent."}
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    # Serialize all OTP activity for this email across agencies before selecting
    # a membership. Agency/member lifecycle locks follow in their canonical order.
    await _lock_customer_login_email(operational_db, email)
    candidate = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.normalized_email == email,
        AgencyTeamMember.status == "active",
    ).order_by(AgencyTeamMember.accepted_at.desc()).limit(1))
    if candidate is None:
        response.headers["Cache-Control"] = "no-store, private"
        return generic
    # Serialize code issuance with administrator suspension before locking the
    # membership. This avoids member -> agency lock inversion with suspension.
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.id == candidate.agency_id
    ).with_for_update())
    if agency is None or agency.status != "active":
        response.headers["Cache-Control"] = "no-store, private"
        return generic
    member = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.id == candidate.id,
        AgencyTeamMember.agency_id == agency.id,
        AgencyTeamMember.normalized_email == email,
        AgencyTeamMember.status == "active",
    ).with_for_update())
    if member is None:
        response.headers["Cache-Control"] = "no-store, private"
        return generic
    owner_license = await db.scalar(select(SoftwareLicense).where(
        SoftwareLicense.license_key == agency.owner_license_key
    ))
    if not _license_is_current(owner_license) or not plan_features(owner_license.tier)["agency_management"]:
        response.headers["Cache-Control"] = "no-store, private"
        return generic
    auth_secret = os.getenv("ACCOUNT_AUTH_SECRET", "").strip()
    if len(auth_secret) < 32:
        raise HTTPException(status_code=503, detail="Agency team sign-in is temporarily unavailable.")
    now = datetime.now(timezone.utc)
    recent = await operational_db.scalar(select(AgencyTeamLoginChallenge).where(
        AgencyTeamLoginChallenge.email == email,
    ).order_by(AgencyTeamLoginChallenge.created_at.desc()).limit(1))
    if recent is not None:
        recent_created = recent.created_at
        if recent_created.tzinfo is None:
            recent_created = recent_created.replace(tzinfo=timezone.utc)
        if recent_created > now - timedelta(seconds=60):
            response.headers["Cache-Control"] = "no-store, private"
            return generic
    await operational_db.execute(update(AgencyTeamLoginChallenge).where(
        AgencyTeamLoginChallenge.email == email,
        AgencyTeamLoginChallenge.consumed_at.is_(None),
    ).values(consumed_at=now))
    code = f"{secrets.randbelow(1000000):06d}"
    challenge_id = secrets.token_urlsafe(24)
    digest = hmac.new(auth_secret.encode(), f"{challenge_id}:{email}:{code}".encode(), hashlib.sha256).hexdigest()
    challenge = AgencyTeamLoginChallenge(
        id=challenge_id, agency_id=agency.id, team_member_id=member.id, email=email,
        code_hash=digest, expires_at=now + timedelta(minutes=10), attempts=0, created_at=now,
    )
    operational_db.add(challenge)
    await operational_db.commit()
    try:
        await asyncio.to_thread(_send_account_login_code, email, code)
    except Exception as exc:
        challenge.consumed_at = datetime.now(timezone.utc)
        await operational_db.commit()
        logger.warning("Agency team sign-in email delivery failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Unable to deliver a sign-in code right now.") from exc
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return generic


@app.post("/api/v1/agency/team/auth/verify-code")
async def verify_agency_team_login(payload: AgencyTeamLoginVerify, request: Request, response: Response,
                                   db: AsyncSession = Depends(get_async_db),
                                   operational_db: AsyncSession = Depends(get_hostinger_db)):
    """Consume a one-time OTP and issue a 12-hour revocable team session."""
    from sqlalchemy import select
    email = payload.email.strip().lower()
    if not re.fullmatch(r"\d{6}", payload.code):
        raise HTTPException(status_code=422, detail="Sign-in code must contain six digits.")
    auth_secret = os.getenv("ACCOUNT_AUTH_SECRET", "").strip()
    if len(auth_secret) < 32:
        raise HTTPException(status_code=503, detail="Agency team sign-in is temporarily unavailable.")
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    # The per-email lock serializes OTP verification with requests across every
    # agency sharing this address. Read the challenge only after acquiring it so
    # the selected challenge cannot become stale while this request waits.
    await _lock_customer_login_email(operational_db, email)
    now = datetime.now(timezone.utc)
    # Continue with agency -> challenge locks, matching suspension/revocation.
    candidate = await operational_db.scalar(select(AgencyTeamLoginChallenge).where(
        AgencyTeamLoginChallenge.email == email,
        AgencyTeamLoginChallenge.consumed_at.is_(None),
    ).order_by(AgencyTeamLoginChallenge.created_at.desc()).limit(1))
    if candidate is None:
        raise HTTPException(status_code=401, detail="Sign-in code is invalid or expired.")
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.id == candidate.agency_id
    ).with_for_update())
    if agency is None or agency.status != "active":
        candidate.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Agency team account is unavailable.")
    challenge = await operational_db.scalar(select(AgencyTeamLoginChallenge).where(
        AgencyTeamLoginChallenge.id == candidate.id,
        AgencyTeamLoginChallenge.email == email,
        AgencyTeamLoginChallenge.consumed_at.is_(None),
    ).with_for_update())
    if challenge is None:
        raise HTTPException(status_code=401, detail="Sign-in code is invalid or expired.")
    expiry = challenge.expires_at
    if expiry.tzinfo is None: expiry = expiry.replace(tzinfo=timezone.utc)
    if expiry <= now or challenge.attempts >= 5:
        challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Sign-in code is invalid or expired.")
    expected = hmac.new(auth_secret.encode(), f"{challenge.id}:{email}:{payload.code}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, challenge.code_hash):
        challenge.attempts += 1
        if challenge.attempts >= 5: challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Sign-in code is invalid or expired.")
    member = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.id == challenge.team_member_id,
        AgencyTeamMember.agency_id == challenge.agency_id,
        AgencyTeamMember.normalized_email == email,
        AgencyTeamMember.status == "active",
    ))
    if member is None:
        challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=401, detail="Agency team account is unavailable.")
    owner_license = await db.scalar(select(SoftwareLicense).where(
        SoftwareLicense.license_key == agency.owner_license_key
    ))
    if not _license_is_current(owner_license) or not plan_features(owner_license.tier)["agency_management"]:
        challenge.consumed_at = now
        await operational_db.commit()
        raise HTTPException(status_code=403, detail="The agency Business subscription is not active.")
    challenge.consumed_at = now
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    operational_db.add(AgencyTeamSession(
        token_hash=token_hash, agency_id=agency.id, team_member_id=member.id, email=email,
        expires_at=now + timedelta(hours=12), created_at=now,
        user_agent=(request.headers.get("user-agent") or "")[:500],
    ))
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"access_token": raw_token, "token_type": "bearer", "expires_in": 43200,
            "email": email, "role": member.role, "agency_id": agency.id}


@app.get("/api/v1/agency/team/auth/me")
async def get_agency_team_identity(response: Response, identity=Depends(require_agency_team_session)):
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"email": identity["member"].email, "role": identity["member"].role,
            "agency_id": identity["agency"].id, "session_expires_at": identity["session"].expires_at.isoformat()}


@app.get("/api/v1/agency/team/branding")
async def get_agency_team_branding(
    response: Response,
    identity=Depends(require_agency_team_session),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return the owning agency's entitled saved branding identity to its authenticated team portal."""
    from sqlalchemy import select
    owner_license = identity.get("owner_license")
    branding_enabled = bool(
        owner_license and plan_features(owner_license.tier)["white_label_branding"]
    )
    item = await operational_db.scalar(select(CustomerBranding).where(
        CustomerBranding.license_key == identity["agency"].owner_license_key
    )) if branding_enabled else None
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "brand_name": item.brand_name if item else (owner_license.client_name if owner_license else "Agency team portal"),
        "logo_url": item.logo_url if item else None,
        "logo_stored": bool(item and item.logo_storage_key),
        "primary_color": item.primary_color if item else "#155a8a",
        "configured": item is not None,
        "updated_at": item.updated_at.isoformat() if item and item.updated_at else None,
    }


@app.get("/api/v1/agency/team/branding/logo", response_class=Response)
async def get_agency_team_branding_logo(
    identity=Depends(require_agency_team_session),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Stream the entitled agency owner's private logo to an authenticated teammate."""
    if not plan_features(identity["owner_license"].tier)["white_label_branding"]:
        raise HTTPException(status_code=403, detail="White-label branding is not included in this plan.")
    from sqlalchemy import select
    item = await operational_db.scalar(select(CustomerBranding).where(
        CustomerBranding.license_key == identity["agency"].owner_license_key
    ))
    if item is None or not item.logo_storage_key:
        raise HTTPException(status_code=404, detail="No uploaded agency logo is available.")
    await operational_db.commit()
    try:
        logo_bytes = await asyncio.to_thread(
            download_file, item.logo_storage_key, item.logo_sha256
        )
    except HostingerStorageError as exc:
        logger.error(
            "Agency team brand logo read failed (error_type=%s)",
            type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail="Agency logo storage is temporarily unavailable.") from None
    mime_type = item.logo_mime_type if item.logo_mime_type in {"image/png", "image/jpeg", "image/webp"} else "application/octet-stream"
    return Response(
        content=logo_bytes,
        media_type=mime_type,
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "inline; filename=agency-brand-logo",
        },
    )


@app.post("/api/v1/agency/team/auth/logout")
async def logout_agency_team_session(response: Response, identity=Depends(require_agency_team_session),
                                     operational_db: AsyncSession = Depends(get_hostinger_db)):
    identity["session"].revoked_at = datetime.now(timezone.utc)
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    return {"status": "logged_out"}


@app.get("/api/v1/agency/team/workspaces/{workspace_id}/audit-results")
async def list_agency_team_workspace_audit_results(
    workspace_id: str,
    response: Response,
    batch_id: str | None = Query(default=None, min_length=1, max_length=64),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0, le=1000000),
    identity=Depends(require_agency_team_session),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return structured audit evidence only within a teammate's explicitly granted workspace."""
    from sqlalchemy import select
    # The session dependency already holds agency/member locks. Continue in the
    # shared lifecycle order: workspace -> grant, matching grant revocation.
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == identity["agency"].id,
        AgencyClientWorkspace.status == "active",
    ).with_for_update())
    if workspace is None:
        raise HTTPException(status_code=404, detail="Active client workspace not found.")
    grant = await operational_db.scalar(select(AgencyWorkspaceAccess).where(
        AgencyWorkspaceAccess.agency_id == identity["agency"].id,
        AgencyWorkspaceAccess.team_member_id == identity["member"].id,
        AgencyWorkspaceAccess.workspace_id == workspace.id,
    ).with_for_update())
    if grant is None:
        raise HTTPException(status_code=403, detail="You do not have access to this client workspace.")
    statement = select(WebsiteScanJob, WebsiteScanResult).join(
        ScanBatch, ScanBatch.id == WebsiteScanJob.batch_id
    ).outerjoin(WebsiteScanResult, WebsiteScanResult.job_id == WebsiteScanJob.id).where(
        ScanBatch.license_key == identity["agency"].owner_license_key,
        ScanBatch.workspace_id == workspace.id,
    )
    if batch_id:
        statement = statement.where(ScanBatch.id == batch_id)
    rows = (await operational_db.execute(
        statement.order_by(WebsiteScanJob.created_at.desc()).offset(offset).limit(limit)
    )).all()
    def decoded(raw, fallback):
        try:
            return json.loads(raw) if raw else fallback
        except (TypeError, ValueError):
            return fallback
    def decoded_list(raw, maximum):
        value = decoded(raw, [])
        return value[:maximum] if isinstance(value, list) else []
    result_ids = [result.id for _, result in rows if result is not None]
    evidence_by_result = {}
    if result_ids:
        evidence_rows = (await operational_db.execute(
            select(ScanEvidenceFile).where(
                ScanEvidenceFile.result_id.in_(result_ids),
                ScanEvidenceFile.license_key == identity["agency"].owner_license_key,
                ScanEvidenceFile.status == "available",
                ScanEvidenceFile.deleted_at.is_(None),
                ScanEvidenceFile.expires_at > datetime.now(timezone.utc),
            )
        )).scalars().all()
        for evidence_row in evidence_rows:
            if available_evidence(evidence_row):
                evidence_by_result.setdefault(evidence_row.result_id, []).append(evidence_row)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    items = []
    for job, result in rows:
        result_payload = None
        if result is not None:
            findings = decoded_list(result.findings_json, 200)
            findings = add_private_screenshot_links(
                findings,
                evidence_by_result.get(result.id, []),
                target_url=result.target_url,
                url_for_evidence=lambda evidence_id, job_id=job.id: (
                    f"/api/v1/agency/team/workspaces/{workspace.id}/scan-jobs/"
                    f"{job_id}/screenshots/{evidence_id}"
                ),
            )
            result_payload = {
            "status": result.status, "overall_score": result.overall_score,
            "finding_count": result.finding_count,
            "findings": findings,
            "check_outcomes": decoded_list(result.check_outcomes_json, 300),
            "coverage": decoded(result.coverage_json, {}),
            "summary": decoded(result.summary_json, {}),
            "created_at": result.created_at.isoformat() if result.created_at else None,
            "report_url": (
                f"/api/v1/agency/team/workspaces/{workspace.id}/scan-jobs/"
                f"{job.id}/report.pdf"
            ) if job.status == "completed" and result.status == "completed" else None,
        }
        items.append({
            "job_id": job.id, "batch_id": job.batch_id, "url": job.target_url,
            "status": job.status, "attempt_count": job.attempt_count,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
            "result": result_payload,
        })
    return {"workspace_id": workspace.id, "workspace_name": workspace.display_name, "items": items, "limit": limit, "offset": offset}


@app.get(
    "/api/v1/agency/team/workspaces/{workspace_id}/scan-jobs/{job_id}/screenshots/{evidence_id}",
    response_class=Response,
)
async def download_agency_scan_screenshot(
    workspace_id: str,
    job_id: str,
    evidence_id: str,
    response: Response,
    identity=Depends(require_agency_team_session),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    from sqlalchemy import select

    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    if not is_evidence_id(evidence_id):
        raise HTTPException(status_code=404, detail="Scan screenshot not found.")
    workspace, job, result = await _agency_team_scan_job_scope(
        operational_db, identity, workspace_id, job_id
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Scan screenshot not found.")
    evidence = await operational_db.scalar(select(ScanEvidenceFile).where(
        ScanEvidenceFile.id == evidence_id,
        ScanEvidenceFile.job_id == job.id,
        ScanEvidenceFile.result_id == result.id,
        ScanEvidenceFile.license_key == identity["agency"].owner_license_key,
        ScanEvidenceFile.status == "available",
        ScanEvidenceFile.deleted_at.is_(None),
    ))
    if evidence is None or not available_evidence(evidence):
        raise HTTPException(status_code=404, detail="Scan screenshot not found.")
    await operational_db.commit()
    try:
        image_bytes = await asyncio.to_thread(download_file, evidence.storage_key, evidence.sha256)
    except HostingerStorageError as exc:
        logger.warning(
            "Agency scan screenshot read failed (job_id=%s, error_type=%s)",
            job.id,
            type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail="Screenshot storage is temporarily unavailable.") from None
    return Response(
        content=image_bytes,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'inline; filename="audit-evidence.jpg"',
        },
    )


@app.get(
    "/api/v1/agency/team/workspaces/{workspace_id}/scan-jobs/{job_id}/report.pdf",
    response_class=Response,
)
async def download_agency_scan_report(
    workspace_id: str,
    job_id: str,
    response: Response,
    identity=Depends(require_agency_team_session),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    _workspace, job, result = await _agency_team_scan_job_scope(
        operational_db, identity, workspace_id, job_id
    )
    if job.status != "completed" or result is None or result.status != "completed":
        raise HTTPException(status_code=404, detail="Completed scan report not found.")
    await operational_db.commit()
    try:
        pdf_bytes = await render_scan_result_pdf(
            operational_db,
            job_id=job.id,
            license_key=identity["agency"].owner_license_key,
            target_url=result.target_url,
            result_id=result.id,
            findings=json.loads(result.findings_json or "[]"),
            check_outcomes=json.loads(result.check_outcomes_json or "[]"),
            coverage=json.loads(result.coverage_json or "{}"),
            summary=json.loads(result.summary_json or "{}"),
            client_name=_workspace.display_name,
            branding_enabled=plan_features(identity["owner_license"].tier)["white_label_branding"],
        )
    except Exception as exc:
        logger.error(
            "Agency scan report rendering failed (job_id=%s, error_type=%s)",
            job.id,
            type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail="The saved scan report could not be rendered.") from None
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'attachment; filename="agency-client-audit.pdf"',
        },
    )


@app.get("/api/v1/agency/team/workspaces")
async def list_agency_team_workspaces(
    response: Response,
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000000),
    identity=Depends(require_agency_team_session),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    from sqlalchemy import select, func
    rows = (await operational_db.execute(
        select(AgencyClientWorkspace, AgencyWorkspaceAccess.role)
        .join(AgencyWorkspaceAccess, AgencyWorkspaceAccess.workspace_id == AgencyClientWorkspace.id)
        .where(
            AgencyWorkspaceAccess.agency_id == identity["agency"].id,
            AgencyWorkspaceAccess.team_member_id == identity["member"].id,
            AgencyClientWorkspace.agency_id == identity["agency"].id,
            AgencyClientWorkspace.status == "active",
        ).order_by(AgencyClientWorkspace.id.asc()).offset(offset).limit(limit).with_for_update()
    )).all()
    # Lock rows in stable workspace-ID order to match grant mutation ordering;
    # restore the customer-facing name sort within this bounded page.
    rows.sort(key=lambda row: ((row[0].display_name or "").casefold(), row[0].id))
    total = int((await operational_db.execute(
        select(func.count(AgencyClientWorkspace.id))
        .join(AgencyWorkspaceAccess, AgencyWorkspaceAccess.workspace_id == AgencyClientWorkspace.id)
        .where(
            AgencyWorkspaceAccess.agency_id == identity["agency"].id,
            AgencyWorkspaceAccess.team_member_id == identity["member"].id,
            AgencyClientWorkspace.agency_id == identity["agency"].id,
            AgencyClientWorkspace.status == "active",
        )
    )).scalar_one() or 0)
    workspace_ids = [workspace.id for workspace, _role in rows]
    website_by_workspace = {}
    checked_at = datetime.now(timezone.utc)
    if workspace_ids:
        ranked_websites = select(
            AgencyClientWebsite.workspace_id.label("workspace_id"),
            AgencyClientWebsite.site_host.label("site_host"),
            AgencyClientWebsite.plugin_version.label("plugin_version"),
            AgencyClientWebsite.last_seen_at.label("last_seen_at"),
            func.row_number().over(
                partition_by=AgencyClientWebsite.workspace_id,
                order_by=(
                    AgencyClientWebsite.connected_at.desc(),
                    AgencyClientWebsite.id.desc(),
                ),
            ).label("site_rank"),
        ).where(
            AgencyClientWebsite.agency_id == identity["agency"].id,
            AgencyClientWebsite.workspace_id.in_(workspace_ids),
            AgencyClientWebsite.status == "active",
        ).subquery("ranked_agency_team_websites")
        website_rows = (await operational_db.execute(
            select(
                ranked_websites.c.workspace_id,
                ranked_websites.c.site_host,
                ranked_websites.c.plugin_version,
                ranked_websites.c.last_seen_at,
            ).where(ranked_websites.c.site_rank == 1)
        )).all()
        stale_before = checked_at - timedelta(days=7)
        for website in website_rows:
            last_seen = website.last_seen_at
            if last_seen is not None and last_seen.tzinfo is None:
                last_seen = last_seen.replace(tzinfo=timezone.utc)
            website_by_workspace[website.workspace_id] = {
                "connected": True,
                "site_host": website.site_host,
                "plugin_version": website.plugin_version,
                "last_seen_at": last_seen.isoformat() if last_seen else None,
                "connection_health": "healthy" if last_seen is not None and last_seen >= stale_before else "stale",
                "health_checked_at": checked_at.isoformat(),
            }
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "items": [{
            "id": workspace.id,
            "display_name": workspace.display_name,
            "role": role,
            "website": website_by_workspace.get(workspace.id, {
                "connected": False,
                "connection_health": "not_connected",
                "health_checked_at": checked_at.isoformat(),
            }),
        } for workspace, role in rows],
        "page": {"limit": limit, "offset": offset, "total": total, "has_more": offset + len(rows) < total},
    }


@app.get("/api/v1/agency/team/workspaces/{workspace_id}/audits")
async def list_agency_team_workspace_audits(workspace_id: str, response: Response,
                                            limit: int = Query(50, ge=1, le=200),
                                            offset: int = Query(0, ge=0, le=1000000),
                                            identity=Depends(require_agency_team_session),
                                            operational_db: AsyncSession = Depends(get_hostinger_db)):
    """List only audit batches in workspaces explicitly granted to the signed-in teammate."""
    from sqlalchemy import select
    # The session dependency already holds agency/member locks. Continue in the
    # shared lifecycle order: workspace -> grant, matching grant revocation.
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == identity["agency"].id,
        AgencyClientWorkspace.status == "active",
    ).with_for_update())
    if workspace is None:
        raise HTTPException(status_code=404, detail="Client workspace not found.")
    grant = await operational_db.scalar(select(AgencyWorkspaceAccess).where(
        AgencyWorkspaceAccess.agency_id == identity["agency"].id,
        AgencyWorkspaceAccess.team_member_id == identity["member"].id,
        AgencyWorkspaceAccess.workspace_id == workspace.id,
    ).with_for_update())
    if grant is None:
        raise HTTPException(status_code=403, detail="You do not have access to this client workspace.")
    batches = (await operational_db.execute(select(ScanBatch).where(
        ScanBatch.license_key == identity["agency"].owner_license_key,
        ScanBatch.workspace_id == workspace.id,
    ).order_by(ScanBatch.created_at.desc(), ScanBatch.batch_number.desc()).offset(offset).limit(limit))).scalars().all()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"workspace_id": workspace.id, "workspace_name": workspace.display_name, "items": [{
        "id": item.id, "batch_number": item.batch_number, "total_urls": item.total_urls,
        "queued": item.queued_count, "processing": item.processing_count,
        "completed": item.completed_count, "failed": item.failed_count,
        "cancelled": item.cancelled_count, "status": item.status,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "completed_at": item.completed_at.isoformat() if item.completed_at else None,
    } for item in batches], "limit": limit, "offset": offset}


@app.post("/api/v1/agency/team/workspaces/{workspace_id}/scan-batches", status_code=202)
async def submit_agency_team_workspace_scans(
    workspace_id: str,
    payload: AgencyTeamScanSubmission,
    request: Request,
    response: Response,
    identity=Depends(require_agency_team_session),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Let assigned agency admins/analysts queue client scans under the shared Business allowance."""
    from sqlalchemy import select
    from scan_api import _normalize_bulk_target, _validate_single_site_submission
    from scan_queue import enqueue_scan_request

    # Continue the session dependency's agency -> member locks with
    # workspace -> grant -> site, matching owner disconnect and grant revocation.
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == identity["agency"].id,
        AgencyClientWorkspace.status == "active",
    ).with_for_update())
    if workspace is None:
        raise HTTPException(status_code=404, detail="Active client workspace not found.")
    grant = await operational_db.scalar(select(AgencyWorkspaceAccess).where(
        AgencyWorkspaceAccess.agency_id == identity["agency"].id,
        AgencyWorkspaceAccess.team_member_id == identity["member"].id,
        AgencyWorkspaceAccess.workspace_id == workspace.id,
    ).with_for_update())
    if grant is None:
        raise HTTPException(status_code=403, detail="You do not have access to this client workspace.")
    if grant.role not in {"admin", "analyst"}:
        raise HTTPException(status_code=403, detail="Your workspace role is read-only and cannot submit audits.")

    site = await operational_db.scalar(select(AgencyClientWebsite).where(
        AgencyClientWebsite.agency_id == identity["agency"].id,
        AgencyClientWebsite.workspace_id == workspace.id,
        AgencyClientWebsite.status == "active",
    ).with_for_update())
    if site is None:
        raise HTTPException(status_code=409, detail="Connect and verify this client's WordPress website before submitting audits.")

    normalized = []
    invalid_indexes = []
    for index, raw_url in enumerate(payload.urls):
        try:
            normalized.append(_normalize_bulk_target(raw_url))
        except (ValueError, TypeError):
            invalid_indexes.append(index)
    if invalid_indexes:
        raise HTTPException(status_code=422, detail={
            "message": "One or more website URLs are invalid.",
            "invalid_url_indexes": invalid_indexes[:100],
            "invalid_count": len(invalid_indexes),
        })
    try:
        _validate_single_site_submission(normalized)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    for target in normalized:
        parsed_target = urlsplit(target)
        submitted_host = (parsed_target.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
        if parsed_target.scheme.lower() != "https" or submitted_host != site.site_host:
            raise HTTPException(status_code=422, detail="Every audit URL must use HTTPS and belong to the WordPress website connected to this workspace.")

    owner_license = identity["owner_license"]
    try:
        result = await enqueue_scan_request(
            operational_db,
            license_key=owner_license.license_key,
            package_tier=owner_license.tier,
            urls=normalized,
            request_id=payload.request_id,
            requested_by=identity["member"].email,
            workspace_id=workspace.id,
            batch_size=10,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Agency scan queue is temporarily unavailable.") from exc
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "accepted",
        "workspace_id": workspace.id,
        "workspace_name": workspace.display_name,
        "message": "Client audit URLs have been queued under the shared Business allowance.",
        **result,
    }


@app.get("/api/v1/account/agency/clients/{workspace_id}/audit-results")
async def list_business_agency_client_audit_results(
    workspace_id: str,
    response: Response,
    batch_id: str | None = Query(default=None, min_length=1, max_length=64),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0, le=1000000),
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return saved structured audit findings/evidence for one owner's client workspace."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency client audit results are available on the Business plan.")
    from sqlalchemy import select
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key,
        AgencyAccount.status == "active",
    ))
    if agency is None:
        raise HTTPException(status_code=404, detail="Business agency workspace was not found.")
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == agency.id,
        AgencyClientWorkspace.status == "active",
    ))
    if workspace is None:
        raise HTTPException(status_code=404, detail="Active client workspace was not found.")
    statement = select(WebsiteScanJob, WebsiteScanResult).join(
        ScanBatch, ScanBatch.id == WebsiteScanJob.batch_id
    ).outerjoin(WebsiteScanResult, WebsiteScanResult.job_id == WebsiteScanJob.id).where(
        ScanBatch.license_key == license_obj.license_key,
        ScanBatch.workspace_id == workspace.id,
    )
    if batch_id:
        statement = statement.where(ScanBatch.id == batch_id)
    rows = (await operational_db.execute(
        statement.order_by(WebsiteScanJob.created_at.desc()).offset(offset).limit(limit)
    )).all()
    def decoded(raw, fallback):
        try:
            return json.loads(raw) if raw else fallback
        except (TypeError, ValueError):
            return fallback
    def decoded_list(raw, maximum):
        value = decoded(raw, [])
        return value[:maximum] if isinstance(value, list) else []
    result_ids = [result.id for _, result in rows if result is not None]
    evidence_by_result = {}
    if result_ids:
        evidence_rows = (await operational_db.execute(
            select(ScanEvidenceFile).where(
                ScanEvidenceFile.result_id.in_(result_ids),
                ScanEvidenceFile.license_key == license_obj.license_key,
                ScanEvidenceFile.status == "available",
                ScanEvidenceFile.deleted_at.is_(None),
                ScanEvidenceFile.expires_at > datetime.now(timezone.utc),
            )
        )).scalars().all()
        for evidence_row in evidence_rows:
            if available_evidence(evidence_row):
                evidence_by_result.setdefault(evidence_row.result_id, []).append(evidence_row)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    items = []
    for job, result in rows:
        result_payload = None
        if result is not None:
            findings = decoded_list(result.findings_json, 200)
            findings = add_private_screenshot_links(
                findings,
                evidence_by_result.get(result.id, []),
                target_url=result.target_url,
                url_for_evidence=lambda evidence_id, job_id=job.id: (
                    f"/api/v1/scan-jobs/{job_id}/screenshots/{evidence_id}"
                ),
            )
            result_payload = {
            "status": result.status, "overall_score": result.overall_score,
            "finding_count": result.finding_count,
            "findings": findings,
            "check_outcomes": decoded(result.check_outcomes_json, [])[:300],
            "coverage": decoded(result.coverage_json, {}),
            "summary": decoded(result.summary_json, {}),
            "created_at": result.created_at.isoformat() if result.created_at else None,
            "report_url": (
                f"/api/v1/scan-jobs/{job.id}/report.pdf"
            ) if job.status == "completed" and result.status == "completed" else None,
        }
        items.append({
            "job_id": job.id, "batch_id": job.batch_id, "url": job.target_url,
            "status": job.status, "attempt_count": job.attempt_count,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
            "result": result_payload,
        })
    return {"workspace_id": workspace.id, "workspace_name": workspace.display_name, "items": items, "limit": limit, "offset": offset}


@app.get("/api/v1/account/agency/clients/{workspace_id}/audits")
async def list_business_agency_client_audits(
    workspace_id: str,
    response: Response,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=1000000),
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return audit batches attributed to one client workspace within the owner's agency."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency client audit history is available on the Business plan.")
    from sqlalchemy import select
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key,
        AgencyAccount.status == "active",
    ))
    if agency is None:
        raise HTTPException(status_code=404, detail="Business agency workspace was not found.")
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == agency.id,
    ))
    if workspace is None:
        raise HTTPException(status_code=404, detail="Client workspace was not found in this agency.")
    batches = (await operational_db.execute(
        select(ScanBatch).where(
            ScanBatch.license_key == license_obj.license_key,
            ScanBatch.workspace_id == workspace.id,
        ).order_by(ScanBatch.created_at.desc(), ScanBatch.batch_number.desc())
        .offset(offset).limit(limit)
    )).scalars().all()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "workspace_id": workspace.id,
        "workspace_name": workspace.display_name,
        "items": [{
            "id": item.id,
            "request_id": item.request_id,
            "batch_number": item.batch_number,
            "total_urls": item.total_urls,
            "queued": item.queued_count,
            "processing": item.processing_count,
            "completed": item.completed_count,
            "failed": item.failed_count,
            "cancelled": item.cancelled_count,
            "status": item.status,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "completed_at": item.completed_at.isoformat() if item.completed_at else None,
        } for item in batches],
        "limit": limit,
        "offset": offset,
    }


@app.get("/api/v1/account/agency/team")
async def list_business_agency_team(
    response: Response,
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000000),
    workspace_ids: list[str] = Query(default=[], max_length=100),
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency team management is available on the Business plan.")
    from sqlalchemy import select, func as sql_func
    # Match the admin suspension lock order: agency first, then member/grants.
    # A concurrent suspension therefore commits before a new invite can be persisted.
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=404, detail="Active agency workspace was not found.")
    member_filter = AgencyTeamMember.agency_id == agency.id
    total = int((await operational_db.execute(
        select(sql_func.count(AgencyTeamMember.id)).where(member_filter)
    )).scalar_one() or 0)
    members = (await operational_db.execute(select(AgencyTeamMember).where(
        member_filter
    ).order_by(
        AgencyTeamMember.created_at.desc(),
        AgencyTeamMember.id.desc(),
    ).offset(offset).limit(limit))).scalars().all()
    member_ids = [item.id for item in members]
    access_rows = []
    if member_ids and workspace_ids:
        access_rows = (await operational_db.execute(
            select(AgencyWorkspaceAccess, AgencyClientWorkspace.display_name)
            .join(AgencyClientWorkspace, AgencyClientWorkspace.id == AgencyWorkspaceAccess.workspace_id)
            .where(
                AgencyWorkspaceAccess.agency_id == agency.id,
                AgencyWorkspaceAccess.team_member_id.in_(member_ids),
                AgencyClientWorkspace.agency_id == agency.id,
                AgencyWorkspaceAccess.workspace_id.in_(workspace_ids),
            )
        )).all()
    access_by_member = {}
    for access, workspace_name in access_rows:
        access_by_member.setdefault(access.team_member_id, []).append({
            "workspace_id": access.workspace_id,
            "workspace_name": workspace_name,
            "role": access.role,
        })
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"items": [{
        "id": item.id, "email": item.email, "role": item.role, "status": item.status,
        "workspaces": access_by_member.get(item.id, []),
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "accepted_at": item.accepted_at.isoformat() if item.accepted_at else None,
        "invitation_expires_at": item.invitation_expires_at.isoformat() if item.invitation_expires_at else None,
    } for item in members],
        "page": {
            "limit": limit,
            "offset": offset,
            "total": total,
            "has_more": offset + len(members) < total,
        },
    }


@app.post("/api/v1/account/agency/team/invitations", status_code=201)
async def invite_business_agency_team_member(
    payload: AgencyTeamInviteCreate,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Create a short-lived, email-verified invitation and optional workspace grants."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency team invitations are available on the Business plan.")
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    # Match the admin suspension lock order: agency first, then member/grants.
    # A concurrent suspension therefore commits before a new invite can be persisted.
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=409, detail="An active Business agency workspace is required.")
    email = payload.email.strip().lower()
    if not _is_valid_agency_team_email(email):
        raise HTTPException(status_code=422, detail="Enter a valid team-member email address.")
    if hmac.compare_digest(email, agency.owner_email.lower()):
        raise HTTPException(status_code=409, detail="The agency owner already has full agency access.")
    workspaces = []
    if payload.workspace_ids:
        workspaces = (await operational_db.execute(select(AgencyClientWorkspace).where(
            AgencyClientWorkspace.agency_id == agency.id,
            AgencyClientWorkspace.id.in_(payload.workspace_ids),
            AgencyClientWorkspace.status == "active",
        ))).scalars().all()
        if len({item.id for item in workspaces}) != len(set(payload.workspace_ids)):
            raise HTTPException(status_code=422, detail="One or more selected client workspaces are unavailable.")
    existing = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.agency_id == agency.id,
        AgencyTeamMember.normalized_email == email,
    ).with_for_update())
    now = datetime.now(timezone.utc)
    raw_token = secrets.token_urlsafe(36)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    expires = now + timedelta(hours=48)
    if existing and existing.status == "active":
        raise HTTPException(status_code=409, detail="This team member has already accepted the agency invitation.")
    if existing:
        existing.email = email
        existing.role = payload.role
        existing.status = "invited"
        existing.invited_by = agency.owner_email
        existing.invitation_token_hash = token_hash
        existing.invitation_expires_at = expires
        existing.accepted_at = None
        member = existing
        await operational_db.execute(delete(AgencyWorkspaceAccess).where(
            AgencyWorkspaceAccess.agency_id == agency.id,
            AgencyWorkspaceAccess.team_member_id == member.id,
        ))
    else:
        member = AgencyTeamMember(
            id=secrets.token_urlsafe(24), agency_id=agency.id, email=email,
            normalized_email=email, role=payload.role, status="invited",
            invited_by=agency.owner_email, invitation_token_hash=token_hash,
            invitation_expires_at=expires,
        )
        operational_db.add(member)
    for workspace in workspaces:
        operational_db.add(AgencyWorkspaceAccess(
            id=secrets.token_urlsafe(24), agency_id=agency.id,
            workspace_id=workspace.id, team_member_id=member.id,
            role=payload.role,
        ))
    try:
        await operational_db.commit()
    except IntegrityError:
        await operational_db.rollback()
        raise HTTPException(status_code=409, detail="An invitation for this email already exists. Refresh and retry.")
    try:
        # SMTP is blocking I/O; keep the async API worker responsive while delivery runs.
        await asyncio.to_thread(
            _send_agency_invitation_email, email, raw_token, agency.owner_email, payload.role
        )
    except Exception as exc:
        logger.warning("Agency invitation email delivery failed: %s", type(exc).__name__)
        await operational_db.rollback()
        member = await operational_db.scalar(select(AgencyTeamMember).where(
            AgencyTeamMember.agency_id == agency.id,
            AgencyTeamMember.normalized_email == email,
        ))
        if member is not None and member.invitation_token_hash == token_hash:
            member.status = "delivery_failed"
            member.invitation_token_hash = None
            member.invitation_expires_at = None
            await operational_db.commit()
        raise HTTPException(status_code=503, detail="Invitation could not be emailed. Check SMTP configuration and retry.")
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"id": member.id, "email": member.email, "role": member.role, "status": member.status,
            "invitation_expires_at": expires.isoformat(), "message": "Invitation email sent."}


@app.post("/api/v1/account/agency/team/invitations/accept")
async def accept_business_agency_invitation(
    payload: AgencyInvitationAccept,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Accept an invitation only with its unexpired, single-use emailed token and active Business agency."""
    from sqlalchemy import select
    token_hash = hashlib.sha256(payload.token.encode("utf-8")).hexdigest()
    # Resolve the invitation tenant without locking, then lock agency -> member.
    # This matches invitation creation and admin suspension and avoids a lock-order
    # inversion while making suspension authoritative for concurrent acceptance.
    candidate = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.invitation_token_hash == token_hash,
        AgencyTeamMember.status == "invited",
    ))
    if candidate is None:
        raise HTTPException(status_code=400, detail="Invitation is invalid, expired, or already used.")
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.id == candidate.agency_id,
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=403, detail="The agency Business subscription is inactive; contact the agency owner.")
    member = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.id == candidate.id,
        AgencyTeamMember.agency_id == agency.id,
        AgencyTeamMember.invitation_token_hash == token_hash,
        AgencyTeamMember.status == "invited",
    ).with_for_update())
    now = datetime.now(timezone.utc)
    expires = member.invitation_expires_at if member is not None else None
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if member is None or expires is None or expires <= now:
        raise HTTPException(status_code=400, detail="Invitation is invalid, expired, or already used.")
    owner_license = await db.scalar(select(SoftwareLicense).where(
        SoftwareLicense.license_key == agency.owner_license_key
    ))
    if agency is None or not _license_is_current(owner_license) or not plan_features(owner_license.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="The agency Business subscription is inactive; contact the agency owner.")
    member.status = "active"
    member.accepted_at = now
    member.invitation_token_hash = None
    member.invitation_expires_at = None
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "accepted", "agency_id": member.agency_id, "email": member.email,
            "role": member.role, "message": "Invitation accepted. Team-member sign-in is the next access-control step."}


@app.put("/api/v1/account/agency/team/{member_id}")
async def update_business_agency_team_member_role(
    member_id: str,
    payload: AgencyTeamMemberRoleUpdate,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Update a member's agency role while preserving explicitly customized workspace roles."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency team management is available on the Business plan.")
    from sqlalchemy import select, update
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=404, detail="Active agency workspace was not found.")
    member = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.id == member_id,
        AgencyTeamMember.agency_id == agency.id,
        AgencyTeamMember.status == "active",
    ).with_for_update())
    if member is None:
        raise HTTPException(status_code=404, detail="Active team member was not found.")
    previous_role = member.role
    member.role = payload.role
    # Grants that still match the former agency role follow the new role.
    # Deliberate per-workspace overrides remain untouched.
    await operational_db.execute(update(AgencyWorkspaceAccess).where(
        AgencyWorkspaceAccess.agency_id == agency.id,
        AgencyWorkspaceAccess.team_member_id == member.id,
        AgencyWorkspaceAccess.role == previous_role,
    ).values(role=payload.role))
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "updated", "member_id": member.id, "role": member.role}


@app.put("/api/v1/account/agency/team/{member_id}/workspaces/{workspace_id}")
async def set_business_agency_team_workspace_access(
    member_id: str,
    workspace_id: str,
    payload: AgencyWorkspaceAccessUpdate,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency team management is available on the Business plan.")
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    # Serialize grant changes with agency suspension and team-member revocation.
    # All team mutations acquire locks in agency -> member -> workspace -> grant order.
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=404, detail="Active agency workspace was not found.")
    member = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.id == member_id, AgencyTeamMember.agency_id == agency.id,
        AgencyTeamMember.status == "active",
    ).with_for_update())
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id, AgencyClientWorkspace.agency_id == agency.id,
        AgencyClientWorkspace.status == "active",
    ).with_for_update())
    if member is None or workspace is None:
        raise HTTPException(status_code=404, detail="Active team member or client workspace was not found in this agency.")
    access = await operational_db.scalar(select(AgencyWorkspaceAccess).where(
        AgencyWorkspaceAccess.agency_id == agency.id,
        AgencyWorkspaceAccess.workspace_id == workspace.id,
        AgencyWorkspaceAccess.team_member_id == member.id,
    ).with_for_update())
    if access is None:
        access = AgencyWorkspaceAccess(
            id=secrets.token_urlsafe(24), agency_id=agency.id,
            workspace_id=workspace.id, team_member_id=member.id, role=payload.role,
        )
        operational_db.add(access)
    else:
        access.role = payload.role
    try:
        await operational_db.commit()
    except IntegrityError:
        await operational_db.rollback()
        raise HTTPException(status_code=409, detail="Workspace access could not be saved. Refresh and retry.")
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "updated", "member_id": member.id, "workspace_id": workspace.id, "role": access.role}


@app.delete("/api/v1/account/agency/team/{member_id}/workspaces/{workspace_id}")
async def remove_business_agency_team_workspace_access(
    member_id: str,
    workspace_id: str,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Remove one explicit client workspace grant without revoking the whole team account."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency team management is available on the Business plan.")
    from sqlalchemy import select
    # Match grant creation and agency suspension: lock agency -> member -> workspace -> grant.
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=404, detail="Active agency workspace was not found.")
    member = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.id == member_id,
        AgencyTeamMember.agency_id == agency.id,
        AgencyTeamMember.status == "active",
    ).with_for_update())
    if member is None:
        raise HTTPException(status_code=404, detail="Active team member was not found.")
    workspace = await operational_db.scalar(select(AgencyClientWorkspace).where(
        AgencyClientWorkspace.id == workspace_id,
        AgencyClientWorkspace.agency_id == agency.id,
        AgencyClientWorkspace.status == "active",
    ).with_for_update())
    if workspace is None:
        raise HTTPException(status_code=404, detail="Active client workspace was not found.")
    access = await operational_db.scalar(select(AgencyWorkspaceAccess).where(
        AgencyWorkspaceAccess.agency_id == agency.id,
        AgencyWorkspaceAccess.team_member_id == member.id,
        AgencyWorkspaceAccess.workspace_id == workspace.id,
    ).with_for_update())
    if access is None:
        raise HTTPException(status_code=404, detail="Workspace access grant was not found.")
    await operational_db.delete(access)
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "removed", "member_id": member_id, "workspace_id": workspace_id}


@app.delete("/api/v1/account/agency/team/{member_id}")
async def revoke_business_agency_team_member(
    member_id: str,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency team management is available on the Business plan.")
    from sqlalchemy import select
    # Match invitation and agency-suspension lock order to serialize revocation.
    agency = await operational_db.scalar(select(AgencyAccount).where(
        AgencyAccount.owner_license_key == license_obj.license_key
    ).with_for_update())
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=404, detail="Active agency workspace was not found.")
    member = await operational_db.scalar(select(AgencyTeamMember).where(
        AgencyTeamMember.id == member_id, AgencyTeamMember.agency_id == agency.id,
    ).with_for_update())
    if member is None:
        raise HTTPException(status_code=404, detail="Team member was not found.")
    now = datetime.now(timezone.utc)
    member.status = "revoked"
    from sqlalchemy import update
    # Revoke both established sessions and unused OTP challenges. The agency
    # lock serializes this with OTP verification, which also locks the agency
    # before consuming a challenge and issuing a session.
    await operational_db.execute(update(AgencyTeamSession).where(
        AgencyTeamSession.agency_id == agency.id,
        AgencyTeamSession.team_member_id == member.id,
        AgencyTeamSession.revoked_at.is_(None),
    ).values(revoked_at=now))
    await operational_db.execute(update(AgencyTeamLoginChallenge).where(
        AgencyTeamLoginChallenge.agency_id == agency.id,
        AgencyTeamLoginChallenge.team_member_id == member.id,
        AgencyTeamLoginChallenge.consumed_at.is_(None),
    ).values(consumed_at=now))
    member.invitation_token_hash = None
    member.invitation_expires_at = None
    await operational_db.execute(delete(AgencyWorkspaceAccess).where(
        AgencyWorkspaceAccess.agency_id == agency.id,
        AgencyWorkspaceAccess.team_member_id == member.id,
    ))
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "revoked", "member_id": member.id}


@app.get("/api/v1/account/agency/clients")
async def list_business_agency_clients(
    response: Response,
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000000),
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """List only the client workspaces owned by the caller's Business agency."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency management is available on the Business plan.")
    from sqlalchemy import select, func as sql_func
    # Keep the agency -> workspace lock order consistent with suspension,
    # workspace creation and website-connection lifecycle operations.
    agency = await operational_db.scalar(
        select(AgencyAccount).where(
            AgencyAccount.owner_license_key == license_obj.license_key
        ).with_for_update()
    )
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=404, detail="An active agency workspace is required before managing clients.")
    workspace_filter = AgencyClientWorkspace.agency_id == agency.id
    total = int((await operational_db.execute(
        select(sql_func.count(AgencyClientWorkspace.id)).where(workspace_filter)
    )).scalar_one() or 0)
    clients = (await operational_db.execute(
        select(AgencyClientWorkspace).where(workspace_filter).order_by(
            AgencyClientWorkspace.created_at.desc(),
            AgencyClientWorkspace.id.desc(),
        ).offset(offset).limit(limit)
    )).scalars().all()
    workspace_ids = [item.id for item in clients]
    website_by_workspace = {}
    checked_at = datetime.now(timezone.utc)
    if workspace_ids:
        ranked_websites = select(
            AgencyClientWebsite.workspace_id.label("workspace_id"),
            AgencyClientWebsite.id.label("site_id"),
            AgencyClientWebsite.site_url.label("site_url"),
            AgencyClientWebsite.site_host.label("site_host"),
            AgencyClientWebsite.admin_email.label("admin_email"),
            AgencyClientWebsite.plugin_version.label("plugin_version"),
            AgencyClientWebsite.connected_at.label("connected_at"),
            AgencyClientWebsite.last_seen_at.label("last_seen_at"),
            sql_func.row_number().over(
                partition_by=AgencyClientWebsite.workspace_id,
                order_by=(
                    AgencyClientWebsite.connected_at.desc(),
                    AgencyClientWebsite.id.desc(),
                ),
            ).label("site_rank"),
        ).where(
            AgencyClientWebsite.agency_id == agency.id,
            AgencyClientWebsite.workspace_id.in_(workspace_ids),
            AgencyClientWebsite.status == "active",
        ).subquery("ranked_agency_client_websites")
        website_rows = (await operational_db.execute(
            select(
                ranked_websites.c.workspace_id,
                ranked_websites.c.site_id,
                ranked_websites.c.site_url,
                ranked_websites.c.site_host,
                ranked_websites.c.admin_email,
                ranked_websites.c.plugin_version,
                ranked_websites.c.connected_at,
                ranked_websites.c.last_seen_at,
            ).where(ranked_websites.c.site_rank == 1)
        )).all()
        stale_before = checked_at - timedelta(days=7)
        for site in website_rows:
            last_seen = site.last_seen_at
            if last_seen is not None and last_seen.tzinfo is None:
                last_seen = last_seen.replace(tzinfo=timezone.utc)
            website_by_workspace[site.workspace_id] = {
                "connected": True,
                "workspace_id": site.workspace_id,
                "site_id": site.site_id,
                "site_url": site.site_url,
                "site_host": site.site_host,
                "admin_email": site.admin_email,
                "plugin_version": site.plugin_version,
                "connected_at": site.connected_at.isoformat() if site.connected_at else None,
                "last_seen_at": site.last_seen_at.isoformat() if site.last_seen_at else None,
                "connection_health": "healthy" if last_seen is not None and last_seen >= stale_before else "stale",
                "health_checked_at": checked_at.isoformat(),
            }
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"items": [{
        "id": item.id,
        "display_name": item.display_name,
        "external_reference": item.external_reference,
        "status": item.status,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
        "website": website_by_workspace.get(item.id, {
            "connected": False,
            "workspace_id": item.id,
            "connection_health": "not_connected",
            "health_checked_at": checked_at.isoformat(),
        }),
    } for item in clients],
        "page": {
            "limit": limit,
            "offset": offset,
            "total": total,
            "has_more": offset + len(clients) < total,
        },
    }


@app.post("/api/v1/account/agency/clients")
async def create_business_agency_client(
    payload: AgencyClientWorkspaceCreate,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Create a tenant-scoped client workspace; client websites are linked separately."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency client management is available on the Business plan.")
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    # Serialize workspace creation with agency suspension and all other
    # agency -> workspace lifecycle mutations.
    agency = await operational_db.scalar(
        select(AgencyAccount).where(
            AgencyAccount.owner_license_key == license_obj.license_key
        ).with_for_update()
    )
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=409, detail="An active Business agency workspace is required.")
    display_name = payload.display_name.strip()
    external_reference = payload.external_reference.strip() if payload.external_reference else None
    if not display_name:
        raise HTTPException(status_code=422, detail="Client display name cannot be blank.")
    item = AgencyClientWorkspace(
        id=secrets.token_urlsafe(24),
        agency_id=agency.id,
        display_name=display_name,
        external_reference=external_reference or None,
        status="active",
    )
    operational_db.add(item)
    try:
        await operational_db.commit()
    except IntegrityError:
        await operational_db.rollback()
        raise HTTPException(status_code=409, detail="That external client reference is already in use in this agency.")
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "id": item.id,
        "display_name": item.display_name,
        "external_reference": item.external_reference,
        "status": item.status,
        "created_at": item.created_at.isoformat() if item.created_at else None,
    }


@app.patch("/api/v1/account/agency/clients/{workspace_id}")
async def update_business_agency_client(
    workspace_id: str,
    payload: AgencyClientWorkspaceUpdate,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Update or archive a client workspace without crossing agency boundaries."""
    if not plan_features(license_obj.tier)["agency_management"]:
        raise HTTPException(status_code=403, detail="Agency client management is available on the Business plan.")
    from sqlalchemy import select, update
    # Keep the agency -> workspace lock order consistent with suspension,
    # workspace creation and website-connection lifecycle operations.
    agency = await operational_db.scalar(
        select(AgencyAccount).where(
            AgencyAccount.owner_license_key == license_obj.license_key
        ).with_for_update()
    )
    if agency is None or agency.status != "active":
        raise HTTPException(status_code=404, detail="Active agency workspace was not found.")
    item = await operational_db.scalar(
        select(AgencyClientWorkspace).where(
            AgencyClientWorkspace.id == workspace_id,
            AgencyClientWorkspace.agency_id == agency.id,
        ).with_for_update()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Client workspace was not found in this agency.")
    changes = payload.model_dump(exclude_unset=True)
    if "display_name" in changes:
        display_name = (changes["display_name"] or "").strip()
        if not display_name:
            raise HTTPException(status_code=422, detail="Client display name cannot be blank.")
        item.display_name = display_name
    now = datetime.now(timezone.utc)
    connection_revoked = False
    if changes.get("status") == "archived" and item.status != "archived":
        # Archiving is an access boundary, not just a dashboard filter:
        # revoke the active plugin credential and any unused setup token.
        site = await operational_db.scalar(select(AgencyClientWebsite).where(
            AgencyClientWebsite.agency_id == agency.id,
            AgencyClientWebsite.workspace_id == item.id,
            AgencyClientWebsite.status == "active",
        ).with_for_update())
        if site is not None:
            site.status = "disconnected"
            site.disconnected_at = now
            site.site_token_hash = None
            connection_revoked = True
        challenge_result = await operational_db.execute(update(AgencyWebsiteConnectChallenge).where(
            AgencyWebsiteConnectChallenge.agency_id == agency.id,
            AgencyWebsiteConnectChallenge.workspace_id == item.id,
            AgencyWebsiteConnectChallenge.consumed_at.is_(None),
        ).values(consumed_at=now))
        if int(challenge_result.rowcount or 0) > 0:
            connection_revoked = True
    if "status" in changes:
        item.status = changes["status"]
    item.updated_at = now
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "id": item.id,
        "display_name": item.display_name,
        "external_reference": item.external_reference,
        "status": item.status,
        "connection_revoked": connection_revoked,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


@app.get("/api/v1/account/branding")
async def get_account_branding(
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    if not plan_features(license_obj.tier)["white_label_branding"]:
        raise HTTPException(status_code=403, detail="White-label branding is not included in this plan.")
    from sqlalchemy import select
    item = await operational_db.scalar(select(CustomerBranding).where(
        CustomerBranding.license_key == license_obj.license_key
    ))
    logo_url = item.logo_url if item else None
    response.headers["Cache-Control"] = "no-store, private"
    return {
        "brand_name": item.brand_name if item else license_obj.client_name,
        "logo_url": logo_url,
        "logo_stored": bool(item and item.logo_storage_key),
        "primary_color": item.primary_color if item else "#155a8a",
        "configured": item is not None,
        "updated_at": item.updated_at.isoformat() if item and item.updated_at else None,
    }


@app.put("/api/v1/account/branding")
async def update_account_branding(
    payload: WhiteLabelBrandingUpdate,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    if not plan_features(license_obj.tier)["white_label_branding"]:
        raise HTTPException(status_code=403, detail="White-label branding is not included in this plan.")
    brand_name = payload.brand_name.strip()
    logo_url = payload.logo_url.strip() if payload.logo_url else None
    color = payload.primary_color.strip()
    if not brand_name or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise HTTPException(status_code=422, detail="Provide a brand name and a six-digit hex color.")
    if logo_url:
        parsed = urlsplit(logo_url)
        if parsed.scheme.lower() != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise HTTPException(status_code=422, detail="Logo URL must be a valid HTTPS URL without embedded credentials.")
    from sqlalchemy import select
    item = await operational_db.scalar(select(CustomerBranding).where(
        CustomerBranding.license_key == license_obj.license_key
    ).with_for_update())
    old_storage_key = None
    now = datetime.now(timezone.utc)
    if item is None:
        item = CustomerBranding(
            license_key=license_obj.license_key,
            brand_name=brand_name,
            logo_url=logo_url,
            primary_color=color,
            updated_at=now,
        )
        operational_db.add(item)
    else:
        item.brand_name = brand_name
        item.primary_color = color
        # A blank external URL means "leave the current logo unchanged". Use the
        # dedicated DELETE endpoint when the customer explicitly removes a logo.
        if logo_url:
            old_storage_key = item.logo_storage_key
            item.logo_url = logo_url
            item.logo_storage_key = None
            item.logo_sha256 = None
            item.logo_mime_type = None
            item.logo_byte_size = None
        item.updated_at = now
    await _queue_brand_logo_cleanup(operational_db, license_obj.license_key, old_storage_key)
    await operational_db.commit()
    effective_logo_url = item.logo_url
    logo_stored = bool(item.logo_storage_key)
    response.headers["Cache-Control"] = "no-store, private"
    return {"brand_name": brand_name, "logo_url": effective_logo_url, "logo_stored": logo_stored, "primary_color": color, "updated": True}


@app.post("/api/v1/account/branding/logo")
async def upload_account_branding_logo(
    request: Request,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Store a customer logo privately; browser previews use the authenticated API proxy."""
    if not plan_features(license_obj.tier)["white_label_branding"]:
        raise HTTPException(status_code=403, detail="White-label branding is not included in this plan.")
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(status_code=415, detail="Logo must be PNG, JPEG, or WebP.")
    chunks = []
    total_bytes = 0
    async for chunk in request.stream():
        total_bytes += len(chunk)
        if total_bytes > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Logo exceeds the 5 MB upload limit.")
        chunks.append(chunk)
    image_bytes = b"".join(chunks)
    try:
        receipt = await asyncio.to_thread(upload_logo, image_bytes, content_type)
    except HostingerStorageError as exc:
        logger.error("Brand logo upload failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Brand logo storage is unavailable.") from None

    from sqlalchemy import select
    item = await operational_db.scalar(select(CustomerBranding).where(
        CustomerBranding.license_key == license_obj.license_key
    ).with_for_update())
    old_storage_key = item.logo_storage_key if item else None
    now = datetime.now(timezone.utc)
    if item is None:
        item = CustomerBranding(
            license_key=license_obj.license_key,
            brand_name=license_obj.client_name,
            logo_url=None,
            logo_storage_key=receipt.storage_key,
            logo_sha256=receipt.sha256,
            logo_mime_type=receipt.mime_type,
            logo_byte_size=receipt.byte_size,
            primary_color="#155a8a",
            updated_at=now,
        )
        operational_db.add(item)
    else:
        item.logo_url = None
        item.logo_storage_key = receipt.storage_key
        item.logo_sha256 = receipt.sha256
        item.logo_mime_type = receipt.mime_type
        item.logo_byte_size = receipt.byte_size
        item.updated_at = now
    await _queue_brand_logo_cleanup(operational_db, license_obj.license_key, old_storage_key)
    try:
        await operational_db.commit()
    except Exception:
        await operational_db.rollback()
        try:
            await _queue_brand_logo_cleanup(operational_db, license_obj.license_key, receipt.storage_key)
            await operational_db.commit()
        except Exception as cleanup_exc:
            await operational_db.rollback()
            logger.error("Uncommitted logo cleanup queue persistence failed (error_type=%s)", type(cleanup_exc).__name__)
        raise
    response.headers["Cache-Control"] = "no-store, private"
    return {"logo_stored": True, "mime_type": receipt.mime_type, "byte_size": receipt.byte_size}


@app.get("/api/v1/account/branding/logo", response_class=Response)
async def get_account_branding_logo(
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Stream a private logo through the authenticated API; never expose its storage key."""
    if not plan_features(license_obj.tier)["white_label_branding"]:
        raise HTTPException(status_code=403, detail="White-label branding is not included in this plan.")
    from sqlalchemy import select
    item = await operational_db.scalar(select(CustomerBranding).where(
        CustomerBranding.license_key == license_obj.license_key
    ))
    if item is None or not item.logo_storage_key:
        raise HTTPException(status_code=404, detail="No uploaded brand logo is available.")
    try:
        logo_bytes = await asyncio.to_thread(
            download_file, item.logo_storage_key, item.logo_sha256
        )
    except HostingerStorageError as exc:
        logger.error("Brand logo read failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Brand logo storage is temporarily unavailable.") from None
    mime_type = item.logo_mime_type or "application/octet-stream"
    return Response(
        content=logo_bytes,
        media_type=mime_type,
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "inline; filename=brand-logo",
        },
    )


@app.delete("/api/v1/account/branding/logo")
async def delete_account_branding_logo(
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Remove a customer's stored or legacy logo without affecting report retention."""
    if not plan_features(license_obj.tier)["white_label_branding"]:
        raise HTTPException(status_code=403, detail="White-label branding is not included in this plan.")
    from sqlalchemy import select
    item = await operational_db.scalar(select(CustomerBranding).where(
        CustomerBranding.license_key == license_obj.license_key
    ).with_for_update())
    if item is None:
        return {"logo_removed": True}
    old_storage_key = item.logo_storage_key
    item.logo_url = None
    item.logo_storage_key = None
    item.logo_sha256 = None
    item.logo_mime_type = None
    item.logo_byte_size = None
    item.updated_at = datetime.now(timezone.utc)
    await _queue_brand_logo_cleanup(operational_db, license_obj.license_key, old_storage_key)
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    return {"logo_removed": True}




def _load_customer_usage_details(details_json: str | None) -> dict:
    """Decode a usage event defensively and redact/bound any persisted metadata."""
    try:
        parsed = json.loads(details_json or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {"_warning": "Stored usage details were invalid and have been omitted."}
    if not isinstance(parsed, dict):
        return {"_warning": "Stored usage details were not an object and have been omitted."}
    return _sanitize_admin_log_value(parsed)


@app.get("/api/v1/account/usage")
async def get_account_usage(
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_usage),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return the authenticated license's monthly quota status without exposing its key."""
    from sqlalchemy import select, func as sql_func

    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if month_start.month == 12:
        next_month = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month = month_start.replace(month=month_start.month + 1)

    used = int((await db.execute(
        select(sql_func.count(AuditLead.id)).where(
            AuditLead.license_id == license_obj.id,
            AuditLead.created_at >= month_start,
        )
    )).scalar_one() or 0)
    pending = int((await db.execute(
        select(sql_func.count(AuditQuotaReservation.id)).where(
            AuditQuotaReservation.license_id == license_obj.id,
            AuditQuotaReservation.created_at >= month_start,
            AuditQuotaReservation.expires_at > now,
        )
    )).scalar_one() or 0)
    # Show the same operator-managed allowance that quota enforcement uses.
    # Retain the license column as a migration fallback for older/unlisted tiers.
    package_result = await db.execute(text("""
        SELECT label, monthly_audit_allowance, max_concurrent_audits, is_active
        FROM saas_plan_packages WHERE tier=:tier
    """), {"tier": str(license_obj.tier or "starter").strip().lower()})
    package_row = package_result.mappings().first()
    package_limit = package_row["monthly_audit_allowance"] if package_row is not None else None
    limit = max(0, int(
        package_limit if package_limit is not None else (license_obj.max_monthly_audits or 0)
    ))
    consumed = used + pending
    remaining = max(0, limit - consumed)
    usage_percent = min(100, round(consumed * 100 / limit, 1)) if limit else 0
    expires_at = license_obj.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if not license_obj.is_active:
        entitlement_state = "inactive"
    elif expires_at is not None and expires_at <= now:
        entitlement_state = "expired"
    elif package_row is not None and not bool(package_row["is_active"]):
        entitlement_state = "plan_inactive"
    elif limit <= 0:
        entitlement_state = "quota_unavailable"
    elif remaining <= 0:
        entitlement_state = "quota_exhausted"
    else:
        entitlement_state = "active"
    usage_events = (await operational_db.execute(
        select(CustomerUsageEvent).where(
            CustomerUsageEvent.license_key == license_obj.license_key,
            CustomerUsageEvent.created_at >= month_start,
        ).order_by(CustomerUsageEvent.created_at.desc()).limit(100)
    )).scalars().all()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "tier": str(license_obj.tier or "starter"),
        "features": plan_features(license_obj.tier),
        "plan_label": str(package_row["label"]) if package_row is not None else str(license_obj.tier or "starter"),
        "plan_available": bool(package_row["is_active"]) if package_row is not None else None,
        "monthly_limit": limit,
        "used": used,
        "in_progress": pending,
        "consumed": consumed,
        "remaining": remaining,
        "usage_percent": usage_percent,
        "quota_state": "exhausted" if limit > 0 and remaining <= 0 else ("near_limit" if usage_percent >= 80 else "available"),
        "entitlement_state": entitlement_state,
        "max_concurrent_audits": int(package_row["max_concurrent_audits"]) if package_row is not None else None,
        "history": [{
            "event_key": item.event_key, "event_type": item.event_type,
            "quantity": item.quantity,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "details": _load_customer_usage_details(item.details_json),
        } for item in usage_events],
        "period_resets_at": next_month.isoformat(),
        "is_active": bool(license_obj.is_active),
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


@app.get("/api/v1/account/activity")
async def account_audit_activity(
    response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10000000),
    domain: str = Query(default="", max_length=253),
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return customer scan history from Hostinger without exposing lead-contact data."""
    from sqlalchemy import select, func as sql_func
    normalized_domain = domain.strip().lower().replace("%", "").replace("_", "")
    filters = [WebsiteScanResult.license_key == license_obj.license_key]
    if normalized_domain:
        filters.append(WebsiteScanResult.target_url.ilike(f"%{normalized_domain}%"))
    total = int((await operational_db.execute(
        select(sql_func.count(WebsiteScanResult.id)).where(*filters)
    )).scalar_one() or 0)
    rows = (await operational_db.execute(
        select(WebsiteScanResult).where(*filters)
        .order_by(WebsiteScanResult.created_at.desc(), WebsiteScanResult.id.desc())
        .offset(offset).limit(limit)
    )).scalars().all()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "items": [{
            "id": row.id,
            "domain": urlsplit(row.target_url).hostname or row.target_url,
            "mobile_score": (json.loads(row.summary_json or "{}").get("pagespeed") or {}).get("mobile_score"),
            "speed_index_sec": (json.loads(row.summary_json or "{}").get("pagespeed") or {}).get("speed_index_sec"),
            "source": "bulk_scan",
            "created_at": row.created_at.isoformat() if row.created_at else None,
        } for row in rows],
        "page": {
            "limit": limit, "offset": offset, "total": total,
            "has_more": offset + len(rows) < total, "domain": normalized_domain,
        },
    }


async def _count_sorted_billing_event_id_union(left_stream, right_stream) -> int:
    """Count a union of two sorted, unique event-ID streams using constant memory."""
    left_iter = left_stream.__aiter__()
    right_iter = right_stream.__aiter__()
    sentinel = object()

    async def next_or_end(iterator):
        try:
            return await iterator.__anext__()
        except StopAsyncIteration:
            return sentinel

    left_value, right_value = await next_or_end(left_iter), await next_or_end(right_iter)
    total = 0
    while left_value is not sentinel or right_value is not sentinel:
        total += 1
        if left_value is sentinel:
            right_value = await next_or_end(right_iter)
        elif right_value is sentinel:
            left_value = await next_or_end(left_iter)
        elif left_value == right_value:
            left_value = await next_or_end(left_iter)
            right_value = await next_or_end(right_iter)
        elif left_value < right_value:
            left_value = await next_or_end(left_iter)
        else:
            right_value = await next_or_end(right_iter)
    return total


@app.get("/api/v1/account/billing-history")
async def account_billing_history(
    response: Response,
    limit: int = Query(50, ge=1, le=100),
    # Offset pagination merges two independent stores by fetching offset + limit
    # candidates from each. Keep the candidate window bounded so an authenticated
    # customer cannot request millions of rows and exhaust API memory/DB capacity.
    offset: int = Query(0, ge=0, le=10000),
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Merge bounded Hostinger and canonical webhook pages for customer billing history."""
    from sqlalchemy import select

    pg_filter = PaymentWebhookEvent.license_id == license_obj.id
    host_filter = CustomerBillingEvent.license_key == license_obj.license_key
    # The stores are separate databases, so count their union by merging
    # independently ordered streams rather than materializing every ID in RAM.
    pg_id_stream = await db.stream_scalars(
        select(PaymentWebhookEvent.event_id).where(pg_filter).order_by(PaymentWebhookEvent.event_id.asc())
    )
    host_id_stream = await operational_db.stream_scalars(
        select(CustomerBillingEvent.event_id).where(host_filter).order_by(CustomerBillingEvent.event_id.asc())
    )
    try:
        total = await _count_sorted_billing_event_id_union(pg_id_stream, host_id_stream)
    finally:
        await pg_id_stream.close()
        await host_id_stream.close()

    candidate_limit = offset + limit
    pg_rows = (await db.execute(
        select(PaymentWebhookEvent).where(pg_filter)
        .order_by(PaymentWebhookEvent.created_at.desc(), PaymentWebhookEvent.event_id.desc())
        .limit(candidate_limit)
    )).scalars().all()
    host_rows = (await operational_db.execute(
        select(CustomerBillingEvent).where(host_filter)
        .order_by(CustomerBillingEvent.created_at.desc(), CustomerBillingEvent.event_id.desc())
        .limit(candidate_limit)
    )).scalars().all()

    # Prefer the canonical webhook event when both stores contain the same ID.
    merged = {item.event_id: item for item in host_rows}
    merged.update({item.event_id: item for item in pg_rows})
    events = sorted(
        merged.values(),
        key=lambda item: (
            item.created_at.replace(tzinfo=timezone.utc) if item.created_at and item.created_at.tzinfo is None
            else item.created_at or datetime.min.replace(tzinfo=timezone.utc),
            item.event_id,
        ),
        reverse=True,
    )[offset:offset + limit]

    attention_statuses = (
        "payment_failed", "subscription_past_due", "subscription_canceled",
        "subscription_paused", "subscription_resumed", "subscription_activated",
        "subscription_updated_active", "subscription_updated_paused",
        "subscription_updated_past_due", "subscription_updated_canceled",
        "email_pending", "email_sending",
    )
    pg_attention = (await db.execute(
        select(PaymentWebhookEvent).where(
            pg_filter, PaymentWebhookEvent.status.in_(attention_statuses)
        ).order_by(PaymentWebhookEvent.updated_at.desc(), PaymentWebhookEvent.event_id.desc())
        .limit(10)
    )).scalars().all()
    host_attention = (await operational_db.execute(
        select(CustomerBillingEvent).where(
            host_filter, CustomerBillingEvent.status.in_(attention_statuses)
        ).order_by(CustomerBillingEvent.updated_at.desc(), CustomerBillingEvent.event_id.desc())
        .limit(10)
    )).scalars().all()
    attention = {item.event_id: item for item in host_attention}
    attention.update({item.event_id: item for item in pg_attention})
    attention_events = sorted(
        attention.values(),
        key=lambda item: (
            item.updated_at.replace(tzinfo=timezone.utc) if item.updated_at and item.updated_at.tzinfo is None
            else item.updated_at or datetime.min.replace(tzinfo=timezone.utc),
            item.event_id,
        ),
        reverse=True,
    )[:10]
    attention_events = await _filter_recovered_billing_attention_events(
        attention_events, db, operational_db
    )

    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "account": {
            "client_name": license_obj.client_name,
            "tier": license_obj.tier,
            "is_active": bool(license_obj.is_active),
            "expires_at": license_obj.expires_at.isoformat() if license_obj.expires_at else None,
            "billing_period_ends_at": license_obj.billing_period_ends_at.isoformat() if license_obj.billing_period_ends_at else None,
        },
        "items": [{
            "event_id": item.event_id,
            "status": item.status,
            "transaction_id": item.transaction_id,
            "subscription_id": item.subscription_id,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
        } for item in events],
        "attention_items": [{
            "event_id": item.event_id,
            "status": item.status,
            "subscription_id": item.subscription_id,
            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
        } for item in attention_events],
        "page": {
            "limit": limit, "offset": offset, "total": total,
            "has_more": offset + len(events) < total,
        },
    }

@app.post("/api/v1/public/contact")
async def submit_public_contact(
    payload: PublicContactRequest,
    request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """Accept a signed marketing-site contact request and deliver it through platform SMTP."""
    shared_secret = os.getenv("EAA_CONTACT_FORM_SECRET", "").strip()
    recipient = os.getenv("EAA_CONTACT_TO_EMAIL", "").strip()
    if len(shared_secret.encode("utf-8")) < 32 or not recipient or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", recipient):
        raise HTTPException(status_code=503, detail="Contact form delivery is not securely configured.")

    timestamp = request.headers.get("x-eaa-timestamp", "")
    nonce = request.headers.get("x-eaa-nonce", "")
    signature = request.headers.get("x-eaa-signature", "")
    if (not timestamp.isdigit() or len(timestamp) > 12
            or not re.fullmatch(r"[a-f0-9]{48,128}", nonce)
            or not re.fullmatch(r"[0-9a-f]{64}", signature)):
        raise HTTPException(status_code=401, detail="Contact request authentication failed.")
    request_time = int(timestamp)
    if abs(int(time.time()) - request_time) > 300:
        raise HTTPException(status_code=401, detail="Contact request has expired.")

    raw_body = await request.body()
    signed_value = timestamp.encode("ascii") + b"\n" + nonce.encode("ascii") + b"\n" + raw_body
    expected_signature = hmac.new(shared_secret.encode("utf-8"), signed_value, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_signature, signature):
        raise HTTPException(status_code=401, detail="Contact request authentication failed.")

    email = payload.email.strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(status_code=422, detail="A valid reply email is required.")
    name = payload.name.strip()
    subject = payload.subject.strip()
    message_text = payload.message.strip()
    if not name or not subject or len(message_text) < 15:
        raise HTTPException(status_code=422, detail="Please complete all contact form fields.")

    # Store only a digest of the random nonce. The unique primary key makes
    # replay rejection atomic across serverless instances and concurrent calls.
    now = datetime.now(timezone.utc)
    await db.execute(delete(PublicContactRequestNonce).where(
        PublicContactRequestNonce.expires_at < now
    ))
    db.add(PublicContactRequestNonce(
        nonce_hash=hashlib.sha256(nonce.encode("ascii")).hexdigest(),
        expires_at=datetime.fromtimestamp(request_time + 300, tz=timezone.utc),
        created_at=now,
    ))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Contact request has already been used.") from None

    mail = EmailMessage()
    mail["Subject"] = f"[Ecommerce Audit Agent] {subject}"
    mail["To"] = recipient
    configured_sender = os.getenv("SMTP_FROM", "").strip()
    _, sender_address = parseaddr(configured_sender)
    if not sender_address:
        raise HTTPException(status_code=503, detail="Contact form sender is not configured.")
    mail["From"] = formataddr(("Ecommerce Audit Agent", sender_address))
    mail["Reply-To"] = email
    mail.set_content(f"Name: {name}\nEmail: {email}\n\n{message_text}")
    safe_name = html_lib.escape(name)
    safe_email = html_lib.escape(email)
    safe_subject = html_lib.escape(subject)
    safe_message = html_lib.escape(message_text).replace("\n", "<br>")
    mail.add_alternative(
        "<!doctype html><html><body style='margin:0;padding:24px;background:#f4f7fb;font-family:Arial,sans-serif;color:#172033'>"
        "<div style='max-width:640px;margin:0 auto;background:#fff;border:1px solid #e4eaf2;border-radius:12px;padding:28px'>"
        "<p style='margin:0 0 8px;color:#155a8a;font-weight:700;letter-spacing:.08em;text-transform:uppercase'>Ecommerce Audit Agent</p>"
        f"<h1 style='font-size:22px;margin:0 0 22px'>{safe_subject}</h1>"
        f"<p><strong>From:</strong> {safe_name} &lt;{safe_email}&gt;</p>"
        f"<div style='line-height:1.65'>{safe_message}</div>"
        "<hr style='border:0;border-top:1px solid #e4eaf2;margin:24px 0'>"
        "<p style='font-size:12px;color:#64748b'>Submitted through the Ecommerce Audit Agent website contact form.</p>"
        "</div></body></html>",
        subtype="html",
    )
    try:
        await asyncio.to_thread(_send_email_message, mail)
    except Exception as exc:
        logger.error("Public contact email delivery failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Your message could not be delivered right now.") from None
    return {"status": "sent"}


@app.post("/api/v1/account/billing-portal")
async def create_account_billing_portal(
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    db: AsyncSession = Depends(get_async_db),
):
    """Create a short-lived Paddle customer portal session for the authenticated license."""
    from sqlalchemy import func, select

    if not os.getenv("PADDLE_API_KEY", "").strip():
        raise HTTPException(status_code=503, detail="Self-service billing is not configured.")
    # Bound the customer/subscription identifiers passed to Paddle. Billing
    # histories may contain many webhook rows for the same subscription.
    customer_rows = await db.execute(
        select(PaymentWebhookEvent.paddle_customer_id)
        .where(
            PaymentWebhookEvent.license_id == license_obj.id,
            PaymentWebhookEvent.paddle_customer_id.like("ctm_%"),
        )
        .group_by(PaymentWebhookEvent.paddle_customer_id)
        .order_by(
            func.max(PaymentWebhookEvent.updated_at).desc(),
            PaymentWebhookEvent.paddle_customer_id.desc(),
        )
        .limit(100)
    )
    customer_id = next(
        (
            candidate for candidate in customer_rows.scalars().all()
            if isinstance(candidate, str) and re.fullmatch(r"ctm_[A-Za-z0-9]+", candidate)
        ),
        None,
    )
    if not customer_id:
        raise HTTPException(status_code=409, detail="No linked Paddle customer is available for this account yet.")
    subscription_rows = await db.execute(
        select(PaymentWebhookEvent.subscription_id)
        .where(
            PaymentWebhookEvent.license_id == license_obj.id,
            PaymentWebhookEvent.subscription_id.like("sub_%"),
        )
        .group_by(PaymentWebhookEvent.subscription_id)
        .order_by(
            func.max(PaymentWebhookEvent.updated_at).desc(),
            PaymentWebhookEvent.subscription_id.desc(),
        )
        .limit(100)
    )
    subscription_ids = [
        subscription_id
        for subscription_id in subscription_rows.scalars().all()
        if isinstance(subscription_id, str) and re.fullmatch(r"sub_[A-Za-z0-9]+", subscription_id)
    ]
    payload = {"subscription_ids": subscription_ids} if subscription_ids else {}
    try:
        result = await asyncio.to_thread(
            _paddle_api_request,
            f"/customers/{customer_id}/portal-sessions",
            "POST",
            payload,
        )
        data = result.get("data") or {}
        urls = data.get("urls") or {}
        general = urls.get("general") or {}
        portal_url = general.get("overview") or data.get("url")
        if not _is_valid_paddle_hosted_url(portal_url):
            raise RuntimeError("Paddle did not return a valid customer portal URL")
    except Exception as exc:
        logger.error("Paddle customer portal creation failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Unable to open self-service billing. Please retry later.") from None
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"portal_url": portal_url, "expires_in_seconds": 900}


@app.get("/api/v1/account/api-keys")
async def list_account_api_keys(
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    db: AsyncSession = Depends(get_async_db),
):
    """List metadata for this account's API keys; never return stored key material."""
    from sqlalchemy import select

    rows = (await db.execute(
        select(APIKey)
        .where(APIKey.license_id == license_obj.id)
        .order_by(APIKey.created_at.desc(), APIKey.id.desc())
        .limit(100)
    )).scalars().all()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    now = datetime.now(timezone.utc)
    expires_at = license_obj.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    is_expired = expires_at is not None and expires_at <= now
    if not plan_features(license_obj.tier)["direct_api_access"]:
        can_create_reason = "plan_not_eligible"
    elif len(rows) >= 10:
        can_create_reason = "key_limit_reached"
    elif is_expired:
        can_create_reason = "account_expired"
    elif not license_obj.is_active:
        can_create_reason = "account_inactive"
    else:
        can_create_reason = "available"
    can_create = can_create_reason == "available"
    return {
        "items": [
            {
                "id": item.id,
                "key_prefix": item.key_prefix,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in rows
        ],
        "limit": 100,
        "max_keys": 10,
        "key_count": len(rows),
        "keys_remaining": max(0, 10 - len(rows)),
        "can_create": can_create,
        "can_create_reason": can_create_reason,
        "note": "Full API keys are shown only once when created.",
    }


@app.post("/api/v1/account/api-keys", status_code=201)
async def create_account_api_key(
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    db: AsyncSession = Depends(get_async_db),
):
    """Create a customer-owned API key and reveal its secret exactly once.

    Account ownership is resolved even after expiry so the API can return a clear
    payment-required response for expired subscriptions, while revoked accounts
    remain forbidden. This dependency does not grant audit or report access.
    """
    from sqlalchemy import select, func as sql_func

    if not plan_features(license_obj.tier)["direct_api_access"]:
        raise HTTPException(status_code=403, detail="Direct API access is not included in this plan.")
    expires_at = license_obj.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at is not None and expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=402, detail="License expired. Renewal required.")
    if not license_obj.is_active:
        raise HTTPException(status_code=403, detail="License is inactive or revoked.")

    # Serialize key creation per license on databases that support row locks. Without
    # this lock, simultaneous requests can both observe nine keys and create an
    # eleventh key despite the per-account cap.
    await db.execute(
        select(SoftwareLicense.id)
        .where(SoftwareLicense.id == license_obj.id)
        .with_for_update()
    )
    current_count = int((await db.execute(
        select(sql_func.count(APIKey.id)).where(APIKey.license_id == license_obj.id)
    )).scalar_one() or 0)
    if current_count >= 10:
        raise HTTPException(
            status_code=409,
            detail="This account already has 10 API keys. Revoke an unused key before creating another.",
        )

    raw_key = "eaa_" + secrets.token_urlsafe(32)
    key_hash = APIKey.hash_key(raw_key)
    item = APIKey(
        license_id=license_obj.id,
        api_key_hash=key_hash,
        key_prefix=raw_key[:10],
    )
    db.add(item)
    try:
        await db.commit()
        await db.refresh(item)
    except Exception:
        await db.rollback()
        logger.error("Customer API key creation failed (license_id=%s)", license_obj.id)
        raise HTTPException(status_code=503, detail="API key could not be created. Please retry.") from None

    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "id": item.id,
        "key": raw_key,
        "key_prefix": item.key_prefix,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "warning": "Copy this key now. It cannot be retrieved again.",
    }


@app.delete("/api/v1/account/api-keys/{key_id}")
async def revoke_account_api_key(
    key_id: int,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_customer_account_for_management),
    db: AsyncSession = Depends(get_async_db),
):
    """Revoke an account-owned API key, including after the license expires.

    The dedicated dependency grants no audit/report access and is used only for
    this revocation action so expired customers can invalidate compromised keys.
    """
    from sqlalchemy import delete, select

    # Use the same license-first lock order as customer/admin key issuance and
    # admin revocation. This serializes revocation with concurrent key creation
    # and prevents duplicate revocation attempts from racing on the same key.
    client = (await db.execute(
        select(SoftwareLicense).where(
            SoftwareLicense.id == license_obj.id
        ).with_for_update()
    )).scalar_one_or_none()
    if client is None:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Account not found.")
    item = (await db.execute(
        select(APIKey).where(
            APIKey.id == key_id,
            APIKey.license_id == client.id,
        ).with_for_update()
    )).scalar_one_or_none()
    if item is None:
        await db.rollback()
        raise HTTPException(status_code=404, detail="API key not found for this account.")
    await db.execute(
        delete(APIKey).where(
            APIKey.id == key_id,
            APIKey.license_id == client.id,
        )
    )
    await db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "revoked", "key_id": key_id}


def _load_saved_report_coverage(coverage_json: str | None) -> dict:
    """Load persisted coverage defensively; a damaged legacy row must not break report history."""
    try:
        payload = json.loads(coverage_json or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _sanitize_saved_evidence_records(records: list, offset: int, limit: int) -> list[dict]:
    """Return a bounded, allowlisted, redacted slice of persisted report evidence."""
    allowed = {
        "check_id", "check_name", "category", "page_url", "source_url", "outcome",
        "observed_at_utc", "method", "test_method", "evidence", "evidence_ref",
        "title", "status", "severity", "finding_id", "description", "recommendation",
        "message", "detail", "notes", "evidence_confidence", "standard_reference",
        "affected_urls", "observed_value", "limitation", "reason", "tool_version",
    }
    result = []
    for record in records[offset:offset + limit]:
        if not isinstance(record, dict):
            continue
        safe = {}
        for field in allowed:
            if field not in record:
                continue
            value = record[field]
            if isinstance(value, str):
                safe[field] = _redact_audit_metadata_text(value, limit=2000)
            elif isinstance(value, (int, float, bool)) or value is None:
                safe[field] = value
            elif field == "affected_urls" and isinstance(value, list):
                safe[field] = [_redact_audit_metadata_text(item, limit=1000) for item in value[:50] if isinstance(item, str)]
        result.append(safe)
    return result


def _saved_report_outcome_summary(coverage_json: str | None) -> dict:
    """Summarize only persisted explicit outcomes; never infer missing checks as passes."""
    states = ("pass", "issue", "warning", "not_assessed", "error")
    counts = {state: 0 for state in states}
    payload = _load_saved_report_coverage(coverage_json)
    outcomes = payload.get("check_outcomes", [])
    if not isinstance(outcomes, list):
        outcomes = []
    for item in outcomes:
        if not isinstance(item, dict):
            continue
        state = item.get("outcome")
        if state in counts:
            counts[state] += 1
    denominator = sum(counts.values())
    return {
        "counts": counts,
        "denominator": denominator,
        "percentages": {
            state: round(count / denominator * 100, 1) if denominator else None
            for state, count in counts.items()
        },
        "scope_note": (
            "Counts include only saved explicit outcomes; missing outcomes are not passes."
        ),
    }


@app.get("/api/v1/reports")
async def list_audit_reports(
    response: Response,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=10000000),
    domain: str = Query(default="", max_length=253),
    license_obj: SoftwareLicense = Depends(verify_license_with_optional_wordpress_site),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """List only reports owned by the authenticated license; never expose PDF bytes here."""
    from sqlalchemy import select, func as sql_func
    filters = [AuditReport.license_id == license_obj.id]
    normalized_domain = domain.strip().lower().replace("%", "").replace("_", "")
    if normalized_domain:
        filters.append(AuditReport.domain.ilike(f"%{normalized_domain}%"))
    total = (await db.execute(
        select(sql_func.count(AuditReport.id)).where(*filters)
    )).scalar_one()
    rows = (await db.execute(
        select(AuditReport).where(*filters)
        .order_by(AuditReport.created_at.desc(), AuditReport.id.desc())
        .offset(offset).limit(limit)
    )).scalars().all()
    report_ids = [row.id for row in rows]
    report_files = {}
    if report_ids:
        file_rows = (await operational_db.execute(select(CustomerReportFile).where(
            CustomerReportFile.report_id.in_(report_ids),
            CustomerReportFile.license_key == license_obj.license_key,
        ))).scalars().all()
        report_files = {item.report_id: item for item in file_rows}

    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    now = datetime.now(timezone.utc)
    report_retention_days = await _get_report_retention_days(operational_db)
    reports = []
    for row in rows:
        report_file = report_files.get(row.id)
        if report_file is not None:
            expiry = report_file.expires_at
            if expiry is not None and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            available = _customer_report_file_available(report_file, now)
        else:
            # Legacy reports remain visible and downloadable during transition.
            expiry = _report_expires_at(row, report_retention_days)
            available = _report_pdf_available(row, report_retention_days, now)
        reports.append({
            "id": row.id,
            "domain": row.domain,
            "finding_count": row.finding_count,
            "created_at": row.created_at.isoformat(),
            "pdf_expires_at": expiry.isoformat() if expiry else None,
            "pdf_days_remaining": max(0, int(((expiry - now).total_seconds() + 86399) // 86400)) if expiry else None,
            "pdf_available": available,
            "check_outcome_summary": _saved_report_outcome_summary(row.coverage_json),
            "download_url": f"/api/v1/reports/{row.id}/pdf",
            "coverage_url": f"/api/v1/reports/{row.id}/coverage",
        })
    return {"total": total, "limit": limit, "offset": offset, "domain": normalized_domain, "reports": reports}


@app.get("/api/v1/reports/{report_id}/pdf", response_class=Response)
async def download_audit_report(
    report_id: int,
    license_obj: SoftwareLicense = Depends(verify_license_with_optional_wordpress_site),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Download a stored report only when it belongs to the authenticated license."""
    from sqlalchemy import select
    row = (await db.execute(select(AuditReport).where(
        AuditReport.id == report_id,
        AuditReport.license_id == license_obj.id,
    ))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Audit report not found")
    report_file = (await operational_db.execute(select(CustomerReportFile).where(
        CustomerReportFile.report_id == row.id,
        CustomerReportFile.license_key == license_obj.license_key,
    ))).scalar_one_or_none()
    retention_days = await _get_report_retention_days(operational_db)
    pdf_bytes = await _read_customer_report_file(report_file) if report_file else await _read_report_pdf(row, retention_days)
    safe_hostname = re.sub(r"[^a-zA-Z0-9.-]", "-", row.domain)[:180] or "website"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="ecommerce-audit-{safe_hostname}-{row.id}.pdf"',
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/v1/reports/{report_id}/coverage")
async def get_audit_report_coverage(
    report_id: int,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_license_with_optional_wordpress_site),
    db: AsyncSession = Depends(get_async_db),
):
    """Return the run's recorded evidence manifest, scoped to the owning license."""
    from sqlalchemy import select
    row = (await db.execute(select(AuditReport).where(
        AuditReport.id == report_id,
        AuditReport.license_id == license_obj.id,
    ))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Audit report not found")
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    payload = _load_saved_report_coverage(row.coverage_json)
    # Keep the common coverage request small. Detailed evidence is separately paginated
    # so large crawls do not flood the customer dashboard or serverless response body.
    findings = payload.pop("findings", [])
    outcomes = payload.pop("check_outcomes", [])
    payload["stored_findings_count"] = len(findings) if isinstance(findings, list) else 0
    payload["stored_check_outcomes_count"] = len(outcomes) if isinstance(outcomes, list) else 0
    payload["evidence_endpoint"] = f"/api/v1/reports/{report_id}/evidence"
    return payload


@app.get("/api/v1/reports/{report_id}/evidence")
async def get_audit_report_evidence(
    report_id: int,
    response: Response,
    kind: str = Query("findings", pattern="^(findings|check_outcomes)$"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=10000000),
    license_obj: SoftwareLicense = Depends(verify_license_with_optional_wordpress_site),
    db: AsyncSession = Depends(get_async_db),
):
    """Return a bounded page of saved evidence, isolated to the owning license."""
    from sqlalchemy import select
    row = (await db.execute(select(AuditReport).where(
        AuditReport.id == report_id,
        AuditReport.license_id == license_obj.id,
    ))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Audit report not found")
    metadata = _load_saved_report_coverage(row.coverage_json)
    collection = metadata.get("findings" if kind == "findings" else "check_outcomes", [])
    if not isinstance(collection, list):
        collection = []
    # Only object records are meaningful outcomes; malformed entries are not checks.
    collection = [item for item in collection if isinstance(item, dict)]
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    outcome_summary = None
    if kind == "check_outcomes":
        # Count only stored explicit outcome records. These counts describe saved
        # evidence, not every possible check on the website.
        states = ("pass", "issue", "warning", "not_assessed", "error")
        counts = {
            state: sum(
                1 for item in collection
                if isinstance(item, dict) and item.get("outcome") == state
            )
            for state in states
        }
        denominator = len(collection)
        outcome_summary = {
            "denominator": denominator,
            "counts": counts,
            "percentages": {
                state: round(count / denominator * 100, 1) if denominator else None
                for state, count in counts.items()
            },
            "scope_note": "Only saved explicit outcomes are counted; missing outcomes are not passes and this is not full-site coverage.",
        }
    return {
        "report_id": report_id,
        "kind": kind,
        "outcome_summary": outcome_summary,
        "total": len(collection),
        "limit": limit,
        "offset": offset,
        "items": _sanitize_saved_evidence_records(collection, offset, limit),
    }




def _send_license_email(recipient: str, license_key: str, tier: str, quota: int) -> None:
    """Deliver a newly provisioned license using SMTP secrets from the runtime environment."""
    message = EmailMessage()
    message["Subject"] = "Your E-commerce Audit Agent license"
    message["To"] = recipient
    message.set_content(
        "Your payment has been confirmed and your audit license is ready.\n\n"
        f"License key: {license_key}\nPlan: {tier}\nMonthly audit allowance: {quota}\n\n"
        "Open the customer dashboard, choose License key, and paste this key to access your reports. "
        "Keep this key private; it authorizes use of your account allowance."
    )
    _send_email_message(message)


def _send_agency_invitation_email(recipient: str, token: str, inviter: str, role: str) -> None:
    """Send a single-use, 48-hour agency team invitation through configured SMTP."""
    app_url = os.getenv("PUBLIC_APP_URL", "").strip().rstrip("/")
    if not app_url:
        raise RuntimeError("PUBLIC_APP_URL is required for secure agency invitation links")
    parsed_app_url = urlsplit(app_url)
    if parsed_app_url.scheme != "https" or not parsed_app_url.hostname or parsed_app_url.username or parsed_app_url.password:
        raise RuntimeError("PUBLIC_APP_URL must be a valid HTTPS URL")
    invite_url = app_url + "/app?agency_invitation=" + token
    message = EmailMessage()
    message["Subject"] = "Invitation to join an Ecommerce Audit Agent agency"
    message["To"] = recipient
    message.set_content(
        f"{inviter} invited you to join their agency as {role}.\n\n"
        f"Accept this invitation within 48 hours: {invite_url}\n\n"
        "This link is single-use. If you were not expecting this invitation, ignore this email."
    )
    _send_email_message(message)


def _send_account_login_code(recipient: str, code: str) -> None:
    """Send a short-lived passwordless sign-in code through the configured SMTP relay."""
    message = EmailMessage()
    message["Subject"] = "Your E-commerce Audit Agent sign-in code"
    message["To"] = recipient
    message.set_content(
        f"Your customer account sign-in code is: {code}\n\n"
        "This code expires in 10 minutes and can be used once. "
        "If you did not request it, you can ignore this email."
    )
    _send_email_message(message)


def _send_account_email_change_code(recipient: str, code: str) -> None:
    """Deliver a new-address ownership challenge using the configured SMTP relay."""
    message = EmailMessage()
    message["Subject"] = "Verify your new E-commerce Audit Agent account email"
    message["To"] = recipient
    message.set_content(
        f"Your new customer account email verification code is: {code}\n\n"
        "This code expires in 10 minutes and can be used once. "
        "Your existing account email remains active until this code is verified. "
        "If you did not request this change, ignore this message and your account will remain unchanged."
    )
    _send_email_message(message)


def _is_valid_paddle_hosted_url(value: object) -> bool:
    """Accept only credential-free HTTPS URLs on Paddle's actual hosted domain."""
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    try:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        # Accessing .port also validates malformed port syntax.
        _ = parsed.port
    except (TypeError, ValueError):
        return False
    return bool(
        parsed.scheme.lower() == "https"
        and hostname
        and parsed.username is None
        and parsed.password is None
        and (hostname == "paddle.com" or hostname.endswith(".paddle.com"))
    )


def _paddle_api_base() -> str:
    environment = os.getenv("PADDLE_ENVIRONMENT", "sandbox").strip().lower()
    if environment == "production": return "https://api.paddle.com"
    if environment == "sandbox": return "https://sandbox-api.paddle.com"
    raise RuntimeError("PADDLE_ENVIRONMENT must be sandbox or production")


def _paddle_api_request(path: str, method: str = "GET", payload: dict | None = None) -> dict:
    """Call Paddle Billing with server-side credentials; never log tokens or request bodies."""
    import urllib.request
    import urllib.error
    api_key = os.getenv("PADDLE_API_KEY", "").strip()
    if not api_key: raise RuntimeError("Paddle API is not configured")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(_paddle_api_base() + path, data=body, method=method,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            # Provider responses should be small metadata objects. Bound reads so an
            # unexpected/compromised upstream response cannot consume unbounded memory.
            raw_body = response.read(2 * 1024 * 1024 + 1)
            if len(raw_body) > 2 * 1024 * 1024:
                raise RuntimeError("Paddle API response exceeded the allowed size")
            result = json.loads(raw_body.decode("utf-8"))
            if not isinstance(result, dict):
                raise RuntimeError("Paddle API returned an invalid JSON object")
            return result
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Paddle API request failed (HTTP {exc.code})") from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(f"Paddle API request failed ({type(exc).__name__})") from exc


def _configured_payment_plans() -> list[dict]:
    plans = []
    for tier, label, default_quota in (("STARTER", "Starter", 100), ("PRO", "Pro", 500), ("BUSINESS", "Business", 2000)):
        price_id = os.getenv(f"PADDLE_PRICE_ID_{tier}", "").strip()
        if not re.fullmatch(r"pri_[A-Za-z0-9]+", price_id): continue
        try: quota = int(os.getenv(f"LICENSE_MONTHLY_AUDITS_{tier}", str(default_quota)))
        except ValueError: continue
        if quota < 1: continue
        plans.append({"tier": tier.lower(), "label": label, "monthly_audit_allowance": quota, "price_id": price_id})
    return plans


class PaddleCheckoutRequest(BaseModel):
    tier: str = Field(..., min_length=3, max_length=32)
    email: str = Field(..., min_length=3, max_length=254)


_PADDLE_PUBLIC_PRICE_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_PADDLE_PUBLIC_PRICE_CACHE_TTL_SECONDS = 300


def _public_paddle_price_details(price_id: str) -> dict:
    """Read a validated active Paddle price, caching public display metadata briefly."""
    cache_key = (os.getenv("PADDLE_ENVIRONMENT", "sandbox").strip().lower(), price_id)
    now = time.monotonic()
    cached = _PADDLE_PUBLIC_PRICE_CACHE.get(cache_key)
    if cached and now - cached[0] < _PADDLE_PUBLIC_PRICE_CACHE_TTL_SECONDS:
        return dict(cached[1])

    provider_response = _paddle_api_request(f"/prices/{price_id}")
    price = provider_response.get("data") if isinstance(provider_response, dict) else None
    if not isinstance(price, dict) or price.get("id") != price_id or price.get("status") != "active":
        raise RuntimeError("Paddle price is missing or inactive")
    unit_price = price.get("unit_price")
    if not isinstance(unit_price, dict):
        raise RuntimeError("Paddle price has no public unit amount")
    amount_minor = str(unit_price.get("amount", ""))
    currency_code = str(unit_price.get("currency_code", "")).upper()
    if not re.fullmatch(r"[0-9]{1,15}", amount_minor) or not re.fullmatch(r"[A-Z]{3}", currency_code):
        raise RuntimeError("Paddle price amount or currency is invalid")

    billing_cycle = price.get("billing_cycle")
    interval = None
    frequency = None
    if billing_cycle is not None:
        if not isinstance(billing_cycle, dict):
            raise RuntimeError("Paddle billing cycle is invalid")
        interval = billing_cycle.get("interval")
        frequency = billing_cycle.get("frequency")
        if interval not in {"day", "week", "month", "year"} or not isinstance(frequency, int) or not 1 <= frequency <= 999:
            raise RuntimeError("Paddle billing cycle is invalid")

    details = {
        "amount_minor": amount_minor,
        "currency_code": currency_code,
        "billing_cycle_interval": interval,
        "billing_cycle_frequency": frequency,
    }
    _PADDLE_PUBLIC_PRICE_CACHE[cache_key] = (now, details)
    return dict(details)


@app.get("/api/v1/billing/plans")
async def public_billing_plans(db: AsyncSession = Depends(get_async_db)):
    """Expose active operator-managed plans and verified Paddle price details."""
    ready = bool(
        os.getenv("PADDLE_API_KEY", "").strip()
        and os.getenv("PADDLE_WEBHOOK_SECRET", "").strip()
        and _smtp_configuration_status()["configured"]
    )
    plans = await _db_payment_plans(db, active_only=True) if ready else []
    plans = [p for p in plans if p.get("price_id")]
    async def load_price_details(plan):
        try:
            return await asyncio.to_thread(_public_paddle_price_details, plan["price_id"])
        except Exception as exc:
            logger.warning("Paddle public price lookup unavailable (error_type=%s)", type(exc).__name__)
            return None

    price_details_list = await asyncio.gather(*(load_price_details(plan) for plan in plans))
    public_plans = []
    for plan, price_details in zip(plans, price_details_list):
        public_plans.append({
            "tier": plan["tier"],
            "label": plan["label"],
            "monthly_audit_allowance": plan["monthly_audit_allowance"],
            "max_concurrent_audits": plan["max_concurrent_audits"],
            "features": plan_features(plan["tier"]),
            "price": price_details,
        })
    return {
        "checkout_provider": "Paddle",
        "configured": bool(plans),
        "plans": public_plans,
        "configuration_needed": [] if plans else [
            "Paddle API key", "Paddle notification destination secret",
            "SMTP host and sender", "Paddle price ID for each enabled plan",
        ],
    }


@app.post("/api/v1/billing/checkout")
async def create_paddle_checkout(
    payload: PaddleCheckoutRequest,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    """Create a transaction using an active server-managed package price; the client cannot set amounts."""
    tier = payload.tier.strip().lower()
    email = payload.email.strip().lower()
    if not _is_valid_agency_team_email(email):
        raise HTTPException(status_code=422, detail="Enter a valid customer email address.")
    from sqlalchemy import select, func
    await _lock_paddle_webhook_resource(db, email, "customer_email")
    existing_account = await db.scalar(select(SoftwareLicense).where(
        func.lower(SoftwareLicense.account_email) == email,
    ).with_for_update())
    if existing_account is None:
        legacy_ids = (await db.execute(
            select(PaymentWebhookEvent.license_id).where(
                func.lower(PaymentWebhookEvent.recipient_email) == email,
                PaymentWebhookEvent.license_id.is_not(None),
            ).distinct().limit(2)
        )).scalars().all()
        if len(legacy_ids) > 1:
            raise HTTPException(
                status_code=409,
                detail="This email is linked to legacy duplicate licenses. Contact support to reconcile the account before checkout.",
            )
        if len(legacy_ids) == 1:
            existing_account = await db.scalar(select(SoftwareLicense).where(
                SoftwareLicense.id == legacy_ids[0],
            ).with_for_update())
    if existing_account is not None:
        raise HTTPException(
            status_code=409,
            detail="An account already exists for this email. Sign in and manage your existing subscription instead of purchasing another license.",
        )
    plans = await _db_payment_plans(db, active_only=True)
    plan = next((p for p in plans if p["tier"] == tier), None)
    if plan is None:
        raise HTTPException(status_code=422, detail="The selected package is unavailable.")
    if not plan.get("price_id") or not os.getenv("PADDLE_API_KEY", "").strip():
        raise HTTPException(status_code=503, detail="This Paddle plan is not configured.")
    # Do not accept money for a purchase that cannot be verified and provisioned.
    # The public catalogue applies the same readiness gate; the checkout endpoint
    # must enforce it independently because clients can call it directly.
    if not os.getenv("PADDLE_WEBHOOK_SECRET", "").strip():
        raise HTTPException(status_code=503, detail="Paddle webhook verification is not configured.")
    smtp_status = _smtp_configuration_status()
    if not smtp_status["configured"]:
        raise HTTPException(status_code=503, detail="License delivery is not configured.")
    transaction = {"items": [{"price_id": plan["price_id"], "quantity": 1}],
                   "enable_checkout": True,
                   "custom_data": {"license_tier": plan["tier"], "checkout_email": email}}
    checkout_url = os.getenv("PADDLE_CHECKOUT_URL", "").strip()
    if checkout_url:
        # Only forward configured hosted-checkout destinations on Paddle domains.
        if not _is_valid_paddle_hosted_url(checkout_url):
            raise HTTPException(status_code=503, detail="Paddle checkout URL configuration is invalid.")
        transaction["checkout"] = {"url": checkout_url}
    try:
        provider_response = await asyncio.to_thread(_paddle_api_request, "/transactions", "POST", transaction)
        url = provider_response.get("data", {}).get("checkout", {}).get("url")
        if not _is_valid_paddle_hosted_url(url):
            raise RuntimeError("Paddle did not return a valid checkout URL")
        transaction_id = provider_response.get("data", {}).get("id")
        if not isinstance(transaction_id, str) or not re.fullmatch(r"txn_[A-Za-z0-9]+", transaction_id):
            raise RuntimeError("Paddle did not return a valid transaction ID")
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return {"checkout_url": url, "transaction_id": transaction_id}
    except Exception as exc:
        logger.error("Paddle checkout creation failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Unable to start Paddle checkout; verify billing configuration.") from exc


def _paddle_billing_period_end(payload: dict) -> datetime | None:
    """Read Paddle's billing-period end from transaction or subscription payloads."""
    candidates = []
    for key in ("current_billing_period", "billing_period"):
        period = payload.get(key)
        if isinstance(period, dict):
            candidates.extend((period.get("ends_at"), period.get("end_at")))
    for raw in candidates:
        if raw is None:
            continue
        if not isinstance(raw, str) or len(raw) > 80:
            raise HTTPException(status_code=400, detail="Paddle billing period end is invalid.")
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="Paddle billing period end is invalid.")
        if parsed.tzinfo is None:
            raise HTTPException(status_code=400, detail="Paddle billing period end must include a timezone.")
        return parsed.astimezone(timezone.utc)
    return None

def _is_supported_paddle_subscription_status(value: object) -> bool:
    """Only recognized provider states may change a subscription entitlement."""
    return isinstance(value, str) and value.strip().lower() in {
        "active", "trialing", "paused", "past_due", "canceled", "cancelled",
    }


def _apply_paddle_billing_period(license_obj: SoftwareLicense, payload: dict, *, extend_expiry: bool = False) -> datetime | None:
    """Persist Paddle's current period and optionally extend a finite license expiry."""
    period_end = _paddle_billing_period_end(payload)
    if period_end is None:
        return None
    license_obj.billing_period_ends_at = period_end
    # A NULL expires_at represents a perpetual/manual non-expiring license.
    # For finite subscription licenses, a verified paid/active period must extend
    # the entitlement boundary rather than leaving an already-expired date in place.
    if extend_expiry and license_obj.expires_at is not None:
        current_expiry = license_obj.expires_at
        if current_expiry.tzinfo is None:
            current_expiry = current_expiry.replace(tzinfo=timezone.utc)
        if period_end > current_expiry:
            license_obj.expires_at = period_end
    return period_end

async def _get_paddle_subscription_license_event(db: AsyncSession, subscription_id: str) -> PaymentWebhookEvent | None:
    """Resolve one canonical license link and fail closed if legacy rows conflict."""
    from sqlalchemy import select

    license_ids = set((await db.execute(
        select(PaymentWebhookEvent.license_id)
        .where(
            PaymentWebhookEvent.subscription_id == subscription_id,
            PaymentWebhookEvent.license_id.is_not(None),
        )
        .distinct().limit(2)
    )).scalars().all())
    if len(license_ids) > 1:
        subscription_fingerprint = hashlib.sha256(subscription_id.encode()).hexdigest()[:12]
        logger.error(
            "Paddle subscription has conflicting license links (subscription_hash=%s, license_count=%s)",
            subscription_fingerprint,
            len(license_ids),
        )
        raise HTTPException(
            status_code=409,
            detail="Paddle subscription is linked to multiple licenses and requires administrator reconciliation.",
        )
    if not license_ids:
        return None
    return (await db.execute(
        select(PaymentWebhookEvent)
        .where(
            PaymentWebhookEvent.subscription_id == subscription_id,
            PaymentWebhookEvent.license_id.is_not(None),
        )
        # created_at stores Paddle's provider occurrence time. updated_at is
        # mutable (for example, verified customer email changes rewrite it) and
        # must never decide subscription lifecycle chronology.
        .order_by(
            PaymentWebhookEvent.created_at.desc(),
            PaymentWebhookEvent.event_id.desc(),
        )
        .limit(1)
    )).scalar_one_or_none()

def _paddle_completed_transaction_event_query(transaction_id: str):
    """Find a paid/provisioning transaction before recording a delayed failure notice."""
    from sqlalchemy import select

    return (
        select(PaymentWebhookEvent)
        .where(
            PaymentWebhookEvent.transaction_id == transaction_id,
            PaymentWebhookEvent.license_id.is_not(None),
            PaymentWebhookEvent.status.in_({
                "delivered", "email_pending", "email_sending", "subscription_renewed",
            }),
        )
        .order_by(
            PaymentWebhookEvent.created_at.desc(),
            PaymentWebhookEvent.event_id.desc(),
        )
        .limit(1)
    )


def _paddle_event_occurred_at(event: dict) -> datetime:
    """Parse Paddle's provider occurrence time for lifecycle event ordering."""
    raw = event.get("occurred_at")
    if raw is None:
        # Older fixtures/manual replay payloads may omit the field. Live Paddle
        # notifications include it; use receipt time only as a compatibility fallback.
        return datetime.now(timezone.utc)
    if not isinstance(raw, str) or len(raw) > 80:
        raise HTTPException(status_code=400, detail="Paddle event occurrence time is invalid.")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Paddle event occurrence time is invalid.")
    if parsed.tzinfo is None:
        raise HTTPException(status_code=400, detail="Paddle event occurrence time must include a timezone.")
    return parsed.astimezone(timezone.utc)


async def _latest_paddle_subscription_lifecycle_event(
    db: AsyncSession, subscription_id: str
) -> PaymentWebhookEvent | None:
    """Return the latest provider-timestamped subscription state transition."""
    from sqlalchemy import select

    lifecycle_statuses = {
        "subscription_paused", "subscription_resumed", "subscription_activated",
        "subscription_canceled", "subscription_updated_active",
        "subscription_updated_past_due", "subscription_updated",
        "subscription_update_unmapped_price", "subscription_past_due",
        "subscription_update_unrecognized_status",
        # Successful subscription transactions (including initial purchases and
        # recurring renewals) are provider-timed state anchors. Their mutable email
        # delivery status does not change created_at, which retains occurred_at.
        "email_pending", "email_sending", "delivered", "subscription_renewed",
    }
    return (await db.execute(
        select(PaymentWebhookEvent)
        .where(
            PaymentWebhookEvent.subscription_id == subscription_id,
            PaymentWebhookEvent.status.in_(lifecycle_statuses),
        )
        # created_at stores Paddle's provider occurrence time. updated_at is
        # mutable (for example, verified customer email changes rewrite it) and
        # must never decide subscription lifecycle chronology.
        .order_by(
            PaymentWebhookEvent.created_at.desc(),
            PaymentWebhookEvent.event_id.desc(),
        )
        .limit(1)
    )).scalar_one_or_none()


async def _paddle_subscription_event_is_stale(
    db: AsyncSession,
    subscription_id: str,
    occurred_at: datetime,
    event_id: str | None = None,
) -> bool:
    """Reject out-of-order subscription events using provider time and stable ID tie-break."""
    latest = await _latest_paddle_subscription_lifecycle_event(db, subscription_id)
    if latest is None:
        return False
    # created_at is the immutable provider occurrence time. Email-identity
    # synchronization legitimately changes updated_at, so it is not chronology.
    latest_created_at = latest.created_at
    if latest_created_at is None:
        return False

    def as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    latest_order = (
        as_utc(latest_created_at),
        str(getattr(latest, "event_id", "") or ""),
    )
    incoming_order = (
        as_utc(occurred_at),
        str(event_id or ""),
    )
    return incoming_order <= latest_order if latest_order[1] and incoming_order[1] else incoming_order[0] < latest_order[0]


async def _filter_recovered_billing_attention_events(
    events: list,
    db: AsyncSession,
    operational_db: AsyncSession,
) -> list:
    """Hide stale failure alerts when a later verified subscription recovery exists."""
    failure_statuses = {
        "payment_failed", "subscription_past_due", "subscription_updated_past_due",
        "subscription_update_unrecognized_status",
    }
    recovery_statuses = {
        "delivered", "subscription_renewed", "subscription_updated_active",
        "subscription_resumed", "subscription_activated",
    }
    failures = [item for item in events if item.status in failure_statuses and item.subscription_id]
    if not failures:
        return events
    subscription_ids = {item.subscription_id for item in failures}
    from sqlalchemy import select, func as sql_func

    # Only the latest recovery per affected subscription can change whether its
    # failure alert is visible. Rank in each database so historical renewals do
    # not create an unbounded Python list.
    pg_ranked_recoveries = select(
        PaymentWebhookEvent.subscription_id.label("subscription_id"),
        PaymentWebhookEvent.created_at.label("created_at"),
        PaymentWebhookEvent.event_id.label("event_id"),
        sql_func.row_number().over(
            partition_by=PaymentWebhookEvent.subscription_id,
            order_by=(
                PaymentWebhookEvent.created_at.desc(),
                PaymentWebhookEvent.event_id.desc(),
            ),
        ).label("recovery_rank"),
    ).where(
        PaymentWebhookEvent.subscription_id.in_(subscription_ids),
        PaymentWebhookEvent.status.in_(recovery_statuses),
    ).subquery("ranked_pg_subscription_recoveries")
    host_ranked_recoveries = select(
        CustomerBillingEvent.subscription_id.label("subscription_id"),
        CustomerBillingEvent.created_at.label("created_at"),
        CustomerBillingEvent.event_id.label("event_id"),
        sql_func.row_number().over(
            partition_by=CustomerBillingEvent.subscription_id,
            order_by=(
                CustomerBillingEvent.created_at.desc(),
                CustomerBillingEvent.event_id.desc(),
            ),
        ).label("recovery_rank"),
    ).where(
        CustomerBillingEvent.subscription_id.in_(subscription_ids),
        CustomerBillingEvent.status.in_(recovery_statuses),
    ).subquery("ranked_host_subscription_recoveries")
    pg_recoveries = (await db.execute(
        select(
            pg_ranked_recoveries.c.subscription_id,
            pg_ranked_recoveries.c.created_at,
            pg_ranked_recoveries.c.event_id,
        ).where(pg_ranked_recoveries.c.recovery_rank == 1)
    )).all()
    host_recoveries = (await operational_db.execute(
        select(
            host_ranked_recoveries.c.subscription_id,
            host_ranked_recoveries.c.created_at,
            host_ranked_recoveries.c.event_id,
        ).where(host_ranked_recoveries.c.recovery_rank == 1)
    )).all()
    recoveries = [*pg_recoveries, *host_recoveries]

    def ordering(item):
        # updated_at changes during email delivery/mirror retries; it is not
        # the event chronology. Use the immutable creation/provider timestamp.
        stamp = item.created_at or datetime.min.replace(tzinfo=timezone.utc)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp, item.event_id

    latest_recovery = {}
    for item in recoveries:
        key = item.subscription_id
        if key and (key not in latest_recovery or ordering(item) > ordering(latest_recovery[key])):
            latest_recovery[key] = item
    unresolved = []
    for item in events:
        if item.status in failure_statuses and item.subscription_id:
            recovery = latest_recovery.get(item.subscription_id)
            if recovery is not None and ordering(recovery) > ordering(item):
                continue
        unresolved.append(item)
    return unresolved




async def _lock_paddle_webhook_resource(db: AsyncSession, resource_id: str, parameter_name: str = "subscription_id") -> None:
    """Serialize Paddle lifecycle work on PostgreSQL while supporting SQLite test/dev databases."""
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite has no advisory-lock function. Production uses PostgreSQL, where
        # the transaction-scoped lock protects against concurrent webhook races.
        return
    await db.execute(
        text(f"SELECT pg_advisory_xact_lock(hashtext(:{parameter_name}))"),
        {parameter_name: resource_id},
    )


@app.post("/api/v1/billing/paddle-webhook")
async def paddle_webhook(request: Request, db: AsyncSession = Depends(get_async_db)):
    """Verify Paddle signatures and provision licenses idempotently after transaction completion."""
    secret = os.getenv("PADDLE_WEBHOOK_SECRET", "").strip()
    signature = request.headers.get("paddle-signature", "")
    if not secret or not signature:
        raise HTTPException(status_code=503 if not secret else 400, detail="Paddle webhook is not configured or signature is missing.")
    # Webhook payloads are small JSON documents. Bound streamed input before
    # buffering it so an oversized request cannot consume unbounded function memory.
    max_webhook_body_bytes = 1024 * 1024
    content_length = request.headers.get("content-length", "").strip()
    if content_length:
        try:
            if int(content_length) > max_webhook_body_bytes:
                raise HTTPException(status_code=413, detail="Paddle webhook payload is too large.")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Paddle webhook content length.")
    body_chunks = []
    body_size = 0
    async for chunk in request.stream():
        body_size += len(chunk)
        if body_size > max_webhook_body_bytes:
            raise HTTPException(status_code=413, detail="Paddle webhook payload is too large.")
        body_chunks.append(chunk)
    raw_body = b"".join(body_chunks)
    try:
        parts = {}
        for item in signature.split(";"):
            key, value = item.split("=", 1)
            parts.setdefault(key, []).append(value)
        timestamp = int(parts["ts"][0])
        signatures = parts.get("h1", [])
    except (KeyError, ValueError, IndexError):
        raise HTTPException(status_code=400, detail="Malformed Paddle signature.")
    if abs(int(time.time()) - timestamp) > 300:
        raise HTTPException(status_code=400, detail="Paddle signature timestamp is outside the allowed window.")
    expected = hmac.new(secret.encode(), str(timestamp).encode() + b":" + raw_body, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
        raise HTTPException(status_code=400, detail="Invalid Paddle signature.")
    try:
        event = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid Paddle event JSON.")
    # Valid JSON can still have an unexpected shape; reject it as a client error.
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Paddle event must be a JSON object.")
    event_id = str(event.get("event_id") or event.get("id") or "").strip()
    event_type = str(event.get("event_type") or event.get("type") or "").strip()
    if not event_id or len(event_id) > 255:
        raise HTTPException(status_code=400, detail="Paddle event ID is missing or invalid.")
    if not event_type or len(event_type) > 120:
        raise HTTPException(status_code=400, detail="Paddle event type is missing or invalid.")
    transaction = event.get("data") or {}
    occurred_at = _paddle_event_occurred_at(event)
    if not isinstance(transaction, dict):
        raise HTTPException(status_code=400, detail="Paddle event data must be a JSON object.")

# Persist payment-failure lifecycle events for customer-visible billing history.
    # Paddle's retry/dunning policy remains authoritative: a single failed transaction
    # does not by itself revoke access, but the event must not disappear silently.
    if event_type in {"transaction.payment_failed", "transaction.past_due", "subscription.past_due"}:
        is_transaction_failure = event_type in {"transaction.payment_failed", "transaction.past_due"}
        failed_transaction_id = str(transaction.get("id") or "").strip()[:100] if is_transaction_failure else ""
        subscription_id = str(
            transaction.get("subscription_id") or
            (transaction.get("id") if event_type == "subscription.past_due" else "") or ""
        )[:100]
        from sqlalchemy import select
        prior_transaction_event = None
        if subscription_id:
            await _lock_paddle_webhook_resource(db, subscription_id)
            if is_transaction_failure and failed_transaction_id:
                # Subscription-linked failures take the subscription lock, but a
                # delayed failure notice can still arrive after this exact
                # transaction was completed. Check transaction-level success in
                # this branch too; otherwise it can reopen a recovered alert.
                completed_transaction_event = (await db.execute(
                    _paddle_completed_transaction_event_query(failed_transaction_id)
                )).scalar_one_or_none()
                if completed_transaction_event is not None:
                    return {
                        "status": "ignored_after_transaction_completion",
                        "event_id": event_id,
                        "prior_event_id": completed_transaction_event.event_id,
                    }
        elif is_transaction_failure and failed_transaction_id:
            # Some Paddle failed-transaction notifications omit subscription_id.
            # Resolve only through an already-linked transaction; never guess a
            # customer/license from an email or Paddle customer identifier.
            await _lock_paddle_webhook_resource(db, failed_transaction_id, "transaction_id")
            prior_transaction_event = (await db.execute(
                select(PaymentWebhookEvent)
                .where(
                    PaymentWebhookEvent.transaction_id == failed_transaction_id,
                    PaymentWebhookEvent.license_id.is_not(None),
                    PaymentWebhookEvent.status.notin_({"payment_failed", "subscription_past_due"}),
                )
                .order_by(PaymentWebhookEvent.created_at.desc(), PaymentWebhookEvent.event_id.desc())
                .limit(1)
            )).scalar_one_or_none()
            if prior_transaction_event is not None:
                if prior_transaction_event.status in {"delivered", "email_pending", "email_sending", "subscription_renewed"}:
                    # A delayed failure notification for a transaction already
                    # accepted as paid must not reopen a recovered billing alert.
                    return {
                        "status": "ignored_after_transaction_completion",
                        "event_id": event_id,
                        "prior_event_id": prior_transaction_event.event_id,
                    }
                if prior_transaction_event.subscription_id:
                    subscription_id = prior_transaction_event.subscription_id
        else:
            raise HTTPException(status_code=503, detail="Payment-failure event is awaiting transaction reconciliation.")
        duplicate = (await db.execute(
            select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == event_id)
        )).scalar_one_or_none()
        if duplicate is not None:
            return {"status": "already_processed", "event_id": event_id}
        # A provider can redeliver the same failed transaction under a different
        # event ID. Transaction-level idempotency prevents duplicate customer
        # history/operation events while preserving separate retry attempts,
        # which have their own transaction IDs.
        if is_transaction_failure and failed_transaction_id:
            prior_failure = (await db.execute(
                select(PaymentWebhookEvent)
                .where(
                    PaymentWebhookEvent.transaction_id == failed_transaction_id,
                    PaymentWebhookEvent.status == "payment_failed",
                )
                .order_by(PaymentWebhookEvent.created_at.desc(), PaymentWebhookEvent.event_id.desc())
                .limit(1)
            )).scalar_one_or_none()
            if prior_failure is not None:
                return {"status": "already_processed", "event_id": prior_failure.event_id}
        linked_event = (
            prior_transaction_event if prior_transaction_event is not None
            else await _get_paddle_subscription_license_event(db, subscription_id)
        )
        if linked_event is None:
            # Do not acknowledge an unlinked event permanently; Paddle may retry after
            # the original purchase/renewal transaction is reconciled and linked.
            raise HTTPException(status_code=503, detail="Payment-failure event is awaiting subscription or transaction reconciliation.")
        customer = transaction.get("customer") or {}
        if not isinstance(customer, dict):
            raise HTTPException(status_code=400, detail="Paddle lifecycle event customer must be a JSON object.")
        customer_id = str(transaction.get("customer_id") or customer.get("id") or "").strip()
        status = "payment_failed" if is_transaction_failure else "subscription_past_due"
        db.add(PaymentWebhookEvent(
            event_id=event_id,
            status=status,
            license_id=linked_event.license_id,
            recipient_email=linked_event.recipient_email,
            transaction_id=(str(transaction.get("id") or "")[:100] or None)
                if is_transaction_failure else None,
            subscription_id=subscription_id or None,
            paddle_customer_id=(customer_id[:100] or linked_event.paddle_customer_id),
            created_at=occurred_at,
            updated_at=occurred_at,
        ))
        await db.commit()
        await _sync_billing_event_to_hostinger(db, event_id)
        await _record_operation_event(db, status, linked_event.license_id, None, None)
        return {"status": status, "event_id": event_id, "license_id": linked_event.license_id}

    # Keep non-cancellation subscription state transitions attached to the existing
    # license instead of silently acknowledging pause/resume/activation events.
    # Payment failure alone does not revoke access; explicit pause does. Resume and
    # activation only restore access when the license has not expired.
    if event_type in {"subscription.paused", "subscription.resumed", "subscription.activated"}:
        subscription_id = str(transaction.get("id") or "").strip()[:100]
        if not subscription_id:
            raise HTTPException(status_code=400, detail="Paddle subscription lifecycle event has no subscription ID.")
        from sqlalchemy import select
        await _lock_paddle_webhook_resource(db, subscription_id)
        if await _paddle_subscription_event_is_stale(db, subscription_id, occurred_at, event_id):
            return {"status": "ignored_stale_subscription_event", "event_id": event_id}
        duplicate = (await db.execute(
            select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == event_id)
        )).scalar_one_or_none()
        if duplicate is not None:
            return {"status": "already_processed", "event_id": event_id}
        # A previously confirmed cancellation is sticky. A delayed activation/resume
        # notification must not restore access; only a separately verified renewal
        # flow may resolve the account's billing state.
        canceled = (await db.execute(
            select(PaymentWebhookEvent)
            .where(
                PaymentWebhookEvent.subscription_id == subscription_id,
                PaymentWebhookEvent.status == "subscription_canceled",
            ).limit(1)
        )).scalar_one_or_none()
        if canceled is not None:
            return {"status": "ignored_after_cancellation", "event_id": event_id}
        linked_event = await _get_paddle_subscription_license_event(db, subscription_id)
        if linked_event is None or linked_event.license_id is None:
            raise HTTPException(status_code=503, detail="Subscription lifecycle event is awaiting license reconciliation.")
        license_obj = (await db.execute(
            select(SoftwareLicense).where(SoftwareLicense.id == linked_event.license_id).with_for_update()
        )).scalar_one_or_none()
        if license_obj is None:
            raise HTTPException(status_code=503, detail="Subscription lifecycle event is awaiting license reconciliation.")
        lifecycle_status = {
            "subscription.paused": "subscription_paused",
            "subscription.resumed": "subscription_resumed",
            "subscription.activated": "subscription_activated",
        }[event_type]
        now = datetime.now(timezone.utc)
        was_active = _license_is_current(license_obj, now)
        if event_type == "subscription.paused":
            license_obj.is_active = False
        elif license_obj.expires_at is None:
            license_obj.is_active = True
        else:
            expiry = license_obj.expires_at
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            license_obj.is_active = expiry > now
        db.add(PaymentWebhookEvent(
            event_id=event_id,
            status=lifecycle_status,
            license_id=license_obj.id,
            recipient_email=linked_event.recipient_email,
            subscription_id=subscription_id,
            paddle_customer_id=linked_event.paddle_customer_id,
            created_at=occurred_at,
            updated_at=occurred_at,
        ))
        _queue_customer_lifecycle_projection(db, license_obj, was_active, now)
        await db.commit()
        await _sync_billing_event_to_hostinger(db, event_id)
        if was_active != bool(license_obj.is_active):
            await _record_operation_event(db, lifecycle_status, license_obj.id, None, None)
        return {"status": lifecycle_status, "event_id": event_id, "license_id": license_obj.id}

    # Subscription lifecycle events must not be silently discarded: a confirmed
    # cancellation revokes future access for the license provisioned by its purchase.
    if event_type == "subscription.canceled":
        subscription_id = str(transaction.get("id") or "")[:100]
        if not subscription_id:
            raise HTTPException(status_code=400, detail="Paddle cancellation event has no subscription ID.")
        from sqlalchemy import select, update
        # Serialize lifecycle transitions for this subscription. The advisory lock
        # is transaction-scoped and avoids a late renewal racing a cancellation.
        await _lock_paddle_webhook_resource(db, subscription_id)
        if await _paddle_subscription_event_is_stale(db, subscription_id, occurred_at, event_id):
            return {"status": "ignored_stale_subscription_event", "event_id": event_id}
        duplicate_cancellation = (await db.execute(
            select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == event_id)
        )).scalar_one_or_none()
        if duplicate_cancellation is not None:
            return {"status": "already_canceled", "event_id": event_id}
        linked_event = await _get_paddle_subscription_license_event(db, subscription_id)
        if linked_event is None or linked_event.license_id is None:
            logger.warning("Paddle cancellation cannot yet be linked (event_id=%s)", event_id[:80])
            raise HTTPException(status_code=503, detail="Subscription cancellation is awaiting license reconciliation.")
        license_obj = (await db.execute(
            select(SoftwareLicense).where(SoftwareLicense.id == linked_event.license_id).with_for_update()
        )).scalar_one_or_none()
        if license_obj is None:
            raise HTTPException(status_code=503, detail="Subscription cancellation is awaiting license reconciliation.")
        changed = bool(license_obj.is_active)
        license_obj.is_active = False
        # Keep the original purchase/renewal event intact for billing history and
        # store cancellation as its own idempotent lifecycle event. The new event
        # is the latest subscription record, so late payment events see the sticky
        # canceled state without erasing the original payment's delivery status.
        now = datetime.now(timezone.utc)
        db.add(PaymentWebhookEvent(
            event_id=event_id,
            status="subscription_canceled",
            license_id=license_obj.id,
            recipient_email=linked_event.recipient_email,
            subscription_id=subscription_id,
            paddle_customer_id=linked_event.paddle_customer_id,
            created_at=occurred_at,
            updated_at=occurred_at,
        ))
        _queue_customer_lifecycle_projection(db, license_obj, changed, now)
        await db.commit()
        await _sync_billing_event_to_hostinger(db, event_id)
        if changed:
            await _record_operation_event(db, "subscription_canceled", license_obj.id, None, None)
            logger.info("Paddle subscription cancellation applied (license_id=%s)", license_obj.id)
        return {"status": "cancellation_applied" if changed else "already_canceled", "event_id": event_id}

    # Reconcile verified subscription price and lifecycle state from Paddle's
    # authoritative subscription.updated snapshot.
    if event_type == "subscription.updated":
        subscription_id = str(transaction.get("id") or "").strip()[:100]
        if not subscription_id:
            raise HTTPException(status_code=400, detail="Paddle subscription update has no subscription ID.")
        from sqlalchemy import select
        await _lock_paddle_webhook_resource(db, subscription_id)
        if await _paddle_subscription_event_is_stale(db, subscription_id, occurred_at, event_id):
            return {"status": "ignored_stale_subscription_event", "event_id": event_id}
        duplicate = (await db.execute(
            select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == event_id)
        )).scalar_one_or_none()
        if duplicate is not None:
            return {"status": "already_processed", "event_id": event_id}
        canceled = (await db.execute(
            select(PaymentWebhookEvent).where(
                PaymentWebhookEvent.subscription_id == subscription_id,
                PaymentWebhookEvent.status == "subscription_canceled",
            ).limit(1)
        )).scalar_one_or_none()
        linked_event = await _get_paddle_subscription_license_event(db, subscription_id)
        if linked_event is None or linked_event.license_id is None:
            raise HTTPException(status_code=503, detail="Subscription update is awaiting license reconciliation.")
        license_obj = (await db.execute(
            select(SoftwareLicense).where(SoftwareLicense.id == linked_event.license_id).with_for_update()
        )).scalar_one_or_none()
        if license_obj is None:
            raise HTTPException(status_code=503, detail="Subscription update is awaiting license reconciliation.")

        provider_status = transaction.get("status")
        if provider_status is not None and not isinstance(provider_status, str):
            raise HTTPException(status_code=400, detail="Paddle subscription status must be a string.")
        provider_status = (provider_status or "").strip().lower()
        status_supported = _is_supported_paddle_subscription_status(provider_status)
        if not status_supported:
            # Do not apply a new plan, billing period, or entitlement state from
            # an unfamiliar provider status. Persist the event for visibility,
            # but wait for a recognized snapshot or explicit reconciliation.
            logger.warning(
                "Paddle subscription update has an unrecognized status (subscription_id=%s)",
                subscription_id,
            )

        items = transaction.get("items") or []
        if not isinstance(items, list):
            raise HTTPException(status_code=400, detail="Paddle subscription items must be a JSON array.")
        price_ids = set()
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("price"), dict):
                price_id = item["price"].get("id")
                if isinstance(price_id, str) and price_id.strip():
                    price_ids.add(price_id.strip())
        plans = await _db_payment_plans(db, active_only=False)
        plan = next((p for p in plans if p.get("price_id") and p["price_id"] in price_ids), None)
        customer = transaction.get("customer") or {}
        if not isinstance(customer, dict):
            raise HTTPException(status_code=400, detail="Paddle subscription customer must be a JSON object.")
        customer_id = str(transaction.get("customer_id") or customer.get("id") or "").strip()
        now = datetime.now(timezone.utc)
        was_active = _license_is_current(license_obj, now)
        latest_lifecycle_event = await _latest_paddle_subscription_lifecycle_event(
            db, subscription_id
        )
        provider_canceled = provider_status in {"canceled", "cancelled"}
        is_canceled = canceled is not None or provider_canceled

        if is_canceled:
            # Both a newly reported cancellation and a previously confirmed
            # cancellation must leave the linked license disabled.
            license_obj.is_active = False
        elif status_supported:
            if plan is not None:
                license_obj.tier = plan["tier"]
                license_obj.max_monthly_audits = plan["monthly_audit_allowance"]
            billing_period_end = _apply_paddle_billing_period(
                license_obj, transaction,
                extend_expiry=provider_status in {"active", "trialing"},
            )

            if provider_status == "paused":
                license_obj.is_active = False
            elif (
                provider_status in {"active", "trialing"}
                and latest_lifecycle_event is not None
                and latest_lifecycle_event.status == "subscription_paused"
            ):
                expiry = license_obj.expires_at
                if expiry is not None and expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                license_obj.is_active = expiry is None or expiry > now

        if is_canceled:
            event_status = "subscription_canceled"
        elif provider_status == "paused":
            event_status = "subscription_paused"
        elif provider_status == "past_due":
            # Paddle's retry/dunning policy remains authoritative; past_due alone
            # does not revoke access while the provider retries payment.
            event_status = "subscription_updated_past_due"
        elif provider_status in {"active", "trialing"}:
            event_status = "subscription_updated_active"
        elif not status_supported:
            event_status = "subscription_update_unrecognized_status"
        else:
            event_status = "subscription_updated" if plan is not None else "subscription_update_unmapped_price"

        db.add(PaymentWebhookEvent(
            event_id=event_id, status=event_status, license_id=license_obj.id,
            recipient_email=linked_event.recipient_email, subscription_id=subscription_id,
            paddle_customer_id=(customer_id[:100] or linked_event.paddle_customer_id),
            created_at=occurred_at, updated_at=occurred_at,
        ))
        _queue_customer_lifecycle_projection(db, license_obj, was_active, now)
        await db.commit()
        await _sync_billing_event_to_hostinger(db, event_id)
        if was_active != bool(license_obj.is_active) or (plan is not None and not is_canceled and status_supported):
            await _record_operation_event(db, event_status, license_obj.id, None, None)
        if is_canceled:
            return {"status": "ignored_after_cancellation" if canceled is not None else "cancellation_applied",
                    "event_id": event_id, "license_id": license_obj.id}
        if provider_status == "paused":
            return {"status": "subscription_paused", "event_id": event_id, "license_id": license_obj.id}
        if provider_status == "past_due":
            return {"status": "subscription_past_due", "event_id": event_id, "license_id": license_obj.id}
        if provider_status in {"active", "trialing"}:
            return {"status": "plan_reconciled" if plan is not None else "subscription_active_unmapped_price",
                    "event_id": event_id, "license_id": license_obj.id}
        if not status_supported:
            return {"status": "unrecognized_subscription_status_ignored",
                    "event_id": event_id, "license_id": license_obj.id}
        return {"status": "plan_reconciled" if plan is not None else "unmapped_price_ignored",
                "event_id": event_id, "license_id": license_obj.id}

    if event_type != "transaction.completed":
        return {"status": "ignored", "event_id": event_id}
    if transaction.get("status") != "completed":
        return {"status": "payment_not_complete", "event_id": event_id}
    customer = transaction.get("customer") or {}
    if not isinstance(customer, dict):
        raise HTTPException(status_code=400, detail="Paddle transaction customer must be a JSON object.")
    custom_data = transaction.get("custom_data") or {}
    if not isinstance(custom_data, dict):
        raise HTTPException(status_code=400, detail="Paddle transaction custom_data must be a JSON object.")
    items = transaction.get("items") or []
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="Paddle transaction items must be a JSON array.")
    tier = str(custom_data.get("license_tier", "")).strip().lower()
    price_ids = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        price = item.get("price") or {}
        if not isinstance(price, dict):
            continue
        price_id = price.get("id")
        if isinstance(price_id, str) and price_id.strip():
            price_ids.add(price_id.strip())
    configured_plans = await _db_payment_plans(db, active_only=False)
    plans_by_tier = {p["tier"]: p for p in configured_plans}
    plan = plans_by_tier.get(tier)
    if plan is None or plan.get("price_id") not in price_ids:
        plan = next((candidate for candidate in configured_plans
                     if candidate.get("price_id") in price_ids), None)
    if plan is None or not plan.get("price_id"):
        raise HTTPException(status_code=400, detail="Completed Paddle transaction does not match a configured price.")

    from sqlalchemy import select
    # Resolve subscription renewals to the original account before provisioning.
    # Recurring transactions have new transaction IDs; treating each as a new purchase
    # would otherwise mint a fresh license and send duplicate credentials every month.
    transaction_id = str(transaction.get("id") or "")[:100] or None
    subscription_id = str(transaction.get("subscription_id") or "")[:100] or None
    if subscription_id:
        # Use the same subscription-scoped lock as cancellation so lifecycle state
        # transitions are serialized in PostgreSQL.
        await _lock_paddle_webhook_resource(db, subscription_id)
        linked_subscription_event = await _get_paddle_subscription_license_event(db, subscription_id)
        # Cancellation is sticky across later payment-failure/past-due events.
        # Checking only the newest event would let a later failure record hide the
        # cancellation and make a delayed transaction.completed event reactivate access.
        cancellation_event = (await db.execute(
            select(PaymentWebhookEvent)
            .where(
                PaymentWebhookEvent.subscription_id == subscription_id,
                PaymentWebhookEvent.status == "subscription_canceled",
            )
            .limit(1)
        )).scalar_one_or_none()
        if cancellation_event is not None:
            # A payment event is not proof that a canceled subscription was resumed.
            # Require a separately verified lifecycle/reconciliation action.
            # Still persist the late transaction as an ignored lifecycle event so
            # billing history and webhook idempotency remain complete.
            prior_event = (await db.execute(
                select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == event_id)
            )).scalar_one_or_none()
            if prior_event is not None:
                return {"status": "already_processed", "event_id": event_id}
            if transaction_id:
                prior_transaction = (await db.execute(
                    select(PaymentWebhookEvent)
                    .where(PaymentWebhookEvent.transaction_id == transaction_id)
                    .limit(1)
                )).scalar_one_or_none()
                if prior_transaction is not None:
                    return {"status": "already_processed", "event_id": prior_transaction.event_id}
            customer_id = str(
                transaction.get("customer_id") or customer.get("id") or ""
            ).strip()
            db.add(PaymentWebhookEvent(
                event_id=event_id,
                status="subscription_canceled",
                license_id=cancellation_event.license_id,
                recipient_email=cancellation_event.recipient_email,
                transaction_id=transaction_id,
                subscription_id=subscription_id,
                paddle_customer_id=(customer_id[:100] or cancellation_event.paddle_customer_id),
                created_at=occurred_at,
                updated_at=occurred_at,
            ))
            await db.commit()
            await _sync_billing_event_to_hostinger(db, event_id)
            return {"status": "subscription_canceled", "event_id": event_id,
                    "license_id": cancellation_event.license_id}
        if linked_subscription_event is not None and linked_subscription_event.license_id is not None:
            linked_license = (await db.execute(
                select(SoftwareLicense).where(SoftwareLicense.id == linked_subscription_event.license_id).with_for_update()
            )).scalar_one_or_none()
            if linked_license is not None:
                existing_event = (await db.execute(
                    select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == event_id)
                )).scalar_one_or_none()
                if existing_event is not None:
                    if existing_event.status in {"delivered", "subscription_renewed"}:
                        return {"status": "already_processed", "event_id": event_id}
                    return {"status": "delivery_in_progress", "event_id": event_id}
                if transaction_id:
                    # A failure notification can precede the eventual successful
                    # completion for this same transaction. Only a prior paid
                    # provisioning/renewal record makes this transaction a duplicate.
                    prior_renewal = (await db.execute(
                        _paddle_completed_transaction_event_query(transaction_id)
                    )).scalar_one_or_none()
                    if prior_renewal is not None:
                        return {"status": "already_processed", "event_id": prior_renewal.event_id}
                if await _paddle_subscription_event_is_stale(
                    db, subscription_id, occurred_at, event_id
                ):
                    # Preserve the verified payment in billing history and make
                    # retries idempotent, but do not let an older renewal overwrite
                    # a newer subscription lifecycle state or billing period.
                    stale_renewal = PaymentWebhookEvent(
                        event_id=event_id,
                        status="delivered",
                        license_id=linked_license.id,
                        recipient_email=linked_subscription_event.recipient_email,
                        transaction_id=transaction_id,
                        subscription_id=subscription_id,
                        paddle_customer_id=(
                            str(transaction.get("customer_id") or customer.get("id") or "").strip()[:100]
                            or linked_subscription_event.paddle_customer_id
                        ),
                        created_at=occurred_at,
                        updated_at=occurred_at,
                    )
                    db.add(stale_renewal)
                    await db.commit()
                    await _sync_billing_event_to_hostinger(db, event_id)
                    return {
                        "status": "ignored_stale_subscription_transaction",
                        "event_id": event_id,
                        "license_id": linked_license.id,
                    }
                renewal_now = datetime.now(timezone.utc)
                was_active = _license_is_current(linked_license, renewal_now)
                linked_license.tier = plan["tier"]
                linked_license.max_monthly_audits = plan["monthly_audit_allowance"]
                billing_period_end = _apply_paddle_billing_period(
                    linked_license, transaction, extend_expiry=True
                )
                expiry = linked_license.expires_at
                if expiry is not None and expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                latest_lifecycle_event = await _latest_paddle_subscription_lifecycle_event(
                    db, subscription_id
                )
                subscription_is_paused = (
                    latest_lifecycle_event is not None
                    and latest_lifecycle_event.status == "subscription_paused"
                )
                linked_license.is_active = (
                    not subscription_is_paused
                    and (expiry is None or expiry > renewal_now)
                )
                _queue_customer_lifecycle_projection(db, linked_license, was_active, renewal_now)
                renewal_customer_id = str(
                    transaction.get("customer_id") or customer.get("id") or ""
                ).strip()
                renewal_event = PaymentWebhookEvent(
                    event_id=event_id,
                    status="subscription_renewed",
                    license_id=linked_license.id,
                    recipient_email=linked_subscription_event.recipient_email,
                    transaction_id=transaction_id,
                    subscription_id=subscription_id,
                    paddle_customer_id=(renewal_customer_id[:100] or linked_subscription_event.paddle_customer_id),
                    created_at=occurred_at,
                    updated_at=occurred_at,
                )
                db.add(renewal_event)
                await db.commit()
                await _sync_billing_event_to_hostinger(db, event_id)
                await _record_operation_event(db, "subscription_renewed", linked_license.id, None, None)
                return {"status": "subscription_renewed", "event_id": event_id, "license_id": linked_license.id}

    # Paddle retries normally reuse event_id, but a transaction can also be
    # delivered under a distinct event ID. Reuse the original provisioning record
    # by transaction ID so a second notification cannot mint another license.
    if transaction_id:
        # Serialize provisioning for this purchase before looking up its event.
        # This closes the race where distinct event IDs arrive simultaneously
        # before either request inserts a webhook record.
        await _lock_paddle_webhook_resource(db, transaction_id, "transaction_id")
        # Do not let an earlier payment_failed row suppress a later successful
        # completion for the same transaction. Only successful provisioning
        # records are transaction-level duplicates.
        prior_transaction_event = (await db.execute(
            _paddle_completed_transaction_event_query(transaction_id)
        )).scalar_one_or_none()
        if prior_transaction_event is not None:
            event_id = prior_transaction_event.event_id
    webhook_event = (await db.execute(select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == event_id))).scalar_one_or_none()
    if webhook_event is None:
        recipient = str(customer.get("email") or "").strip()
        customer_name = str(customer.get("name") or "").strip()
        customer_id = str(transaction.get("customer_id") or customer.get("id") or "").strip()
        if not recipient and customer_id and os.getenv("PADDLE_API_KEY", "").strip():
            try:
                customer_response = await asyncio.to_thread(_paddle_api_request, f"/customers/{customer_id}")
                if not isinstance(customer_response, dict):
                    raise ValueError("Paddle customer response is not a JSON object")
                customer = customer_response.get("data") or {}
                if not isinstance(customer, dict):
                    raise ValueError("Paddle customer data is not a JSON object")
                recipient = str(customer.get("email") or "").strip()
                customer_name = str(customer.get("name") or "").strip()
            except Exception as exc:
                logger.error("Paddle customer lookup failed (error_type=%s)", type(exc).__name__)
                raise HTTPException(status_code=502, detail="Paddle customer details could not be retrieved; webhook can retry.") from exc
        if len(recipient) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", recipient):
            raise HTTPException(status_code=400, detail="Completed Paddle transaction has no valid customer email.")
        license_obj = SoftwareLicense(license_key=secrets.token_urlsafe(32), client_name=(customer_name or recipient)[:255],
            tier=plan["tier"], max_monthly_audits=plan["monthly_audit_allowance"], is_active=True,
            billing_period_ends_at=_paddle_billing_period_end(transaction))
        db.add(license_obj)
        await db.flush()
        webhook_event = PaymentWebhookEvent(
            event_id=event_id, status="email_pending", license_id=license_obj.id,
            recipient_email=recipient, transaction_id=str(transaction.get("id") or "")[:100] or None,
            subscription_id=str(transaction.get("subscription_id") or "")[:100] or None,
            paddle_customer_id=customer_id[:100] or None,
            created_at=occurred_at,
            updated_at=occurred_at,
        )
        db.add(webhook_event)
        await db.commit()
        await _sync_billing_event_to_hostinger(db, event_id)
    elif webhook_event.status in {"delivered", "subscription_renewed"}:
        return {"status": "already_processed", "event_id": event_id}
    if not webhook_event.transaction_id:
        webhook_event.transaction_id = str(transaction.get("id") or "")[:100] or None
    if not webhook_event.subscription_id:
        webhook_event.subscription_id = str(transaction.get("subscription_id") or "")[:100] or None
    if not webhook_event.paddle_customer_id:
        event_customer = transaction.get("customer") or {}
        event_customer_id = str(transaction.get("customer_id") or event_customer.get("id") or "").strip()
        webhook_event.paddle_customer_id = event_customer_id[:100] or None
    await db.commit()
    await _sync_billing_event_to_hostinger(db, event_id)

    # Claim email delivery atomically so simultaneous Paddle retries cannot send
    # the same license email twice. A stale claim can be recovered after a worker
    # crash; normal SMTP retries remain immediately available after a failed send.
    from datetime import timedelta
    from sqlalchemy import or_, update
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(minutes=5)
    claimed = await db.execute(
        update(PaymentWebhookEvent)
        .where(
            PaymentWebhookEvent.event_id == event_id,
            or_(
                PaymentWebhookEvent.status == "email_pending",
                (PaymentWebhookEvent.status == "email_sending")
                & (PaymentWebhookEvent.updated_at < stale_before),
            ),
        )
        .values(status="email_sending", updated_at=now)
        .returning(PaymentWebhookEvent.event_id)
    )
    if claimed.scalar_one_or_none() is None:
        current = (await db.execute(
            select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_id == event_id)
        )).scalar_one_or_none()
        if current is not None and current.status == "delivered":
            return {"status": "already_processed", "event_id": event_id}
        return {"status": "delivery_in_progress", "event_id": event_id}
    await db.commit()
    await _sync_billing_event_to_hostinger(db, event_id)

    license_obj = (await db.execute(select(SoftwareLicense).where(SoftwareLicense.id == webhook_event.license_id))).scalar_one_or_none()
    if license_obj is None:
        webhook_event.status = "email_pending"
        webhook_event.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await _sync_billing_event_to_hostinger(db, event_id)
        raise HTTPException(status_code=500, detail="The provisioned license record is unavailable.")
    try:
        await asyncio.to_thread(_send_license_email, webhook_event.recipient_email, license_obj.license_key,
            license_obj.tier, license_obj.max_monthly_audits)
    except Exception as exc:
        logger.error("License email delivery failed (error_type=%s)", type(exc).__name__)
        webhook_event.status = "email_pending"
        webhook_event.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await _sync_billing_event_to_hostinger(db, event_id)
        raise HTTPException(status_code=502, detail="Payment was recorded; license email is pending SMTP delivery retry.") from exc
    webhook_event.status = "delivered"
    webhook_event.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await _sync_billing_event_to_hostinger(db, event_id)
    return {"status": "provisioned", "event_id": event_id}

def _send_pdf_email(recipient: str, domain: str, report_id: int, pdf_bytes: bytes) -> None:
    """Send a user-requested report using SMTP configuration supplied only via environment."""

    message = EmailMessage()
    message["Subject"] = f"Your e-commerce audit report for {domain}"
    message["To"] = recipient
    message.set_content(
        f"Your requested e-commerce audit report for {domain} is attached.\n\n"
        "The report describes observed public signals and limitations. It does not claim "
        "complete security, WCAG conformance, Google indexing, or measured revenue impact.\n"
        f"Report reference: {report_id}\n"
    )
    message.add_attachment(
        pdf_bytes,
        maintype="application",
        subtype="pdf",
        filename=f"ecommerce-audit-{report_id}.pdf",
    )
    _send_email_message(message)


@app.post("/api/v1/reports/{report_id}/email")
async def email_audit_report(
    report_id: int,
    payload: ReportEmailRequest,
    response: Response,
    license_obj: SoftwareLicense = Depends(verify_license_or_api_key),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Email a saved PDF only on explicit request and only for a report owned by this license."""
    from sqlalchemy import select
    recipient = payload.recipient_email.strip()
    if not payload.recipient_confirmed:
        raise HTTPException(status_code=422, detail="Confirm that the recipient requested this report.")
    if len(recipient) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", recipient):
        raise HTTPException(status_code=422, detail="Provide a valid recipient email address.")
    row = (await db.execute(select(AuditReport).where(
        AuditReport.id == report_id,
        AuditReport.license_id == license_obj.id,
    ))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Audit report not found")
    report_file = (await operational_db.execute(select(CustomerReportFile).where(
        CustomerReportFile.report_id == row.id,
        CustomerReportFile.license_key == license_obj.license_key,
    ))).scalar_one_or_none()
    retention_days = await _get_report_retention_days(operational_db)
    pdf_bytes = await _read_customer_report_file(report_file) if report_file else await _read_report_pdf(row, retention_days)
    if len(pdf_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Report exceeds the email attachment size limit.")
    try:
        await asyncio.to_thread(
            _send_pdf_email, recipient, row.domain, row.id, pdf_bytes
        )
    except RuntimeError as exc:
        if str(exc) == "Email delivery is not configured":
            raise HTTPException(status_code=503, detail="Email delivery is not configured on this deployment.") from exc
        logger.error("Report email configuration rejected (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Email delivery configuration is invalid.") from exc
    except Exception as exc:
        logger.error("Report email delivery failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Email delivery failed; verify SMTP configuration and retry.") from exc
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "sent", "report_id": row.id}



async def _ensure_admin_tables(db: AsyncSession) -> None:
    """Create admin tables and bootstrap plans while serializing concurrent schema setup."""
    # Multiple cold-start requests can enter this lazy initializer simultaneously.
    # Serialize DDL + plan seeding within PostgreSQL; the transaction lock is released
    # by the caller's commit/rollback, preventing CREATE INDEX / INSERT deadlocks.
    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        await db.execute(text(
            "SELECT pg_advisory_xact_lock(hashtext('ecommerce_audit_admin_schema_v1'))"
        ))
    timestamp_type = "TIMESTAMPTZ" if dialect_name == "postgresql" else "DATETIME"
    timestamp_default = "NOW()" if dialect_name == "postgresql" else "CURRENT_TIMESTAMP"
    id_type = "BIGSERIAL PRIMARY KEY" if dialect_name == "postgresql" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    await db.execute(text(f"""
        CREATE TABLE IF NOT EXISTS saas_plan_packages (
            tier VARCHAR(50) PRIMARY KEY,
            label VARCHAR(100) NOT NULL,
            monthly_audit_allowance INTEGER NOT NULL CHECK (monthly_audit_allowance BETWEEN 1 AND 10000000),
            max_concurrent_audits INTEGER NOT NULL CHECK (max_concurrent_audits BETWEEN 1 AND 10000),
            paddle_price_id VARCHAR(100),
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at {timestamp_type} NOT NULL DEFAULT {timestamp_default},
            updated_at {timestamp_type} NOT NULL DEFAULT {timestamp_default}
        )
    """))
    await db.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_saas_plan_packages_paddle_price_id
        ON saas_plan_packages (paddle_price_id) WHERE paddle_price_id IS NOT NULL
    """))
    await db.execute(text(f"""
        CREATE TABLE IF NOT EXISTS saas_operation_events (
            id {id_type},
            event_type VARCHAR(80) NOT NULL,
            license_id INTEGER REFERENCES software_licenses(id) ON DELETE SET NULL,
            domain VARCHAR(255),
            error_type VARCHAR(120),
            created_at {timestamp_type} NOT NULL DEFAULT {timestamp_default}
        )
    """))
    await db.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_saas_operation_events_created
        ON saas_operation_events (created_at DESC, id DESC)
    """))
    await db.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_saas_operation_events_type_created
        ON saas_operation_events (event_type, created_at DESC)
    """))
    await db.execute(text(f"""
        CREATE TABLE IF NOT EXISTS saas_admin_action_logs (
            id {id_type},
            action VARCHAR(80) NOT NULL,
            entity_type VARCHAR(50) NOT NULL,
            entity_id VARCHAR(255),
            details_json TEXT NOT NULL DEFAULT '{{}}',
            created_at {timestamp_type} NOT NULL DEFAULT {timestamp_default}
        )
    """))
    await db.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_saas_admin_action_logs_created
        ON saas_admin_action_logs (created_at DESC, id DESC)
    """))
    # PaymentWebhookEvent columns and indexes are managed by the versioned schema
    # migrations and ORM metadata. Never ALTER a hot billing table inside a request:
    # concurrent webhook retries can hold row locks and deadlock with request-time DDL.
    # Migrate configured legacy plans without overwriting operator-managed values.
    for plan in _configured_payment_plans():
        tier = plan["tier"]
        env_suffix = tier.upper()
        # Safe product defaults must match the published plan tiers even when
        # optional per-tier environment overrides have not been configured.
        default_concurrency = {"starter": 1, "pro": 3, "business": 10}.get(tier, 1)
        try:
            concurrency = int(os.getenv(
                f"LICENSE_MAX_CONCURRENT_AUDITS_{env_suffix}",
                str(default_concurrency),
            ))
        except ValueError:
            concurrency = default_concurrency
        concurrency = min(10000, max(1, concurrency))
        await db.execute(text("""
            INSERT INTO saas_plan_packages
                (tier, label, monthly_audit_allowance, max_concurrent_audits, paddle_price_id, is_active)
            VALUES (:tier, :label, :allowance, :concurrency, :price_id, TRUE)
            ON CONFLICT (tier) DO NOTHING
        """), {"tier": tier, "label": plan["label"], "allowance": plan["monthly_audit_allowance"],
               "concurrency": concurrency, "price_id": plan["price_id"]})
        # Repair only the legacy default (1) when the explicit environment setting
        # requests a higher limit. Preserve non-default values set in the admin UI.
        if concurrency > 1:
            await db.execute(text("""
                UPDATE saas_plan_packages
                SET max_concurrent_audits=:concurrency, updated_at=:updated_at
                WHERE tier=:tier AND max_concurrent_audits=1
            """), {"tier": tier, "concurrency": concurrency, "updated_at": datetime.now(timezone.utc)})
    await db.commit()


def _sanitize_admin_log_value(value, *, depth: int = 0):
    """Bound and redact admin-log payloads before they reach persistent storage."""
    if depth > 5:
        return "[nested value omitted]"
    if isinstance(value, dict):
        cleaned = {}
        for key, item in list(value.items())[:100]:
            name = str(key)[:100]
            if re.search(r"(?i)(secret|password|passwd|token|credential|authorization|api.?key|license.?key|private.?key)", name):
                cleaned[name] = "[REDACTED]"
            else:
                cleaned[name] = _sanitize_admin_log_value(item, depth=depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_admin_log_value(item, depth=depth + 1) for item in value[:100]]
    if isinstance(value, str):
        # Redact secret-shaped assignments even when a caller accidentally places
        # a credential in an otherwise ordinary diagnostic string.
        from log_safety import redact_secrets
        return redact_secrets(value[:2000])
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:500]


async def _billing_email_has_other_license(
    db: AsyncSession, operational_db: AsyncSession, email: str, current_license_id: int
) -> bool:
    """Check cross-store email ownership without materializing every linked license."""
    from sqlalchemy import select, func, text, table, column, String

    normalized = email.strip().lower()
    identity_table = table(
        "customer_email_change_license_keys",
        column("license_key", String(100)),
    )
    await db.execute(text(
        "CREATE TEMP TABLE customer_email_change_license_keys "
        "(license_key VARCHAR(100) PRIMARY KEY)"
    ))
    identity_stream = None
    try:
        operational_identity_query = select(
            CustomerBillingEvent.license_key
        ).where(
            func.lower(CustomerBillingEvent.recipient_email) == normalized,
            CustomerBillingEvent.license_key.is_not(None),
        ).distinct().order_by(CustomerBillingEvent.license_key.asc())
        identity_stream = await operational_db.stream(operational_identity_query)
        identity_values = identity_stream.scalars()
        while True:
            batch = await identity_values.fetchmany(500)
            if not batch:
                break
            await db.execute(
                text(
                    "INSERT INTO customer_email_change_license_keys (license_key) "
                    "VALUES (:license_key) ON CONFLICT (license_key) DO NOTHING"
                ),
                [{"license_key": key} for key in batch],
            )
        operational_conflict = await db.scalar(
            select(SoftwareLicense.id)
            .join(identity_table, identity_table.c.license_key == SoftwareLicense.license_key)
            .where(SoftwareLicense.id != current_license_id)
            .limit(1)
        )
        legacy_conflict = await db.scalar(
            select(PaymentWebhookEvent.license_id).where(
                func.lower(PaymentWebhookEvent.recipient_email) == normalized,
                PaymentWebhookEvent.license_id.is_not(None),
                PaymentWebhookEvent.license_id != current_license_id,
            ).limit(1)
        )
        return operational_conflict is not None or legacy_conflict is not None
    except Exception:
        await db.rollback()
        raise
    finally:
        if identity_stream is not None:
            await identity_stream.close()
        # Drop explicitly so this helper is safe if a caller reuses the same
        # PostgreSQL session/transaction for another account-identity check.
        await db.execute(text("DROP TABLE IF EXISTS customer_email_change_license_keys"))




async def _sync_billing_event_to_hostinger(db: AsyncSession, event_id: str) -> bool:
    """Mirror a committed billing event and durably queue failed cross-database delivery."""
    from sqlalchemy import select
    try:
        # Match the worker's lock order (outbox row, then canonical event row)
        # so a live webhook update cannot race a retry or deadlock with it.
        pending = (await db.execute(
            select(BillingMirrorSyncOutbox)
            .where(BillingMirrorSyncOutbox.event_id == event_id)
            .with_for_update()
        )).scalar_one_or_none()
        event = (await db.execute(
            select(PaymentWebhookEvent)
            .where(PaymentWebhookEvent.event_id == event_id)
            .with_for_update()
        )).scalar_one_or_none()
        if event is None or event.license_id is None:
            await db.rollback()
            return False
        license_key = await db.scalar(
            select(SoftwareLicense.license_key).where(SoftwareLicense.id == event.license_id)
        )
        if not license_key:
            # The outbox and canonical event rows are already locked above.
            # Release both locks immediately when the operational license mapping
            # is missing; otherwise the caller's session can retain them until
            # request teardown and block the worker/reconciliation queue.
            await db.rollback()
            return False

        mirror_error = None
        if HostingerAsyncSessionLocal is None:
            mirror_error = "HostingerUnavailable"
        else:
            try:
                async with HostingerAsyncSessionLocal() as operational_db:
                    stored = await operational_db.get(CustomerBillingEvent, event.event_id)
                    if stored is None:
                        operational_db.add(CustomerBillingEvent(
                            event_id=event.event_id,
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
            except Exception as exc:
                mirror_error = type(exc).__name__

        if mirror_error:
            retry_attempts = next_outbox_attempt_count(
                pending.attempts if pending is not None else 0
            )
            retry_at = datetime.now(timezone.utc) + timedelta(
                seconds=outbox_retry_delay_seconds(retry_attempts)
            )
            if pending is None:
                db.add(BillingMirrorSyncOutbox(
                    event_id=event_id,
                    status="pending",
                    attempts=retry_attempts,
                    next_attempt_at=retry_at,
                    last_error=mirror_error[:120],
                ))
            else:
                pending.status = "pending"
                pending.attempts = retry_attempts
                pending.last_error = mirror_error[:120]
                pending.next_attempt_at = retry_at
                pending.processed_at = None
            await db.commit()
            logger.warning(
                "Billing history mirror deferred (error_type=%s, event_id_hash=%s)",
                mirror_error,
                hashlib.sha256(event_id.encode()).hexdigest()[:12],
            )
            return False

        if pending is not None:
            await db.delete(pending)
        # The marker is committed with the canonical event row. If this commit
        # fails after the Hostinger write, the worker's missing-marker backfill
        # safely replays the idempotent mirror operation.
        synced_at = datetime.now(timezone.utc)
        event_updated_at = event.updated_at
        if event_updated_at is not None and event_updated_at.tzinfo is None:
            event_updated_at = event_updated_at.replace(tzinfo=timezone.utc)
        event.billing_mirror_synced_at = max(synced_at, event_updated_at or synced_at)
        # Release both row locks before the caller proceeds with any other work.
        await db.commit()
        return True
    except Exception as exc:
        await db.rollback()
        logger.warning(
            "Billing history mirror bookkeeping failed (error_type=%s, event_id_hash=%s)",
            type(exc).__name__,
            hashlib.sha256(event_id.encode()).hexdigest()[:12],
        )
        return False


async def _write_admin_log(db: AsyncSession, action: str, entity_type: str,
                           entity_id: str | int | None, details: dict | None = None) -> None:
    """Persist sanitized admin activity in Hostinger, not the licensing database."""
    if HostingerAsyncSessionLocal is None:
        logger.warning("Admin activity log was not persisted because Hostinger is unavailable.")
        return
    safe_details = _sanitize_admin_log_value(details or {})
    try:
        async with HostingerAsyncSessionLocal() as operational_db:
            operational_db.add(AdminActionLog(
                action=action[:80],
                entity_type=entity_type[:50],
                entity_id=str(entity_id)[:255] if entity_id is not None else None,
                details_json=json.dumps(safe_details, separators=(",", ":"), ensure_ascii=True),
            ))
            await operational_db.commit()
    except Exception as exc:
        # Logging must not prevent an otherwise valid license/admin transaction.
        logger.warning("Admin activity log write failed (error_type=%s)", type(exc).__name__)


def _safe_audit_metadata_url(value: str | None) -> str | None:
    """Persist only public HTTP(S) URLs without credentials, private hosts, queries or fragments."""
    if not value:
        return None
    try:
        parts = urlsplit(str(value))
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        host = parts.hostname.rstrip(".").lower()
        if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".test", ".invalid")):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            return None
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = parts.port
        default_port = 80 if parts.scheme.lower() == "http" else 443
        netloc = f"{host}:{port}" if port and port != default_port else host
        return parts._replace(scheme=parts.scheme.lower(), netloc=netloc, query="", fragment="").geturl()
    except (TypeError, ValueError, UnicodeError):
        return None


def _redact_audit_metadata_text(value: object, *, limit: int = 2000) -> str:
    """Bound stored evidence and remove common credential-like assignments."""
    import re
    text_value = str(value or "")[:limit]
    text_value = re.sub(
        r"(?i)(authorization|cookie|set-cookie|api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret)(\s*[:=]\s*)([^\s,;]+)",
        r"\1\2[REDACTED]",
        text_value,
    )
    # Evidence excerpts may contain full request URLs. Keep useful path context but
    # never persist query parameters, fragments, or credential-bearing URLs.
    text_value = re.sub(
        r"https?://[^\s\"'<>]+",
        lambda match: _safe_audit_metadata_url(match.group(0).rstrip(".,;")) or "[URL OMITTED]",
        text_value,
        flags=re.IGNORECASE,
    )
    return text_value


def _safe_diagnostic_host(value: str | None) -> str | None:
    try:
        raw = (value or "").strip()
        if not raw:
            return None
        parsed = urlsplit(raw if "://" in raw else "https://" + raw)
        return (parsed.hostname or "")[:255] or None
    except Exception:
        return None


async def _record_operation_event(db: AsyncSession, event_type: str, license_id: int | None,
                                domain: str | None, error_type: str | None) -> None:
    """Write sanitized diagnostics to Hostinger; PostgreSQL remains license authority."""
    if HostingerAsyncSessionLocal is None:
        logger.warning("Operational diagnostic event was not persisted because Hostinger is unavailable.")
        return
    try:
        from sqlalchemy import select
        license_key = None
        if license_id is not None:
            license_key = await db.scalar(
                select(SoftwareLicense.license_key).where(SoftwareLicense.id == license_id)
            )
        async with HostingerAsyncSessionLocal() as operational_db:
            operational_db.add(OperationalDiagnosticEvent(
                event_type=event_type[:80],
                license_key=license_key,
                domain=(domain or "")[:255] or None,
                error_type=(error_type or "")[:120] or None,
            ))
            await operational_db.commit()
    except Exception as log_exc:
        logger.warning(
            "Operational diagnostic write failed (error_type=%s)",
            type(log_exc).__name__,
        )


async def _db_payment_plans(db: AsyncSession, active_only: bool = True) -> list[dict]:
    await _ensure_admin_tables(db)
    query = "SELECT tier, label, monthly_audit_allowance, max_concurrent_audits, paddle_price_id, is_active FROM saas_plan_packages WHERE LOWER(tier) IN ('starter', 'pro', 'business')"
    query += " ORDER BY monthly_audit_allowance ASC, tier ASC"
    rows = (await db.execute(text(query))).mappings().all()
    if not rows:
        # Preserve environment-configured plans only before any canonical package
        # rows have been created. Existing inactive rows remain authoritative.
        return _configured_payment_plans()
    if active_only:
        rows = [row for row in rows if bool(row["is_active"])]
    plans = []
    for row in rows:
        tier = str(row["tier"] or "").strip().lower()
        # Database package settings are authoritative when they contain a price ID.
        # For existing installations whose package row has no price yet, retain the
        # documented environment-based configuration path used by deployment setups.
        price_id = str(row["paddle_price_id"] or "").strip()
        # Never pass malformed persisted operator data through to Paddle. Treat
        # invalid legacy values as unconfigured so checkout fails closed; a valid
        # environment fallback remains available only when the DB value is absent
        # or malformed, and never changes the stored package record.
        if price_id and not re.fullmatch(r"pri_[A-Za-z0-9]+", price_id):
            logger.warning("Ignoring malformed Paddle price ID for package tier=%s", tier)
            price_id = ""
        if not price_id and tier:
            candidate = os.getenv(f"PADDLE_PRICE_ID_{tier.upper()}", "").strip()
            if re.fullmatch(r"pri_[A-Za-z0-9]+", candidate):
                price_id = candidate
        plans.append({
            "tier": tier, "label": row["label"],
            "monthly_audit_allowance": int(row["monthly_audit_allowance"]),
            "max_concurrent_audits": int(row["max_concurrent_audits"]),
            "price_id": price_id or None, "is_active": bool(row["is_active"])
        })
    return plans


class AdminPackageInput(BaseModel):
    tier: str
    label: str
    monthly_audit_allowance: int
    max_concurrent_audits: int = 1
    paddle_price_id: str | None = None
    is_active: bool = True


def _validate_admin_package(payload: AdminPackageInput) -> dict:
    tier = payload.tier.strip().lower()
    label = payload.label.strip()
    price_id = (payload.paddle_price_id or "").strip() or None
    if tier not in {"starter", "pro", "business"}:
        raise HTTPException(status_code=422, detail="Only Starter, Pro, and Business package tiers are supported.")
    if not label or len(label) > 100:
        raise HTTPException(status_code=422, detail="Package label must be 1-100 characters.")
    if not 1 <= payload.monthly_audit_allowance <= 10000000:
        raise HTTPException(status_code=422, detail="Monthly audit allowance must be between 1 and 10,000,000.")
    if not 1 <= payload.max_concurrent_audits <= 10000:
        raise HTTPException(status_code=422, detail="Concurrent audit limit must be between 1 and 10,000.")
    if price_id and not re.fullmatch(r"pri_[A-Za-z0-9]+", price_id):
        raise HTTPException(status_code=422, detail="Paddle price ID format is invalid.")
    return {"tier": tier, "label": label, "monthly_audit_allowance": payload.monthly_audit_allowance,
            "max_concurrent_audits": payload.max_concurrent_audits,
            "paddle_price_id": price_id, "is_active": payload.is_active}


@app.get("/api/v1/admin/agencies")
async def admin_list_business_agencies(
    request: Request,
    response: Response,
    search: str = Query(default="", max_length=254),
    status: str = Query(default="all", max_length=16),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000000),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return a bounded, searchable page of Business agency tenants and counts."""
    _require_admin_key(request)
    from sqlalchemy import func, select
    normalized_search = search.strip().lower()
    if status not in {"all", "active", "suspended"}:
        raise HTTPException(status_code=422, detail="Agency status filter is invalid.")
    filters = []
    if normalized_search:
        filters.append(func.lower(AgencyAccount.owner_email).like(f"%{normalized_search}%"))
    if status != "all":
        filters.append(AgencyAccount.status == status)
    base_query = select(AgencyAccount).where(*filters)
    total = int(await operational_db.scalar(
        select(func.count(AgencyAccount.id)).where(*filters)
    ) or 0)
    agencies = (await operational_db.execute(
        base_query.order_by(AgencyAccount.created_at.desc(), AgencyAccount.id.asc())
        .limit(limit).offset(offset)
    )).scalars().all()
    agency_ids = [item.id for item in agencies]
    client_counts = {}
    team_counts = {}
    if agency_ids:
        client_rows = (await operational_db.execute(
            select(AgencyClientWorkspace.agency_id, func.count(AgencyClientWorkspace.id))
            .where(AgencyClientWorkspace.agency_id.in_(agency_ids))
            .group_by(AgencyClientWorkspace.agency_id)
        )).all()
        team_rows = (await operational_db.execute(
            select(AgencyTeamMember.agency_id, func.count(AgencyTeamMember.id))
            .where(AgencyTeamMember.agency_id.in_(agency_ids))
            .group_by(AgencyTeamMember.agency_id)
        )).all()
        client_counts = {agency_id: int(count) for agency_id, count in client_rows}
        team_counts = {agency_id: int(count) for agency_id, count in team_rows}
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "items": [{
            "id": item.id,
            "owner_email": item.owner_email,
            "status": item.status,
            "client_count": client_counts.get(item.id, 0),
            "team_member_count": team_counts.get(item.id, 0),
            "created_at": item.created_at.isoformat() if item.created_at else None,
        } for item in agencies],
        "page": {
            "limit": limit, "offset": offset, "total": total,
            "has_more": offset + len(agencies) < total,
        },
    }


@app.get("/api/v1/admin/agencies/{agency_id}")
async def admin_get_business_agency_detail(
    agency_id: str,
    request: Request,
    response: Response,
    workspace_limit: int = Query(default=50, ge=1, le=100),
    workspace_offset: int = Query(default=0, ge=0, le=1000000),
    member_limit: int = Query(default=50, ge=1, le=100),
    member_offset: int = Query(default=0, ge=0, le=1000000),
    website_limit: int = Query(default=100, ge=1, le=100),
    website_offset: int = Query(default=0, ge=0, le=1000000),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return bounded, secret-free operational details for one agency tenant."""
    _require_admin_key(request)
    from sqlalchemy import func, select
    agency = await operational_db.scalar(
        select(AgencyAccount).where(AgencyAccount.id == agency_id)
    )
    if agency is None:
        raise HTTPException(status_code=404, detail="Business agency account was not found.")
    workspaces = (await operational_db.execute(
        select(AgencyClientWorkspace)
        .where(AgencyClientWorkspace.agency_id == agency.id)
        .order_by(AgencyClientWorkspace.created_at.desc(), AgencyClientWorkspace.id.asc())
        .offset(workspace_offset).limit(workspace_limit)
    )).scalars().all()
    members = (await operational_db.execute(
        select(AgencyTeamMember)
        .where(AgencyTeamMember.agency_id == agency.id)
        .order_by(AgencyTeamMember.created_at.desc(), AgencyTeamMember.id.asc())
        .offset(member_offset).limit(member_limit)
    )).scalars().all()
    workspace_ids = [item.id for item in workspaces]
    websites_by_workspace = {}
    website_counts = {}
    access_counts = {}
    if workspace_ids:
        ranked_website_ids = select(
            AgencyClientWebsite.id.label("site_id"),
            AgencyClientWebsite.workspace_id.label("workspace_id"),
            func.row_number().over(
                partition_by=AgencyClientWebsite.workspace_id,
                order_by=(
                    AgencyClientWebsite.connected_at.desc(),
                    AgencyClientWebsite.id.desc(),
                ),
            ).label("site_rank"),
        ).where(
            AgencyClientWebsite.agency_id == agency.id,
            AgencyClientWebsite.workspace_id.in_(workspace_ids),
        ).subquery("ranked_agency_workspace_websites")
        website_rows = (await operational_db.execute(
            select(AgencyClientWebsite)
            .join(ranked_website_ids, AgencyClientWebsite.id == ranked_website_ids.c.site_id)
            .where(
                ranked_website_ids.c.site_rank > website_offset,
                ranked_website_ids.c.site_rank <= website_offset + website_limit,
            )
            .order_by(
                AgencyClientWebsite.workspace_id.asc(),
                AgencyClientWebsite.connected_at.desc(),
                AgencyClientWebsite.id.desc(),
            )
        )).scalars().all()
        website_count_rows = (await operational_db.execute(
            select(AgencyClientWebsite.workspace_id, func.count(AgencyClientWebsite.id))
            .where(
                AgencyClientWebsite.agency_id == agency.id,
                AgencyClientWebsite.workspace_id.in_(workspace_ids),
            )
            .group_by(AgencyClientWebsite.workspace_id)
        )).all()
        website_counts = {workspace_id: int(count) for workspace_id, count in website_count_rows}
        for site in website_rows:
            websites_by_workspace.setdefault(site.workspace_id, []).append({
                "host": site.site_host,
                "status": site.status,
                "connection_type": site.connection_type,
                "plugin_version": site.plugin_version,
                "wordpress_version": site.wordpress_version,
                "woocommerce_version": site.woocommerce_version,
                "last_seen_at": site.last_seen_at.isoformat() if site.last_seen_at else None,
                "disconnected_at": site.disconnected_at.isoformat() if site.disconnected_at else None,
            })
        access_rows = (await operational_db.execute(
            select(AgencyWorkspaceAccess.workspace_id, func.count(AgencyWorkspaceAccess.id))
            .where(
                AgencyWorkspaceAccess.agency_id == agency.id,
                AgencyWorkspaceAccess.workspace_id.in_(workspace_ids),
            )
            .group_by(AgencyWorkspaceAccess.workspace_id)
        )).all()
        access_counts = {workspace_id: int(count) for workspace_id, count in access_rows}
    workspace_total = int(await operational_db.scalar(
        select(func.count(AgencyClientWorkspace.id)).where(
            AgencyClientWorkspace.agency_id == agency.id
        )
    ) or 0)
    member_total = int(await operational_db.scalar(
        select(func.count(AgencyTeamMember.id)).where(
            AgencyTeamMember.agency_id == agency.id
        )
    ) or 0)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "agency": {
            "id": agency.id,
            "owner_email": agency.owner_email,
            "status": agency.status,
            "created_at": agency.created_at.isoformat() if agency.created_at else None,
            "updated_at": agency.updated_at.isoformat() if agency.updated_at else None,
        },
        "workspaces": [{
            "id": item.id,
            "display_name": item.display_name,
            "external_reference": item.external_reference,
            "status": item.status,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "website_connections": websites_by_workspace.get(item.id, []),
            "website_connection_count": website_counts.get(item.id, 0),
            "website_connections_truncated": website_offset + len(websites_by_workspace.get(item.id, [])) < website_counts.get(item.id, 0),
            "website_connections_page": {
                "limit": website_limit,
                "offset": website_offset,
                "total": website_counts.get(item.id, 0),
                "has_more": website_offset + len(websites_by_workspace.get(item.id, [])) < website_counts.get(item.id, 0),
            },
            "team_access_count": access_counts.get(item.id, 0),
        } for item in workspaces],
        "team_members": [{
            "id": item.id,
            "email": item.email,
            "role": item.role,
            "status": item.status,
            "invited_by": item.invited_by,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "accepted_at": item.accepted_at.isoformat() if item.accepted_at else None,
        } for item in members],
        "page": {
            "workspaces_returned": len(workspaces),
            "workspaces_total": workspace_total,
            "workspace_limit": workspace_limit,
            "workspace_offset": workspace_offset,
            "workspaces_has_more": workspace_offset + len(workspaces) < workspace_total,
            "team_members_returned": len(members),
            "team_members_total": member_total,
            "member_limit": member_limit,
            "member_offset": member_offset,
            "members_has_more": member_offset + len(members) < member_total,
            "website_connections_truncated": any(
                website_offset + len(websites_by_workspace.get(item.id, [])) < website_counts.get(item.id, 0)
                for item in workspaces
            ),
            "website_limit": website_limit,
            "website_offset": website_offset,
            "truncated": (
                len(workspaces) < workspace_total
                or len(members) < member_total
                or any(
                    website_counts.get(item.id, 0) > len(websites_by_workspace.get(item.id, []))
                    for item in workspaces
                )
            ),
        },
    }


@app.patch("/api/v1/admin/agencies/{agency_id}")
async def admin_update_business_agency(
    agency_id: str,
    payload: AdminAgencyStatusUpdate,
    request: Request,
    response: Response,
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Suspend or reactivate an agency; suspension revokes team and client-site access."""
    _require_admin_key(request)
    from sqlalchemy import select, update
    agency = await operational_db.scalar(
        select(AgencyAccount).where(AgencyAccount.id == agency_id).with_for_update()
    )
    if agency is None:
        raise HTTPException(status_code=404, detail="Business agency account was not found.")
    now = datetime.now(timezone.utc)
    previous_status = agency.status
    agency.status = payload.status
    if payload.status == "suspended":
        # Apply lifecycle invalidation in SQL rather than loading every session,
        # challenge, and invitation into application memory.
        await operational_db.execute(update(AgencyTeamSession).where(
            AgencyTeamSession.agency_id == agency.id,
            AgencyTeamSession.revoked_at.is_(None),
        ).values(revoked_at=now))
        await operational_db.execute(update(AgencyTeamLoginChallenge).where(
            AgencyTeamLoginChallenge.agency_id == agency.id,
            AgencyTeamLoginChallenge.consumed_at.is_(None),
        ).values(consumed_at=now))
        await operational_db.execute(update(AgencyTeamMember).where(
            AgencyTeamMember.agency_id == agency.id,
            AgencyTeamMember.status == "invited",
        ).values(
            status="revoked",
            invitation_token_hash=None,
            invitation_expires_at=None,
        ))
        # Suspension is a durable access revocation, not a temporary gate:
        # invalidate all client-site credentials so reactivation cannot
        # silently restore previously issued WordPress plugin tokens.
        await operational_db.execute(update(AgencyClientWebsite).where(
            AgencyClientWebsite.agency_id == agency.id,
            AgencyClientWebsite.status == "active",
        ).values(
            status="disconnected",
            disconnected_at=now,
            site_token_hash=None,
        ))
        await operational_db.execute(update(AgencyWebsiteConnectChallenge).where(
            AgencyWebsiteConnectChallenge.agency_id == agency.id,
            AgencyWebsiteConnectChallenge.consumed_at.is_(None),
        ).values(consumed_at=now))
    agency.updated_at = now
    await operational_db.commit()
    if previous_status != agency.status:
        await _write_admin_log(
            operational_db,
            "agency_status_changed",
            "agency",
            agency.id,
            {
                "previous_status": previous_status,
                "new_status": agency.status,
                "team_sessions_revoked": payload.status == "suspended",
                "wordpress_connections_revoked": payload.status == "suspended",
            },
        )
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "id": agency.id,
        "status": agency.status,
        "team_sessions_revoked": payload.status == "suspended",
        "wordpress_connections_revoked": payload.status == "suspended",
        "updated_at": now.isoformat(),
    }


@app.get("/api/v1/admin/packages")
async def admin_list_packages(request: Request, db: AsyncSession = Depends(get_async_db)):
    _require_admin_key(request)
    return {"packages": await _db_payment_plans(db, active_only=False)}


@app.post("/api/v1/admin/packages")
async def admin_create_package(payload: AdminPackageInput, request: Request,
                               db: AsyncSession = Depends(get_async_db)):
    _require_admin_key(request)
    values = _validate_admin_package(payload)
    await _ensure_admin_tables(db)
    if values["paddle_price_id"]:
        duplicate = (await db.execute(text("""
            SELECT tier FROM saas_plan_packages WHERE paddle_price_id=:price_id
        """), {"price_id": values["paddle_price_id"]})).scalar_one_or_none()
        if duplicate:
            raise HTTPException(status_code=409, detail="That Paddle price is already assigned to another package.")
    try:
        await db.execute(text("""
            INSERT INTO saas_plan_packages
                (tier, label, monthly_audit_allowance, max_concurrent_audits, paddle_price_id, is_active)
            VALUES (:tier, :label, :monthly_audit_allowance, :max_concurrent_audits, :paddle_price_id, :is_active)
        """), values)
        # Creating a package must not silently mutate pre-existing license
        # entitlements that happen to use the same tier identifier (for example,
        # legacy/manual licenses). New defaults apply to future assignments;
        # existing entitlements are changed explicitly through client management.
        await _write_admin_log(db, "package.created", "package", values["tier"], {
            "monthly_audit_allowance": values["monthly_audit_allowance"],
            "max_concurrent_audits": values["max_concurrent_audits"], "is_active": values["is_active"]})
        await db.commit()
    except Exception as exc:
        await db.rollback()
        if "IntegrityError" in type(exc).__name__:
            # A concurrent admin request can pass the preflight lookup and still
            # collide with the database unique index. Return the actionable conflict
            # rather than misreporting every uniqueness violation as a duplicate tier.
            if values["paddle_price_id"]:
                duplicate_price = (await db.execute(text("""
                    SELECT tier FROM saas_plan_packages WHERE paddle_price_id=:price_id
                """), {"price_id": values["paddle_price_id"]})).scalar_one_or_none()
                if duplicate_price:
                    raise HTTPException(
                        status_code=409,
                        detail="That Paddle price is already assigned to another package.",
                    ) from exc
            duplicate_tier = (await db.execute(text("""
                SELECT tier FROM saas_plan_packages WHERE tier=:tier
            """), {"tier": values["tier"]})).scalar_one_or_none()
            if duplicate_tier:
                raise HTTPException(status_code=409, detail="A package with this tier already exists.") from exc
            raise HTTPException(status_code=409, detail="Package conflicts with an existing unique value.") from exc
        logger.error("Admin package creation failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Unable to create package.") from exc
    return {"status": "created", "tier": values["tier"]}


@app.patch("/api/v1/admin/packages/{tier}")
async def admin_update_package(tier: str, payload: AdminPackageInput, request: Request,
                               db: AsyncSession = Depends(get_async_db)):
    _require_admin_key(request)
    values = _validate_admin_package(payload)
    tier = tier.strip().lower()
    if values["tier"] != tier:
        raise HTTPException(status_code=422, detail="Package tier is immutable; create a new package to use a different identifier.")
    await _ensure_admin_tables(db)
    if values["paddle_price_id"]:
        duplicate = (await db.execute(text("""
            SELECT tier FROM saas_plan_packages WHERE paddle_price_id=:price_id AND tier<>:tier
        """), {"price_id": values["paddle_price_id"], "tier": tier})).scalar_one_or_none()
        if duplicate:
            raise HTTPException(status_code=409, detail="That Paddle price is already assigned to another package.")
    previous_allowance = (await db.execute(text("""
        SELECT monthly_audit_allowance FROM saas_plan_packages WHERE tier=:tier
    """), {"tier": tier})).scalar_one_or_none()
    result = await db.execute(text("""
        UPDATE saas_plan_packages SET label=:label,
          monthly_audit_allowance=:monthly_audit_allowance,
          max_concurrent_audits=:max_concurrent_audits,
          paddle_price_id=:paddle_price_id, is_active=:is_active, updated_at=CURRENT_TIMESTAMP
        WHERE tier=:tier
    """), values)
    if result.rowcount == 0:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Package not found.")
    # Update inherited quotas only. Preserve per-client overrides configured by
    # an operator through the client-management endpoint.
    if previous_allowance is not None and int(previous_allowance) != values["monthly_audit_allowance"]:
        await db.execute(text("""
            UPDATE software_licenses SET max_monthly_audits=:allowance
            WHERE LOWER(tier)=:tier AND max_monthly_audits=:previous_allowance
        """), {
            "allowance": values["monthly_audit_allowance"],
            "tier": tier,
            "previous_allowance": int(previous_allowance),
        })
    await _write_admin_log(db, "package.updated", "package", tier, {
        "monthly_audit_allowance": values["monthly_audit_allowance"],
        "max_concurrent_audits": values["max_concurrent_audits"], "is_active": values["is_active"]})
    await db.commit()
    return {"status": "updated", "tier": tier}


@app.delete("/api/v1/admin/packages/{tier}")
async def admin_deactivate_package(tier: str, request: Request, db: AsyncSession = Depends(get_async_db)):
    """Soft-delete packages to preserve subscription/account history."""
    _require_admin_key(request)
    tier = tier.strip().lower()
    if tier not in {"starter", "pro", "business"}:
        raise HTTPException(status_code=404, detail="Package not found.")
    await _ensure_admin_tables(db)
    result = await db.execute(text("""
        UPDATE saas_plan_packages SET is_active=FALSE, updated_at=CURRENT_TIMESTAMP WHERE tier=:tier
    """), {"tier": tier})
    if result.rowcount == 0:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Package not found.")
    await _write_admin_log(db, "package.deactivated", "package", tier)
    await db.commit()
    return {"status": "deactivated", "tier": tier}



@app.post("/api/v1/admin/sync-outboxes/retry")
async def admin_retry_sync_outbox(
    request: Request,
    queue: str = Query(...),
    limit: int = Query(200, ge=1, le=200),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Make a bounded set of pending cross-database sync events eligible for the next worker cycle."""
    _require_admin_key(request)
    from sqlalchemy import select

    queue_models = {
        "customer_lifecycle": (CustomerLifecycleSyncOutbox, db),
        "customer_email_identity": (CustomerEmailIdentitySyncOutbox, operational_db),
        "billing_mirror": (BillingMirrorSyncOutbox, db),
    }
    selected = queue_models.get(queue)
    if selected is None:
        raise HTTPException(
            status_code=422,
            detail="Queue must be customer_lifecycle, customer_email_identity, or billing_mirror.",
        )
    model, queue_db = selected
    now = datetime.now(timezone.utc)
    items = (await queue_db.execute(
        select(model)
        .where(model.status == "pending")
        .order_by(model.next_attempt_at.asc(), model.created_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )).scalars().all()
    for item in items:
        item.next_attempt_at = now
    await queue_db.commit()
    # Keep the admin activity trail in Hostinger's operational database,
    # regardless of which database owns the selected outbox table.
    await _write_admin_log(
        db,
        "sync_outbox.retry_queued",
        queue,
        None,
        {"requested_limit": limit, "queued": len(items)},
    )
    return {
        "queue": queue,
        "status": "queued" if items else "empty",
        "queued": len(items),
        "next_worker_cycle": bool(items),
        "checked_at": now.isoformat(),
    }


@app.get("/api/v1/admin/billing/mirror-status")
async def admin_billing_mirror_status(
    request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """Expose safe aggregate diagnostics for cross-database billing delivery."""
    _require_admin_key(request)
    from sqlalchemy import func, select

    now = datetime.now(timezone.utc)
    pending = int((await db.execute(
        select(func.count(BillingMirrorSyncOutbox.event_id)).where(
            BillingMirrorSyncOutbox.status == "pending"
        )
    )).scalar_one() or 0)
    due = int((await db.execute(
        select(func.count(BillingMirrorSyncOutbox.event_id)).where(
            BillingMirrorSyncOutbox.status == "pending",
            BillingMirrorSyncOutbox.next_attempt_at <= now,
        )
    )).scalar_one() or 0)
    completed = int((await db.execute(
        select(func.count(BillingMirrorSyncOutbox.event_id)).where(
            BillingMirrorSyncOutbox.status == "completed"
        )
    )).scalar_one() or 0)
    oldest_due = await db.scalar(
        select(func.min(BillingMirrorSyncOutbox.next_attempt_at)).where(
            BillingMirrorSyncOutbox.status == "pending",
            BillingMirrorSyncOutbox.next_attempt_at <= now,
        )
    )
    max_attempts = int((await db.execute(
        select(func.coalesce(func.max(BillingMirrorSyncOutbox.attempts), 0)).where(
            BillingMirrorSyncOutbox.status == "pending"
        )
    )).scalar_one() or 0)
    return {
        "pending": pending,
        "due": due,
        "completed": completed,
        "max_attempts": max_attempts,
        "oldest_due_at": oldest_due.isoformat() if oldest_due else None,
        "checked_at": now.isoformat(),
    }


@app.post("/api/v1/admin/billing/mirror-retry")
async def admin_retry_billing_mirror_deliveries(
    request: Request,
    limit: int = Query(200, ge=1, le=200),
    db: AsyncSession = Depends(get_async_db),
):
    """Make a bounded set of pending billing mirror deliveries eligible on the next worker cycle."""
    _require_admin_key(request)
    from sqlalchemy import select

    now = datetime.now(timezone.utc)
    items = (await db.execute(
        select(BillingMirrorSyncOutbox)
        .where(BillingMirrorSyncOutbox.status == "pending")
        .order_by(
            BillingMirrorSyncOutbox.next_attempt_at.asc(),
            BillingMirrorSyncOutbox.created_at.asc(),
        )
        .limit(limit)
        .with_for_update(skip_locked=True)
    )).scalars().all()
    for item in items:
        item.next_attempt_at = now
    await db.commit()
    await _write_admin_log(
        db,
        "billing.mirror_retry_queued",
        "billing_mirror_sync_outbox",
        None,
        {"requested_limit": limit, "queued": len(items)},
    )
    return {
        "status": "queued" if items else "empty",
        "queued": len(items),
        "next_worker_cycle": bool(items),
        "checked_at": now.isoformat(),
    }


@app.post("/api/v1/admin/billing/reconcile")
async def admin_reconcile_billing_history(
    request: Request,
    response: Response,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=1000000),
    db: AsyncSession = Depends(get_async_db),
):
    """Repair a bounded page of Hostinger billing mirrors from canonical webhook records."""
    _require_admin_key(request)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    if HostingerAsyncSessionLocal is None:
        raise HTTPException(status_code=503, detail="Operational billing storage is unavailable.")
    from sqlalchemy import select, func
    total = int((await db.execute(
        select(func.count(PaymentWebhookEvent.event_id)).where(
            PaymentWebhookEvent.license_id.is_not(None)
        )
    )).scalar_one() or 0)
    events = (await db.execute(
        select(PaymentWebhookEvent.event_id)
        .where(PaymentWebhookEvent.license_id.is_not(None))
        .order_by(PaymentWebhookEvent.created_at.desc(), PaymentWebhookEvent.event_id.desc())
        .offset(offset)
        .limit(limit)
    )).scalars().all()
    repaired = 0
    failed = 0
    for event_id in events:
        if await _sync_billing_event_to_hostinger(db, event_id):
            repaired += 1
        else:
            failed += 1
    await _write_admin_log(db, "billing.history_reconciled", "billing_history", None, {
        "offset": offset, "page_count": len(events), "repaired": repaired, "failed": failed,
    })
    return {
        "status": "completed" if failed == 0 else "partial",
        "total_source_events": total,
        "page_count": len(events),
        "repaired": repaired,
        "failed": failed,
        "next_offset": offset + len(events) if offset + len(events) < total else None,
    }


@app.get("/api/v1/admin/actions")
async def admin_action_history(
    request: Request,
    response: Response,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0, le=1000000),
    action: str = Query(default="", max_length=100),
    entity_type: str = Query(default="", max_length=80),
    entity_id: str = Query(default="", max_length=160),
    db: AsyncSession = Depends(get_async_db),
):
    """Return a bounded, newest-first page of sanitized administrator activity."""
    _require_admin_key(request)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    if HostingerAsyncSessionLocal is None:
        raise HTTPException(status_code=503, detail="Operational activity storage is unavailable.")
    from sqlalchemy import select, func
    filters = []
    if action.strip():
        filters.append(AdminActionLog.action.ilike(f"%{action.strip()}%"))
    if entity_type.strip():
        filters.append(AdminActionLog.entity_type.ilike(f"%{entity_type.strip()}%"))
    if entity_id.strip():
        filters.append(AdminActionLog.entity_id.ilike(f"%{entity_id.strip()}%"))
    async with HostingerAsyncSessionLocal() as operational_db:
        total_query = select(func.count(AdminActionLog.id))
        rows_query = select(AdminActionLog)
        if filters:
            total_query = total_query.where(*filters)
            rows_query = rows_query.where(*filters)
        total = int((await operational_db.execute(total_query)).scalar_one() or 0)
        rows = (await operational_db.execute(
            rows_query
            .order_by(AdminActionLog.created_at.desc(), AdminActionLog.id.desc())
            .offset(offset)
            .limit(limit)
        )).scalars().all()
    actions = []
    for row in rows:
        # Older rows may predate write-time sanitization or may have been manually
        # edited. Never let one malformed payload break the whole activity page.
        try:
            parsed_details = json.loads(row.details_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed_details = {"_warning": "Stored activity details were invalid and have been omitted."}
        if not isinstance(parsed_details, dict):
            parsed_details = {"_warning": "Stored activity details were not an object and have been omitted."}
        safe_details = _sanitize_admin_log_value(parsed_details)
        actions.append({
            "id": row.id, "action": row.action, "entity_type": row.entity_type,
            "entity_id": row.entity_id, "details": safe_details,
            "created_at": row.created_at.isoformat() if row.created_at else None
        })
    return {
        "actions": actions,
        "page": {"limit": limit, "offset": offset, "total": total, "has_more": offset + len(actions) < total},
    }


# ----------------------- Admin operations dashboard -----------------------
# Fail closed: configure ADMIN_API_KEY as a deployment secret. Never log its value.
def _require_admin_key(request: Request) -> None:
    expected = os.getenv("ADMIN_API_KEY", "").strip()
    supplied = request.headers.get("x-admin-key", "")
    if len(expected.encode("utf-8")) < 32:
        logger.error("Admin access is unavailable because ADMIN_API_KEY is missing or too short.")
        raise HTTPException(status_code=503, detail="Admin access is not securely configured.")
    if not supplied:
        raise HTTPException(status_code=401, detail="Admin authentication required.")
    if not hmac.compare_digest(expected, supplied):
        raise HTTPException(status_code=403, detail="Admin authentication failed.")


@app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
async def admin_dashboard_page():
    """Serve the operator-only dashboard shell; every data endpoint independently authenticates."""
    return FileResponse(Path(__file__).resolve().parent / "admin_portal.html")


@app.get("/api/v1/admin/settings/report-retention")
async def admin_get_report_retention(
    request: Request,
    response: Response,
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return the owner-managed PDF retention policy from Hostinger MySQL."""
    _require_admin_key(request)
    from sqlalchemy import select
    days = await _get_report_retention_days(operational_db)
    setting = (await operational_db.execute(
        select(PlatformSetting).where(PlatformSetting.setting_key == "report_retention_days")
    )).scalar_one_or_none()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "retention_days": days,
        "source": "hostinger_mysql" if setting is not None else "environment_default",
        "minimum_days": 1,
        "maximum_days": 3650,
        "applies_to": "new_reports",
    }


@app.put("/api/v1/admin/settings/report-retention")
async def admin_update_report_retention(
    request: Request,
    response: Response,
    days: int = Query(..., ge=1, le=3650),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Persist the retention policy for newly generated reports in Hostinger MySQL."""
    _require_admin_key(request)
    from sqlalchemy import select
    setting = (await operational_db.execute(
        select(PlatformSetting)
        .where(PlatformSetting.setting_key == "report_retention_days")
        .with_for_update()
    )).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if setting is None:
        operational_db.add(PlatformSetting(
            setting_key="report_retention_days",
            setting_value=str(days),
            updated_at=now,
        ))
    else:
        setting.setting_value = str(days)
        setting.updated_at = now
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "retention_days": days,
        "source": "hostinger_mysql",
        "minimum_days": 1,
        "maximum_days": 3650,
        "applies_to": "new_reports",
        "updated_at": now.isoformat(),
    }



@app.get("/api/v1/admin/payment-events")
async def admin_payment_events(
    request: Request,
    response: Response,
    limit: int = Query(50, ge=1, le=100),
    # Candidate rows are fetched from both PostgreSQL and Hostinger MySQL
    # before merging in Python. Bound the cross-store candidate window.
    offset: int = Query(0, ge=0, le=10000),
    status: str | None = Query(None, min_length=1, max_length=40),
    db: AsyncSession = Depends(get_async_db),
):
    """Merge operational and canonical billing events so partial migration never hides history."""
    _require_admin_key(request)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    if HostingerAsyncSessionLocal is None:
        raise HTTPException(status_code=503, detail="Operational billing history is unavailable.")
    from sqlalchemy import select

    pg_statement = select(PaymentWebhookEvent)
    host_statement = select(CustomerBillingEvent)
    if status:
        pg_statement = pg_statement.where(PaymentWebhookEvent.status == status)
        host_statement = host_statement.where(CustomerBillingEvent.status == status)
    pg_ids_statement = select(PaymentWebhookEvent.event_id)
    if status:
        pg_ids_statement = pg_ids_statement.where(PaymentWebhookEvent.status == status)
    pg_id_stream = await db.stream_scalars(
        pg_ids_statement.order_by(PaymentWebhookEvent.event_id.asc())
    )
    pg_stream_closed = False
    try:
        async with HostingerAsyncSessionLocal() as operational_db:
            host_ids_statement = select(CustomerBillingEvent.event_id)
            if status:
                host_ids_statement = host_ids_statement.where(CustomerBillingEvent.status == status)
            host_id_stream = await operational_db.stream_scalars(
                host_ids_statement.order_by(CustomerBillingEvent.event_id.asc())
            )
            try:
                total = await _count_sorted_billing_event_id_union(
                    pg_id_stream, host_id_stream
                )
            finally:
                await host_id_stream.close()
                await pg_id_stream.close()
                pg_stream_closed = True
            candidate_limit = offset + limit
            host_rows = (await operational_db.execute(
                host_statement.order_by(
                    CustomerBillingEvent.created_at.desc(), CustomerBillingEvent.event_id.desc()
                ).limit(candidate_limit)
            )).scalars().all()
        pg_rows = (await db.execute(
            pg_statement.order_by(
                PaymentWebhookEvent.created_at.desc(), PaymentWebhookEvent.event_id.desc()
            ).limit(candidate_limit)
        )).scalars().all()
    
        # PostgreSQL is the canonical webhook/entitlement record; Hostinger is its
        # operational mirror. Prefer canonical values for duplicate event IDs.
        merged = {}
        for item in host_rows:
            merged[item.event_id] = item
        for item in pg_rows:
            merged[item.event_id] = item
        events = sorted(
            merged.values(),
            key=lambda item: (
                item.created_at.replace(tzinfo=timezone.utc) if item.created_at and item.created_at.tzinfo is None
                else item.created_at or datetime.min.replace(tzinfo=timezone.utc),
                item.event_id,
            ),
            reverse=True,
        )[offset:offset + limit]
        license_keys = {event.license_key for event in events if hasattr(event, "license_key")}
        event_license_ids = {event.event_id: event.license_id for event in pg_rows}
        license_ids = {}
        if license_keys:
            rows = (await db.execute(
                select(SoftwareLicense.id, SoftwareLicense.license_key)
                .where(SoftwareLicense.license_key.in_(license_keys))
            )).all()
            license_ids = {key: license_id for license_id, key in rows}
    finally:
        if not pg_stream_closed:
            await pg_id_stream.close()

    return {
        "items": [
            {
                "event_id": event.event_id,
                "status": event.status,
                "license_id": (
                    event_license_ids.get(event.event_id)
                    or license_ids.get(getattr(event, "license_key", None))
                ),
                "transaction_id": event.transaction_id,
                "subscription_id": event.subscription_id,
                "paddle_customer_id": event.paddle_customer_id,
                "created_at": event.created_at.isoformat() if event.created_at else None,
                "updated_at": event.updated_at.isoformat() if event.updated_at else None,
            }
            for event in events
        ],
        "page": {
            "limit": limit, "offset": offset, "total": total,
            "has_more": offset + len(events) < total,
        },
    }

@app.post("/api/v1/admin/payment-events/{event_id}/reconcile")
async def admin_reconcile_payment(event_id: str, request: Request, response: Response,
                                  db: AsyncSession = Depends(get_async_db)):
    """Reconcile a recorded payment and safely backfill missing provider identifiers."""
    _require_admin_key(request)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    await _ensure_admin_tables(db)
    from sqlalchemy import select
    event = (await db.execute(select(PaymentWebhookEvent).where(
        PaymentWebhookEvent.event_id == event_id
    ))).scalar_one_or_none()
    if event is None:
        raise HTTPException(status_code=404, detail="Payment event not found.")
    if not event.transaction_id:
        raise HTTPException(status_code=409, detail="This event has no recorded Paddle transaction ID; automatic reconciliation is unavailable.")
    # Match the transaction-scoped lock used by webhook provisioning. A verified
    # reconciliation must not race first-purchase delivery or overwrite identifiers
    # while the same Paddle transaction is being processed.
    transaction_id = event.transaction_id
    subscription_id = event.subscription_id
    # Webhook processing acquires subscription before transaction locks. Keep
    # that same order here to avoid racing renewal/failure lifecycle events.
    if subscription_id:
        await _lock_paddle_webhook_resource(db, subscription_id)
    await _lock_paddle_webhook_resource(db, transaction_id, "transaction_id")
    event = (await db.execute(
        select(PaymentWebhookEvent)
        .where(PaymentWebhookEvent.event_id == event_id)
        .with_for_update()
    )).scalar_one_or_none()
    if event is None:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Payment event no longer exists.")
    if (
        not event.transaction_id
        or not hmac.compare_digest(event.transaction_id, transaction_id)
        or (event.subscription_id or None) != (subscription_id or None)
    ):
        await db.rollback()
        raise HTTPException(status_code=409, detail="The recorded transaction or subscription changed; reload the payment event before reconciling.")
    if not os.getenv("PADDLE_API_KEY", "").strip():
        raise HTTPException(status_code=503, detail="Paddle API is not configured.")
    try:
        response = await asyncio.to_thread(_paddle_api_request, f"/transactions/{transaction_id}")
        if not isinstance(response, dict):
            raise HTTPException(status_code=502, detail="Paddle returned an invalid transaction response.")
        data = response.get("data")
        if not isinstance(data, dict):
            raise HTTPException(status_code=502, detail="Paddle returned an invalid transaction payload.")
        provider_transaction_id = str(data.get("id") or "").strip()
        if not provider_transaction_id or not hmac.compare_digest(provider_transaction_id, event.transaction_id):
            raise HTTPException(status_code=502, detail="Paddle returned a transaction that does not match the recorded payment.")
        details = data.get("details", {})
        if details is None:
            details = {}
        if not isinstance(details, dict):
            raise HTTPException(status_code=502, detail="Paddle returned invalid transaction details.")
        totals = details.get("totals", {})
        if totals is None:
            totals = {}
        if not isinstance(totals, dict):
            raise HTTPException(status_code=502, detail="Paddle returned invalid transaction totals.")
        subscription_id = str(data.get("subscription_id") or "").strip()
        customer_id = str(data.get("customer_id") or "").strip()
        # Backfill only missing IDs from the authenticated Paddle API response.
        # Never overwrite an existing link or change license/payment entitlement here.
        backfilled = []
        if not event.subscription_id and re.fullmatch(r"sub_[A-Za-z0-9]+", subscription_id):
            event.subscription_id = subscription_id[:100]
            backfilled.append("subscription_id")
        if not event.paddle_customer_id and re.fullmatch(r"ctm_[A-Za-z0-9]+", customer_id):
            event.paddle_customer_id = customer_id[:100]
            backfilled.append("paddle_customer_id")
        result = {
            "event_id": event.event_id,
            "recorded_email_status": event.status,
            "recorded_transaction_id": event.transaction_id,
            "paddle_transaction_id": provider_transaction_id,
            "paddle_status": data.get("status"),
            "subscription_id": subscription_id or event.subscription_id,
            "currency_code": data.get("currency_code"),
            "total_minor_units": totals.get("total"),
            "customer_id": customer_id or event.paddle_customer_id,
            "backfilled_identifiers": backfilled,
            "entitlement_changed": False,
        }
        await _write_admin_log(db, "payment.reconciled", "payment_event", event.event_id, {
            "transaction_id": event.transaction_id, "paddle_status": str(data.get("status") or "")[:40],
            "backfilled_identifiers": backfilled})
        await db.commit()
        await _sync_billing_event_to_hostinger(db, event.event_id)
        return result
    except HTTPException:
        raise
    except Exception as exc:
        await db.rollback()
        logger.error("Admin payment reconciliation failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Paddle transaction reconciliation failed; verify the API configuration.") from exc


@app.post("/api/v1/admin/payment-events/{event_id}/retry-email")
async def admin_retry_license_email(event_id: str, request: Request,
                                    db: AsyncSession = Depends(get_async_db)):
    """Manually retry a failed license email for an already-recorded payment event."""
    _require_admin_key(request)
    await _ensure_admin_tables(db)
    from sqlalchemy import select

    now = datetime.now(timezone.utc)
    event = (await db.execute(
        select(PaymentWebhookEvent)
        .where(PaymentWebhookEvent.event_id == event_id)
        .with_for_update()
    )).scalar_one_or_none()
    if event is None:
        raise HTTPException(status_code=404, detail="Payment event not found.")
    if event.status == "delivered":
        return {"status": "already_delivered", "event_id": event.event_id}
    # Only provisioning events that explicitly require license-email delivery are
    # retryable. Payment failures, cancellations, and renewal records can reference
    # the same license but must never trigger a fresh credential email.
    if event.status not in {"email_pending", "email_sending"}:
        raise HTTPException(
            status_code=409,
            detail="This payment event is not awaiting license email delivery.",
        )
    recipient = str(event.recipient_email or "").strip()
    if len(recipient) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", recipient):
        raise HTTPException(
            status_code=409,
            detail="This payment event has no valid recipient email for delivery.",
        )
    if event.status == "email_sending":
        updated_at = event.updated_at
        if updated_at is not None:
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            if (now - updated_at).total_seconds() < 600:
                raise HTTPException(status_code=409, detail="A license email delivery attempt is already in progress.")
        # Recover a stale in-progress marker left by a timed-out server process.
    if not event.license_id:
        raise HTTPException(status_code=409, detail="This payment event has no linked license to deliver.")
    license_obj = (await db.execute(
        select(SoftwareLicense).where(SoftwareLicense.id == event.license_id)
    )).scalar_one_or_none()
    if license_obj is None:
        raise HTTPException(status_code=409, detail="The license linked to this payment event is unavailable.")

    event.recipient_email = recipient
    event.status = "email_sending"
    event.updated_at = now
    await db.commit()
    await _sync_billing_event_to_hostinger(db, event.event_id)
    try:
        await asyncio.to_thread(
            _send_license_email, recipient, license_obj.license_key,
            license_obj.tier, license_obj.max_monthly_audits,
        )
    except Exception as exc:
        event.status = "email_pending"
        event.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await _sync_billing_event_to_hostinger(db, event.event_id)
        logger.error("Admin license email retry failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="License email retry failed; the event remains pending.") from exc

    event.status = "delivered"
    event.updated_at = datetime.now(timezone.utc)
    await _write_admin_log(
        db, "payment.license_email_retried", "payment_event", event.event_id,
        {"license_id": event.license_id, "delivery_status": "delivered"},
    )
    await db.commit()
    await _sync_billing_event_to_hostinger(db, event.event_id)
    return {"status": "delivered", "event_id": event.event_id}


@app.get("/api/v1/admin/operations")
async def admin_operations(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Private operational diagnostics without exposing environment values or customer secrets."""
    _require_admin_key(request)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    await _ensure_admin_tables(db)
    from sqlalchemy import select, func as sql_func, or_
    now = datetime.now(timezone.utc)
    expiry_horizon = now + timedelta(days=7)
    # Read-only account lifecycle and entitlement diagnostics; never mutate access here.
    license_counts = {
        "total_licenses": int((await db.execute(select(sql_func.count(SoftwareLicense.id)))).scalar_one() or 0),
        "inactive_licenses": int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.is_active.is_(False)))).scalar_one() or 0),
        "expired_licenses": int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.expires_at.is_not(None), SoftwareLicense.expires_at <= now))).scalar_one() or 0),
        "expiring_within_7_days": int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.is_active.is_(True), SoftwareLicense.expires_at > now, SoftwareLicense.expires_at <= expiry_horizon))).scalar_one() or 0),
        "licenses_without_expiry": int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.expires_at.is_(None)))).scalar_one() or 0),
        "zero_or_negative_quota_licenses": int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.max_monthly_audits <= 0))).scalar_one() or 0),
        "active_but_expired_licenses": int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.is_active.is_(True), SoftwareLicense.expires_at.is_not(None), SoftwareLicense.expires_at <= now))).scalar_one() or 0),
        "active_without_expiry": int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.is_active.is_(True), SoftwareLicense.expires_at.is_(None)))).scalar_one() or 0),
        "inactive_with_future_expiry": int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.is_active.is_(False), SoftwareLicense.expires_at > now))).scalar_one() or 0),
        "licenses_missing_tier": int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(or_(SoftwareLicense.tier.is_(None), SoftwareLicense.tier == "")))).scalar_one() or 0),
    }
    lifecycle_rows = (await db.execute(
        select(SoftwareLicense).where(or_(
            SoftwareLicense.expires_at <= expiry_horizon,
            SoftwareLicense.expires_at.is_(None),
            SoftwareLicense.is_active.is_(False),
            SoftwareLicense.max_monthly_audits <= 0,
            SoftwareLicense.tier.is_(None),
            SoftwareLicense.tier == "",
        )).order_by(SoftwareLicense.expires_at.asc().nulls_last(), SoftwareLicense.id.asc()).limit(100)
    )).scalars().all()
    license_attention = []
    for license_row in lifecycle_rows:
        expiry = license_row.expires_at
        if expiry and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        flags = []
        if not license_row.is_active:
            flags.append("inactive")
        if expiry and expiry <= now:
            flags.append("expired")
        elif expiry and expiry <= expiry_horizon:
            flags.append("expiring_within_7_days")
        if expiry is None:
            flags.append("no_expiry")
        if int(license_row.max_monthly_audits or 0) <= 0:
            flags.append("invalid_monthly_quota")
        if not str(license_row.tier or "").strip():
            flags.append("missing_tier")
        if not license_row.is_active and expiry and expiry > now:
            flags.append("inactive_with_future_expiry")
        if license_row.is_active and expiry is None:
            flags.append("active_without_expiry")
        if license_row.is_active and expiry and expiry <= now:
            flags.append("active_but_expired")
        license_attention.append({
            "license_id": license_row.id, "client_name": license_row.client_name,
            "tier": license_row.tier, "is_active": bool(license_row.is_active),
            "expires_at": license_row.expires_at.isoformat() if license_row.expires_at else None,
            "max_monthly_audits": license_row.max_monthly_audits, "flags": flags,
        })
    # Probe both database responsibilities independently; never expose connection details.
    try:
        await db.execute(text("SELECT 1"))
        database_status = "healthy"
    except Exception as exc:
        logger.error("Licensing database diagnostic failed (error_type=%s)", type(exc).__name__)
        database_status = "unavailable"
    try:
        await operational_db.execute(text("SELECT 1"))
        operational_database_status = "healthy"
    except Exception as exc:
        logger.error("Operational database diagnostic failed (error_type=%s)", type(exc).__name__)
        operational_database_status = "unavailable"

    # Keep delivery recovery metrics separate from ordinary subscription lifecycle
    # events; a payment failure or cancellation is not a pending license email.
    email_recovery_statuses = ("email_pending", "email_sending")
    pending_email = int((await operational_db.execute(
        select(sql_func.count(CustomerBillingEvent.event_id)).where(
            CustomerBillingEvent.status.in_(email_recovery_statuses)
        )
    )).scalar_one() or 0)
    payment_events = (await operational_db.execute(
        select(CustomerBillingEvent)
        .where(CustomerBillingEvent.status.in_(email_recovery_statuses))
        .order_by(CustomerBillingEvent.updated_at.asc()).limit(50)
    )).scalars().all()
    billing_attention_statuses = ("payment_failed", "subscription_past_due", "subscription_updated_past_due", "subscription_canceled", "subscription_update_unrecognized_status")
    billing_attention_counts = {}
    for lifecycle_status in billing_attention_statuses:
        billing_attention_counts[lifecycle_status] = int((await operational_db.execute(
            select(sql_func.count(CustomerBillingEvent.event_id)).where(
                CustomerBillingEvent.status == lifecycle_status
            )
        )).scalar_one() or 0)
    billing_attention_events = (await operational_db.execute(
        select(CustomerBillingEvent)
        .where(CustomerBillingEvent.status.in_(billing_attention_statuses))
        .order_by(CustomerBillingEvent.updated_at.desc(), CustomerBillingEvent.event_id.desc())
        .limit(50)
    )).scalars().all()
    billing_attention_events = await _filter_recovered_billing_attention_events(
        billing_attention_events, db, operational_db
    )
    # The billing mirror outbox lives in canonical PostgreSQL, not Hostinger.
    # Expose its delivery backlog separately from customer-visible billing events.
    billing_mirror_pending_count = int((await db.execute(
        select(sql_func.count(BillingMirrorSyncOutbox.event_id)).where(
            BillingMirrorSyncOutbox.status == "pending"
        )
    )).scalar_one() or 0)
    billing_mirror_due_count = int((await db.execute(
        select(sql_func.count(BillingMirrorSyncOutbox.event_id)).where(
            BillingMirrorSyncOutbox.status == "pending",
            BillingMirrorSyncOutbox.next_attempt_at <= now,
        )
    )).scalar_one() or 0)
    billing_mirror_rows = (await db.execute(
        select(BillingMirrorSyncOutbox)
        .where(BillingMirrorSyncOutbox.status == "pending")
        .order_by(BillingMirrorSyncOutbox.next_attempt_at.asc(), BillingMirrorSyncOutbox.created_at.asc())
        .limit(50)
    )).scalars().all()
    stale_email_sending_count = int((await operational_db.execute(
        select(sql_func.count(CustomerBillingEvent.event_id)).where(
            CustomerBillingEvent.status == "email_sending",
            CustomerBillingEvent.updated_at <= now - timedelta(minutes=10),
        )
    )).scalar_one() or 0)
    billing_license_keys = {item.license_key for item in [*payment_events, *billing_attention_events]}
    billing_license_ids = {}
    if billing_license_keys:
        billing_license_ids = {
            key: license_id for license_id, key in (await db.execute(
                select(SoftwareLicense.id, SoftwareLicense.license_key)
                .where(SoftwareLicense.license_key.in_(billing_license_keys))
            )).all()
        }
    expired_reservation_count = (await db.execute(select(sql_func.count(AuditQuotaReservation.id)).where(
        AuditQuotaReservation.expires_at <= now
    ))).scalar_one()
    expired_reservations = (await db.execute(
        select(AuditQuotaReservation).where(AuditQuotaReservation.expires_at <= now)
        .order_by(AuditQuotaReservation.expires_at.asc()).limit(100)
    )).scalars().all()
    active_reservations = (await db.execute(select(sql_func.count(AuditQuotaReservation.id)).where(
        AuditQuotaReservation.expires_at > now
    ))).scalar_one()
    recent_failures = (await operational_db.execute(
        select(OperationalDiagnosticEvent)
        .where(OperationalDiagnosticEvent.created_at >= now - timedelta(hours=24))
        .order_by(OperationalDiagnosticEvent.created_at.desc(), OperationalDiagnosticEvent.id.desc())
        .limit(100)
    )).scalars().all()
    failures_24h = int((await operational_db.execute(
        select(sql_func.count(OperationalDiagnosticEvent.id)).where(
            OperationalDiagnosticEvent.created_at >= now - timedelta(hours=24)
        )
    )).scalar_one() or 0)
    diagnostic_license_keys = {
        row.license_key for row in recent_failures if row.license_key
    }
    diagnostic_license_ids = {}
    if diagnostic_license_keys:
        diagnostic_license_ids = {
            key: license_id for license_id, key in (await db.execute(
                select(SoftwareLicense.id, SoftwareLicense.license_key)
                .where(SoftwareLicense.license_key.in_(diagnostic_license_keys))
            )).all()
        }
    smtp_status = _smtp_configuration_status()
    return {
        "generated_at": now.isoformat(),
        "health": {
            "database": database_status,
            "operational_database": operational_database_status,
            "paddle_api_key_configured": bool(os.getenv("PADDLE_API_KEY", "").strip()),
            "paddle_client_token_configured": bool(os.getenv("PADDLE_CLIENT_TOKEN", "").strip()),
            "paddle_webhook_secret_configured": bool(os.getenv("PADDLE_WEBHOOK_SECRET", "").strip()),
            "paddle_checkout_url_configured": bool(os.getenv("PADDLE_CHECKOUT_URL", "").strip()),
            "paddle_environment_valid": os.getenv("PADDLE_ENVIRONMENT", "sandbox").strip().lower() in {"sandbox", "production"},
            "smtp_configured": smtp_status["configured"],
            "smtp_configuration_issues": smtp_status["issues"],
            "admin_key_configured": len(os.getenv("ADMIN_API_KEY", "").strip().encode("utf-8")) >= 32,
            "account_auth_secret_configured": len(os.getenv("ACCOUNT_AUTH_SECRET", "").strip().encode("utf-8")) >= 32,
            "browser_audit_service_configured": browser_audit_configured(),
            "hostinger_storage_configured": storage_configured(),
            "hostinger_storage_configuration_valid": storage_configuration_valid(),
            "cron_secret_configured": len(os.getenv("CRON_SECRET", "").strip().encode("utf-8")) >= 32,
            "scan_worker_url_configured": bool(os.getenv("SCAN_WORKER_URL", "").strip()),
            "scan_worker_alternate_token_configured": len(os.getenv("SCAN_WORKER_TOKEN", "").strip().encode("utf-8")) >= 32,
            "public_app_url_configured": bool(os.getenv("PUBLIC_APP_URL", "").strip()),
            "contact_form_configured": (
                len(os.getenv("EAA_CONTACT_FORM_SECRET", "").strip().encode("utf-8")) >= 32
                and bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", os.getenv("EAA_CONTACT_TO_EMAIL", "").strip()))
            ),
        },
        "counts": {
            "pending_payment_email_events": int(pending_email or 0),
            "stale_payment_email_attempts": stale_email_sending_count,
            "billing_attention_events": sum(billing_attention_counts.values()),
            "payment_failed_events": billing_attention_counts["payment_failed"],
            "subscription_past_due_events": billing_attention_counts["subscription_past_due"],
            "subscription_updated_past_due_events": billing_attention_counts["subscription_updated_past_due"],
            "subscription_canceled_events": billing_attention_counts["subscription_canceled"],
            "subscription_unrecognized_status_events": billing_attention_counts["subscription_update_unrecognized_status"],
            "billing_mirror_pending_events": billing_mirror_pending_count,
            "billing_mirror_due_events": billing_mirror_due_count,
            "billing_mirror_waiting_retry_events": max(0, billing_mirror_pending_count - billing_mirror_due_count),
            "expired_quota_reservations": int(expired_reservation_count or 0),
            "active_quota_reservations": int(active_reservations or 0),
            "audit_and_operation_failures_24h": int(failures_24h or 0),
            **license_counts,
        },
        "license_attention": license_attention,
        "recent_failures": [{
            "id": row.id, "event_type": row.event_type,
            "license_id": diagnostic_license_ids.get(row.license_key),
            "domain": row.domain, "error_type": row.error_type,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        } for row in recent_failures],
        "pending_payment_events": [{
            "event_id": item.event_id,
            "transaction_id": item.transaction_id,
            "subscription_id": item.subscription_id,
            "status": item.status,
            "license_id": billing_license_ids.get(item.license_key),
            "recipient_email": item.recipient_email,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
        } for item in payment_events],
        "billing_attention_events": [{
            "event_id": item.event_id,
            "transaction_id": item.transaction_id,
            "subscription_id": item.subscription_id,
            "status": item.status,
            "license_id": billing_license_ids.get(item.license_key),
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
        } for item in billing_attention_events],
        "billing_mirror_sync_events": [{
            "event_id": item.event_id,
            "attempts": item.attempts,
            "next_attempt_at": item.next_attempt_at.isoformat() if item.next_attempt_at else None,
            "last_error": item.last_error,
            "created_at": item.created_at.isoformat() if item.created_at else None,
        } for item in billing_mirror_rows],
        "expired_reservations": [{
            "id": item.id,
            "license_id": item.license_id,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "expires_at": item.expires_at.isoformat() if item.expires_at else None,
        } for item in expired_reservations],
    }


@app.get("/api/v1/admin/overview")
async def admin_overview(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000000),
    search: str = Query(default="", max_length=100),
    client_status: str = Query(default="all", pattern="^(all|active|inactive|expired|expiring_7d|expiring_30d|no_expiry)$"),
    tier_filter: str = Query(default="", max_length=50),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return global platform metrics plus a bounded, searchable and filterable client page."""
    _require_admin_key(request)
    from sqlalchemy import select, func as sql_func, or_, cast, String, text, table, column, union
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    normalized_search = search.strip()
    client_filter = None
    search_identity_table_created = False
    if normalized_search:
        literal_search = normalized_search.replace("%", "").replace("_", "")
        pattern = f"%{literal_search}%"
        identity_table = table(
            "admin_overview_search_license_keys",
            column("license_key", String(100)),
        )
        await db.execute(text(
            "CREATE TEMP TABLE admin_overview_search_license_keys "
            "(license_key VARCHAR(100) PRIMARY KEY) ON COMMIT DROP"
        ))
        search_identity_table_created = True
        identity_stream = None
        try:
            operational_identity_query = select(
                CustomerBillingEvent.license_key
            ).where(
                sql_func.lower(CustomerBillingEvent.recipient_email).ilike(pattern.lower()),
                CustomerBillingEvent.license_key.is_not(None),
            ).distinct().order_by(CustomerBillingEvent.license_key.asc())
            identity_stream = await operational_db.stream(operational_identity_query)
            identity_values = identity_stream.scalars()
            while True:
                identity_batch = await identity_values.fetchmany(500)
                if not identity_batch:
                    break
                await db.execute(
                    text(
                        "INSERT INTO admin_overview_search_license_keys (license_key) "
                        "VALUES (:license_key) ON CONFLICT (license_key) DO NOTHING"
                    ),
                    [{"license_key": key} for key in identity_batch],
                )
            matching_license_ids = union(
                select(SoftwareLicense.id.label("license_id")).join(
                    identity_table, identity_table.c.license_key == SoftwareLicense.license_key
                ),
                select(PaymentWebhookEvent.license_id.label("license_id")).where(
                    sql_func.lower(PaymentWebhookEvent.recipient_email).ilike(pattern.lower()),
                    PaymentWebhookEvent.license_id.is_not(None),
                ),
            ).subquery("admin_overview_matching_license_ids")
            client_filter = or_(
                SoftwareLicense.client_name.ilike(pattern),
                SoftwareLicense.tier.ilike(pattern),
                cast(SoftwareLicense.id, String).ilike(pattern),
                SoftwareLicense.id.in_(select(matching_license_ids.c.license_id)),
            )
        except Exception:
            await db.rollback()
            raise
        finally:
            if identity_stream is not None:
                await identity_stream.close()
    count_query = select(sql_func.count(SoftwareLicense.id))
    filtered_query = select(SoftwareLicense)
    filters = []
    if client_filter is not None:
        filters.append(client_filter)
    normalized_tier = tier_filter.strip().lower()
    if normalized_tier:
        # The operator UI describes this as an exact tier filter; do not let
        # percent/underscore input broaden the query through SQL wildcard rules.
        filters.append(sql_func.lower(SoftwareLicense.tier) == normalized_tier)
    # Expiry takes precedence over the active flag: an expired but still-enabled
    # record must not be shown as active in the operator's recovery workflow.
    if client_status == "active":
        filters.append(SoftwareLicense.is_active.is_(True))
        filters.append((SoftwareLicense.expires_at.is_(None)) | (SoftwareLicense.expires_at >= now))
    elif client_status == "inactive":
        filters.append(SoftwareLicense.is_active.is_(False))
        filters.append((SoftwareLicense.expires_at.is_(None)) | (SoftwareLicense.expires_at >= now))
    elif client_status == "expired":
        filters.append(SoftwareLicense.expires_at.is_not(None))
        filters.append(SoftwareLicense.expires_at < now)
    elif client_status == "expiring_7d":
        filters.extend([SoftwareLicense.is_active.is_(True), SoftwareLicense.expires_at > now, SoftwareLicense.expires_at <= now + timedelta(days=7)])
    elif client_status == "expiring_30d":
        filters.extend([SoftwareLicense.is_active.is_(True), SoftwareLicense.expires_at > now, SoftwareLicense.expires_at <= now + timedelta(days=30)])
    elif client_status == "no_expiry":
        filters.append(SoftwareLicense.expires_at.is_(None))
    if filters:
        count_query = count_query.where(*filters)
        filtered_query = filtered_query.where(*filters)
    filtered_total = int((await db.execute(count_query)).scalar_one() or 0)
    licenses = (await db.execute(
        filtered_query.order_by(SoftwareLicense.created_at.desc(), SoftwareLicense.id.desc())
        .offset(offset).limit(limit)
    )).scalars().all()
    if search_identity_table_created:
        # The temporary search identity table is no longer needed after the
        # filtered count and visible license page have been materialized.
        await db.commit()
    total_clients = int((await db.execute(select(sql_func.count(SoftwareLicense.id)))).scalar_one() or 0)
    active_clients = int((await db.execute(
        select(sql_func.count(SoftwareLicense.id)).where(
            SoftwareLicense.is_active.is_(True),
            (SoftwareLicense.expires_at.is_(None)) | (SoftwareLicense.expires_at >= now),
        )
    )).scalar_one() or 0)
    expired_clients = int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.expires_at.is_not(None), SoftwareLicense.expires_at < now))).scalar_one() or 0)
    expiring_7d_clients = int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.is_active.is_(True), SoftwareLicense.expires_at > now, SoftwareLicense.expires_at <= now + timedelta(days=7)))).scalar_one() or 0)
    expiring_30d_clients = int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.is_active.is_(True), SoftwareLicense.expires_at > now, SoftwareLicense.expires_at <= now + timedelta(days=30)))).scalar_one() or 0)
    no_expiry_clients = int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.expires_at.is_(None)))).scalar_one() or 0)
    inactive_flag_clients = int((await db.execute(select(sql_func.count(SoftwareLicense.id)).where(SoftwareLicense.is_active.is_(False)))).scalar_one() or 0)
    total_leads = (await db.execute(select(sql_func.count(AuditLead.id)))).scalar_one()
    total_reports = (await db.execute(select(sql_func.count(AuditReport.id)))).scalar_one()
    total_reservations = (await db.execute(select(sql_func.count(AuditQuotaReservation.id)).where(
        AuditQuotaReservation.expires_at > now
    ))).scalar_one()
    total_webhooks = int((await operational_db.execute(
        select(sql_func.count(CustomerBillingEvent.event_id))
    )).scalar_one() or 0)
    if total_webhooks == 0:
        total_webhooks = int((await db.execute(
            select(sql_func.count(PaymentWebhookEvent.event_id))
        )).scalar_one() or 0)
    monthly_leads = (await db.execute(select(sql_func.count(AuditLead.id)).where(
        AuditLead.created_at >= month_start
    ))).scalar_one()
    # Aggregate only the visible page's per-license metrics. Global summary
    # counters above remain global SQL counts, while these grouped result sets
    # stay bounded by the current page instead of growing with every tenant.
    visible_license_ids = [item.id for item in licenses]
    monthly_rows = []
    audit_rows = []
    report_rows = []
    reservation_rows = []
    if visible_license_ids:
        monthly_rows = (await db.execute(
            select(AuditLead.license_id, sql_func.count(AuditLead.id))
            .where(
                AuditLead.license_id.in_(visible_license_ids),
                AuditLead.created_at >= month_start,
            )
            .group_by(AuditLead.license_id)
        )).all()
        audit_rows = (await db.execute(
            select(AuditLead.license_id, sql_func.count(AuditLead.id), sql_func.max(AuditLead.created_at))
            .where(AuditLead.license_id.in_(visible_license_ids))
            .group_by(AuditLead.license_id)
        )).all()
        report_rows = (await db.execute(
            select(AuditReport.license_id, sql_func.count(AuditReport.id))
            .where(AuditReport.license_id.in_(visible_license_ids))
            .group_by(AuditReport.license_id)
        )).all()
        reservation_rows = (await db.execute(
            select(AuditQuotaReservation.license_id, sql_func.count(AuditQuotaReservation.id))
            .where(
                AuditQuotaReservation.license_id.in_(visible_license_ids),
                AuditQuotaReservation.expires_at > now,
            )
            .group_by(AuditQuotaReservation.license_id)
        )).all()
    monthly_by_license = {row[0]: int(row[1] or 0) for row in monthly_rows}
    audits_by_license = {row[0]: (int(row[1] or 0), row[2]) for row in audit_rows}
    reports_by_license = {row[0]: int(row[1] or 0) for row in report_rows}
    reservations_by_license = {row[0]: int(row[1] or 0) for row in reservation_rows}

    # Fetch the most recently verified checkout email per visible license in one
    # bounded query. This field is only returned by the admin-key-protected overview.
    contact_email_by_license = {}
    if licenses:
        visible_license_keys = [item.license_key for item in licenses]
        ranked_contact_rows = select(
            CustomerBillingEvent.license_key.label("license_key"),
            CustomerBillingEvent.recipient_email.label("recipient_email"),
            sql_func.row_number().over(
                partition_by=CustomerBillingEvent.license_key,
                order_by=(
                    CustomerBillingEvent.updated_at.desc(),
                    CustomerBillingEvent.created_at.desc(),
                    CustomerBillingEvent.event_id.desc(),
                ),
            ).label("contact_rank"),
        ).where(
            CustomerBillingEvent.license_key.in_(visible_license_keys)
        ).subquery("ranked_customer_contacts")
        contact_email_rows = (await operational_db.execute(
            select(
                ranked_contact_rows.c.license_key,
                ranked_contact_rows.c.recipient_email,
            ).where(ranked_contact_rows.c.contact_rank == 1)
        )).all()
        license_id_by_key = {item.license_key: item.id for item in licenses}
        for license_key, recipient_email in contact_email_rows:
            license_id = license_id_by_key.get(license_key)
            if license_id is not None:
                contact_email_by_license.setdefault(license_id, recipient_email)
        missing_contact_ids = [item.id for item in licenses if item.id not in contact_email_by_license]
        if missing_contact_ids:
            ranked_legacy_contacts = select(
                PaymentWebhookEvent.license_id.label("license_id"),
                PaymentWebhookEvent.recipient_email.label("recipient_email"),
                sql_func.row_number().over(
                    partition_by=PaymentWebhookEvent.license_id,
                    order_by=(
                        PaymentWebhookEvent.updated_at.desc(),
                        PaymentWebhookEvent.created_at.desc(),
                        PaymentWebhookEvent.event_id.desc(),
                    ),
                ).label("contact_rank"),
            ).where(
                PaymentWebhookEvent.license_id.in_(missing_contact_ids)
            ).subquery("ranked_legacy_contacts")
            legacy_contacts = (await db.execute(
                select(
                    ranked_legacy_contacts.c.license_id,
                    ranked_legacy_contacts.c.recipient_email,
                ).where(ranked_legacy_contacts.c.contact_rank == 1)
            )).all()
            for license_id, recipient_email in legacy_contacts:
                contact_email_by_license.setdefault(license_id, recipient_email)

    client_rows = []
    for item in licenses:
        used_month = monthly_by_license.get(item.id, 0)
        total_audits, latest_audit = audits_by_license.get(item.id, (0, None))
        report_count = reports_by_license.get(item.id, 0)
        active_runs = reservations_by_license.get(item.id, 0)
        client_rows.append({
            "id": item.id, "client_name": item.client_name, "tier": item.tier,
            "contact_email": contact_email_by_license.get(item.id),
            "is_active": bool(item.is_active),
            "expired": bool(item.expires_at and (item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at.tzinfo is None else item.expires_at) < now),
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "expires_at": item.expires_at.isoformat() if item.expires_at else None,
            "expires_in_days": max(0, int((((item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at.tzinfo is None else item.expires_at) - now).total_seconds()) // 86400)) if item.expires_at and (item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at.tzinfo is None else item.expires_at) >= now else None,
            "expiry_attention": "expired" if item.expires_at and (item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at.tzinfo is None else item.expires_at) < now else ("expiring_7d" if item.expires_at and (item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at.tzinfo is None else item.expires_at) <= now + timedelta(days=7) else ("expiring_30d" if item.expires_at and (item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at.tzinfo is None else item.expires_at) <= now + timedelta(days=30) else ("no_expiry" if item.expires_at is None else "ok"))),
            "monthly_limit": int(item.max_monthly_audits or 0),
            "monthly_used": used_month,
            "monthly_remaining": max(0, int(item.max_monthly_audits or 0) - used_month),
            "usage_percent": round(100 * used_month / int(item.max_monthly_audits), 1) if item.max_monthly_audits else 0,
            "total_audits": total_audits,
            "reports_saved": report_count,
            "active_audit_reservations": active_runs,
            "last_audit_at": latest_audit.isoformat() if latest_audit else None,
        })
    return {
        "generated_at": now.isoformat(), "month_start": month_start.isoformat(),
        "summary": {
            "clients_total": total_clients, "clients_active": active_clients,
            "clients_inactive_or_expired": total_clients - active_clients,
            "clients_expired": expired_clients,
            "clients_expiring_7_days": expiring_7d_clients,
            "clients_expiring_30_days": expiring_30d_clients,
            "clients_without_expiry": no_expiry_clients,
            "clients_inactive_flag": inactive_flag_clients,
            "audits_this_month": int(monthly_leads or 0), "audits_all_time": int(total_leads or 0),
            "reports_saved": int(total_reports or 0), "active_audit_reservations": int(total_reservations or 0),
            "payment_webhook_events": int(total_webhooks or 0),
        },
        "clients": client_rows,
        "client_page": {"limit": limit, "offset": offset, "total": filtered_total, "search": normalized_search, "status": client_status, "tier": normalized_tier, "has_more": offset + len(client_rows) < filtered_total},
    }


@app.get("/api/v1/admin/reports/{report_id}/pdf", response_class=Response)
async def admin_download_audit_report(report_id: int, request: Request,
                                      db: AsyncSession = Depends(get_async_db),
                                      operational_db: AsyncSession = Depends(get_hostinger_db)):
    """Allow authenticated operators to retrieve a saved customer report for support."""
    _require_admin_key(request)
    from sqlalchemy import select
    report = (await db.execute(select(AuditReport).where(AuditReport.id == report_id))).scalar_one_or_none()
    if report is None:
        raise HTTPException(status_code=404, detail="Audit report not found.")
    owner = await db.get(SoftwareLicense, report.license_id)
    report_file = None
    if owner is not None:
        report_file = (await operational_db.execute(select(CustomerReportFile).where(
            CustomerReportFile.report_id == report.id,
            CustomerReportFile.license_key == owner.license_key,
        ))).scalar_one_or_none()
    retention_days = await _get_report_retention_days(operational_db)
    pdf_bytes = await _read_customer_report_file(report_file) if report_file else await _read_report_pdf(report, retention_days)
    safe_hostname = re.sub(r"[^a-zA-Z0-9.-]", "-", report.domain)[:180] or "website"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="ecommerce-audit-{safe_hostname}-{report.id}.pdf"',
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/v1/internal/report-retention/cleanup", include_in_schema=False)
async def cleanup_expired_report_pdfs(
    request: Request,
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Daily scheduler endpoint; removes expired PDF objects but preserves report metadata."""
    cron_secret = os.getenv("CRON_SECRET", "").strip()
    if len(cron_secret.encode("utf-8")) < 32:
        logger.error("Scheduled cleanup is unavailable because CRON_SECRET is missing or too short.")
        raise HTTPException(status_code=503, detail="Scheduled cleanup is not configured.")
    authorization = request.headers.get("authorization", "")
    expected_authorization = f"Bearer {cron_secret}"
    if not hmac.compare_digest(authorization, expected_authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")

    retention_days = await _get_report_retention_days(operational_db)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=retention_days)
    # Claims expire after ten minutes. At most three rows per queue are claimed,
    # then all storage deletes run concurrently (nine bounded requests maximum).
    retry_after = now - timedelta(minutes=10)
    cleanup_batch_size = 3
    from sqlalchemy import case, or_, select

    hostinger_rows = (await operational_db.execute(
        select(CustomerReportFile)
        .where(
            CustomerReportFile.expires_at.is_not(None),
            CustomerReportFile.expires_at <= now,
            CustomerReportFile.deleted_at.is_(None),
            or_(
                CustomerReportFile.cleanup_last_attempt_at.is_(None),
                CustomerReportFile.cleanup_last_attempt_at <= retry_after,
            ),
        )
        .order_by(
            case((CustomerReportFile.cleanup_last_attempt_at.is_(None), 0), else_=1),
            CustomerReportFile.cleanup_last_attempt_at.asc(),
            CustomerReportFile.expires_at.asc(),
            CustomerReportFile.id.asc(),
        )
        .limit(cleanup_batch_size)
        .with_for_update(skip_locked=True)
    )).scalars().all()
    for report_file in hostinger_rows:
        report_file.cleanup_attempts = int(report_file.cleanup_attempts or 0) + 1
        report_file.cleanup_last_attempt_at = now
    # Persist the claim before network I/O; never hold row locks across HTTP.
    await operational_db.commit()

    logo_cleanup_rows = (await operational_db.execute(
        select(CustomerBrandingLogoCleanup)
        .where(
            or_(
                CustomerBrandingLogoCleanup.last_attempt_at.is_(None),
                CustomerBrandingLogoCleanup.last_attempt_at <= retry_after,
            )
        )
        .order_by(
            case((CustomerBrandingLogoCleanup.last_attempt_at.is_(None), 0), else_=1),
            CustomerBrandingLogoCleanup.last_attempt_at.asc(),
            CustomerBrandingLogoCleanup.created_at.asc(),
            CustomerBrandingLogoCleanup.id.asc(),
        )
        .limit(cleanup_batch_size)
        .with_for_update(skip_locked=True)
    )).scalars().all()
    for cleanup in logo_cleanup_rows:
        cleanup.attempts = int(cleanup.attempts or 0) + 1
        cleanup.last_attempt_at = now
    await operational_db.commit()

    evidence_cleanup = await cleanup_expired_scan_evidence(
        operational_db,
        now=now,
        retry_after=retry_after,
        batch_size=cleanup_batch_size,
    )

    legacy_rows = (await db.execute(
        select(AuditReport)
        .where(
            AuditReport.created_at <= cutoff,
            AuditReport.pdf_deleted_at.is_(None),
            or_(
                AuditReport.pdf_cleanup_last_attempt_at.is_(None),
                AuditReport.pdf_cleanup_last_attempt_at <= retry_after,
            ),
            or_(
                AuditReport.storage_key.is_not(None),
                AuditReport.pdf_bytes.is_not(None),
            ),
        )
        .order_by(
            case((AuditReport.pdf_cleanup_last_attempt_at.is_(None), 0), else_=1),
            AuditReport.pdf_cleanup_last_attempt_at.asc(),
            AuditReport.created_at.asc(),
            AuditReport.id.asc(),
        )
        .limit(cleanup_batch_size)
        .with_for_update(skip_locked=True)
    )).scalars().all()
    for report in legacy_rows:
        report.pdf_cleanup_attempts = int(report.pdf_cleanup_attempts or 0) + 1
        report.pdf_cleanup_last_attempt_at = now
    await db.commit()

    # The remote delete is idempotent (already-absent objects return success).
    # Concurrent bounded calls keep the cron request below a long serial timeout
    # while durable claims prevent ordinary overlapping workers from duplicating work.
    cleanup_items = (
        [("report", row, row.storage_key) for row in hostinger_rows]
        + [("logo", row, row.storage_key) for row in logo_cleanup_rows]
        + [("legacy", row, row.storage_key) for row in legacy_rows]
    )
    delete_results = await asyncio.gather(
        *(
            asyncio.to_thread(delete_file, storage_key) if storage_key else asyncio.sleep(0)
            for _, _, storage_key in cleanup_items
        ),
        return_exceptions=True,
    )

    hostinger_deleted = hostinger_failed = 0
    logo_deleted = logo_failed = 0
    deleted = failed = 0
    for (kind, row, _), result in zip(cleanup_items, delete_results):
        if isinstance(result, BaseException):
            if kind == "report":
                hostinger_failed += 1
            elif kind == "logo":
                logo_failed += 1
                row.last_error = type(result).__name__[:120]
            else:
                failed += 1
            logger.error(
                "Expired %s storage deletion failed (error_type=%s)",
                kind,
                type(result).__name__,
            )
            continue

        if kind == "report":
            row.deleted_at = now
            hostinger_deleted += 1
        elif kind == "logo":
            await operational_db.delete(row)
            logo_deleted += 1
        else:
            # Legacy PostgreSQL-only PDFs are purged after retention; unexpired
            # binaries are handled by the separately verified backfill.
            row.storage_key = None
            row.pdf_bytes = None
            row.pdf_deleted_at = now
            deleted += 1

    await operational_db.commit()
    await db.commit()
    return {
        "status": "completed",
        "retention_days": retention_days,
        "processed": len(hostinger_rows) + len(logo_cleanup_rows) + evidence_cleanup["processed"] + len(legacy_rows),
        "deleted": hostinger_deleted + logo_deleted + evidence_cleanup["deleted"] + deleted,
        "failed": hostinger_failed + logo_failed + evidence_cleanup["failed"] + failed,
        "scan_evidence_cleanup": evidence_cleanup,
        "logo_cleanup": {
            "processed": len(logo_cleanup_rows),
            "deleted": logo_deleted,
            "failed": logo_failed,
        },
        "has_more": (
            len(hostinger_rows) == cleanup_batch_size
            or len(logo_cleanup_rows) == cleanup_batch_size
            or evidence_cleanup["processed"] == cleanup_batch_size
            or len(legacy_rows) == cleanup_batch_size
        ),
    }


@app.get("/api/v1/admin/reports/{report_id}/evidence")
async def admin_report_evidence(
    report_id: int,
    request: Request,
    response: Response,
    kind: str = Query("check_outcomes", pattern="^(findings|check_outcomes)$"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=10000000),
    db: AsyncSession = Depends(get_async_db),
):
    """Return bounded persisted report evidence for operators, without exposing PDF bytes."""
    _require_admin_key(request)
    from sqlalchemy import select

    report = (await db.execute(
        select(AuditReport).where(AuditReport.id == report_id)
    )).scalar_one_or_none()
    if report is None:
        raise HTTPException(status_code=404, detail="Audit report not found.")
    metadata = _load_saved_report_coverage(report.coverage_json)
    key = "findings" if kind == "findings" else "check_outcomes"
    records = metadata.get(key, [])
    if not isinstance(records, list):
        records = []
    records = [item for item in records if isinstance(item, dict)]
    states = ("pass", "issue", "warning", "not_assessed", "error")
    counts = {
        state: sum(
            1 for item in records
            if isinstance(item, dict) and item.get("outcome") == state
        )
        for state in states
    }
    denominator = len(records)
    items = _sanitize_saved_evidence_records(records, offset, limit)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "report_id": report.id,
        "domain": report.domain,
        "kind": kind,
        "total": denominator,
        "limit": limit,
        "offset": offset,
        "counts": counts if kind == "check_outcomes" else None,
        "items": items,
    }


@app.get("/api/v1/admin/clients/{license_id}/history")
async def admin_client_history(license_id: int, request: Request, response: Response, limit: int = Query(100, ge=1, le=500),
                              db: AsyncSession = Depends(get_async_db),
                              operational_db: AsyncSession = Depends(get_hostinger_db)):
    """Return a single client's audit, report, reservation and payment-provisioning history."""
    _require_admin_key(request)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    from sqlalchemy import select
    client = (await db.execute(select(SoftwareLicense).where(SoftwareLicense.id == license_id))).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    audits = (await db.execute(select(AuditLead).where(AuditLead.license_id == license_id)
        .order_by(AuditLead.created_at.desc(), AuditLead.id.desc()).limit(limit))).scalars().all()
    reports = (await db.execute(select(AuditReport).where(AuditReport.license_id == license_id)
        .order_by(AuditReport.created_at.desc(), AuditReport.id.desc()).limit(limit))).scalars().all()
    reservations = (await db.execute(select(AuditQuotaReservation).where(AuditQuotaReservation.license_id == license_id)
        .order_by(AuditQuotaReservation.created_at.desc(), AuditQuotaReservation.id.desc()).limit(limit))).scalars().all()
    payments = (await operational_db.execute(
        select(CustomerBillingEvent).where(CustomerBillingEvent.license_key == client.license_key)
        .order_by(CustomerBillingEvent.created_at.desc(), CustomerBillingEvent.event_id.desc()).limit(limit)
    )).scalars().all()
    return {
        "client": {"id": client.id, "client_name": client.client_name, "tier": client.tier,
                   "is_active": bool(client.is_active), "monthly_limit": client.max_monthly_audits,
                   "created_at": client.created_at.isoformat() if client.created_at else None,
                   "expires_at": client.expires_at.isoformat() if client.expires_at else None},
        "audits": [{"id": a.id, "domain": a.domain, "mobile_score": a.mobile_score,
                    "speed_index_sec": a.speed_index_sec, "source": a.source_channel,
                    "created_at": a.created_at.isoformat() if a.created_at else None} for a in audits],
        "reports": [{"id": r.id, "domain": r.domain, "finding_count": r.finding_count,
                     "created_at": r.created_at.isoformat() if r.created_at else None} for r in reports],
        "reservations": [{"id": r.id, "created_at": r.created_at.isoformat(),
                          "expires_at": r.expires_at.isoformat(),
                          "status": "active" if (r.expires_at.replace(tzinfo=timezone.utc) if r.expires_at.tzinfo is None else r.expires_at) > datetime.now(timezone.utc) else "expired"}
                         for r in reservations],
        "payments": [{"event_id": p.event_id, "license_id": client.id, "status": p.status, "recipient_email": p.recipient_email,
                      "transaction_id": p.transaction_id, "subscription_id": p.subscription_id,
                      "created_at": p.created_at.isoformat() if p.created_at else None,
                      "updated_at": p.updated_at.isoformat() if p.updated_at else None} for p in payments],
    }


class AdminClientUpdate(BaseModel):
    client_name: str | None = None
    tier: str | None = None
    max_monthly_audits: int | None = None
    is_active: bool | None = None
    expires_at: datetime | None = None


class AdminCustomerAccountAction(BaseModel):
    action: str = Field(..., pattern="^(suspend|reactivate|revoke_sessions)$")
    reason: str = Field(..., min_length=3, max_length=500)
    confirm_email: str = Field(..., min_length=3, max_length=254)


class AdminSubscriptionCancel(BaseModel):
    subscription_id: str = Field(..., min_length=8, max_length=100)
    effective_from: str = Field(default="next_billing_period", pattern="^(next_billing_period|immediately)$")
    confirm_subscription_id: str = Field(..., min_length=8, max_length=100)
    reason: str = Field(..., min_length=3, max_length=500)


class AdminCustomerNoteInput(BaseModel):
    note: str = Field(..., min_length=3, max_length=4000)


class AdminAPIKeyCreate(BaseModel):
    client_id: int = Field(..., ge=1)
    label: str = Field(default="Admin-created key", min_length=1, max_length=100)


class AdminAPIKeyRevoke(BaseModel):
    reason: str = Field(default="operator revocation", min_length=1, max_length=200)

class AdminWordPressLinkUnlink(BaseModel):
    site_url: str = Field(..., min_length=8, max_length=2048)
    reason: str = Field(..., min_length=1, max_length=200)





@app.post("/api/v1/admin/subscriptions/{subscription_id}/reconcile")
async def admin_reconcile_subscription(
    subscription_id: str,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    """Fetch Paddle's current subscription snapshot and reconcile canonical license state."""
    _require_admin_key(request)
    subscription_id = subscription_id.strip()
    if not re.fullmatch(r"sub_[A-Za-z0-9]+", subscription_id):
        raise HTTPException(status_code=422, detail="Paddle subscription identifier is invalid.")
    if not os.getenv("PADDLE_API_KEY", "").strip():
        raise HTTPException(status_code=503, detail="Paddle API is not configured.")

    from sqlalchemy import select
    await _lock_paddle_webhook_resource(db, subscription_id)
    linked_event = await _get_paddle_subscription_license_event(db, subscription_id)
    if linked_event is None or linked_event.license_id is None:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Subscription is not linked to a provisioned license.")

    try:
        provider = await asyncio.to_thread(
            _paddle_api_request, f"/subscriptions/{subscription_id}"
        )
        data = provider.get("data") if isinstance(provider, dict) else None
        if not isinstance(data, dict) or data.get("id") != subscription_id:
            raise RuntimeError("Paddle returned an unexpected subscription response")
        provider_status = data.get("status")
        if not isinstance(provider_status, str):
            raise RuntimeError("Paddle subscription status is missing")
        provider_status = provider_status.strip().lower()
        if provider_status not in {"active", "trialing", "paused", "past_due", "canceled", "cancelled"}:
            raise RuntimeError("Paddle returned an unsupported subscription status")
        items = data.get("items") or []
        if not isinstance(items, list):
            raise RuntimeError("Paddle subscription items are invalid")
        customer = data.get("customer") or {}
        if not isinstance(customer, dict):
            raise RuntimeError("Paddle subscription customer is invalid")
    except Exception as exc:
        await db.rollback()
        logger.warning(
            "Admin Paddle subscription reconciliation failed (error_type=%s)",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail="Paddle subscription state could not be verified; local entitlement was not changed.",
        ) from None

    # Serialize reconciliation with admin entitlement edits and the lifecycle
    # worker, both of which lock this canonical row before changing its state.
    license_obj = (await db.execute(
        select(SoftwareLicense)
        .where(SoftwareLicense.id == linked_event.license_id)
        .with_for_update()
    )).scalar_one_or_none()
    if license_obj is None:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Linked license no longer exists.")

    price_ids = {
        item.get("price", {}).get("id")
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("price"), dict)
        and isinstance(item.get("price", {}).get("id"), str)
    }
    plans = await _db_payment_plans(db, active_only=False)
    plan = next(
        (candidate for candidate in plans
         if candidate.get("price_id") and candidate["price_id"] in price_ids),
        None,
    )
    now = datetime.now(timezone.utc)
    # Compare effective access, not only the raw is_active flag. The verified
    # Paddle billing period below may extend expires_at and restore access.
    was_active = _license_is_current(license_obj, now)
    if provider_status in {"canceled", "cancelled", "paused"}:
        license_obj.is_active = False
    # past_due follows Paddle's dunning policy: preserve current access until
    # Paddle reports a definitive pause/cancellation or an activation.
    if plan is not None and provider_status in {"active", "trialing", "paused", "past_due"}:
        license_obj.tier = plan["tier"]
        license_obj.max_monthly_audits = plan["monthly_audit_allowance"]
    billing_period_end = _apply_paddle_billing_period(
        license_obj, data,
        extend_expiry=provider_status in {"active", "trialing"},
    )
    # Evaluate active/trialing only after applying Paddle's verified period.
    # Otherwise an expired license is marked inactive using its old expiry and
    # stays inactive even when the provider snapshot extends that expiry.
    if provider_status in {"active", "trialing"}:
        expiry = license_obj.expires_at
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        license_obj.is_active = expiry is None or expiry > now
    current_active = _license_is_current(license_obj, now)
    # Queue only after the provider billing period has been applied, so an
    # active renewal that extends an expired license also reactivates Hostinger.
    if was_active != current_active:
        db.add(CustomerLifecycleSyncOutbox(
            id=secrets.token_urlsafe(24),
            license_key=license_obj.license_key,
            action="reactivate" if current_active else "suspend",
            status="pending",
            attempts=0,
            next_attempt_at=now,
            created_at=now,
        ))

    lifecycle_status = {
        "active": "subscription_updated_active",
        "trialing": "subscription_updated_active",
        "paused": "subscription_paused",
        "past_due": "subscription_updated_past_due",
        "canceled": "subscription_canceled",
        "cancelled": "subscription_canceled",
    }[provider_status]
    customer_id = str(data.get("customer_id") or customer.get("id") or "").strip()
    audit_event_id = f"admin_reconcile_{secrets.token_hex(16)}"
    db.add(PaymentWebhookEvent(
        event_id=audit_event_id,
        status=lifecycle_status,
        license_id=license_obj.id,
        recipient_email=linked_event.recipient_email,
        subscription_id=subscription_id,
        paddle_customer_id=customer_id[:100] or linked_event.paddle_customer_id,
        created_at=now,
        updated_at=now,
    ))
    await db.commit()
    await _sync_billing_event_to_hostinger(db, audit_event_id)
    if was_active != bool(license_obj.is_active) or plan is not None:
        await _record_operation_event(db, lifecycle_status, license_obj.id, None, None)
    await _write_admin_log(db, "subscription.reconciled", "subscription", subscription_id, {
        "provider_status": provider_status,
        "license_id": license_obj.id,
        "license_active": bool(license_obj.is_active),
        "plan_mapped": bool(plan),
        "billing_period_ends_at": billing_period_end.isoformat() if billing_period_end else None,
    })
    await db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "reconciled",
        "subscription_id": subscription_id,
        "provider_status": provider_status,
        "license_id": license_obj.id,
        "license_active": bool(license_obj.is_active),
        "plan_reconciled": bool(plan),
        "tier": license_obj.tier,
        "monthly_audit_allowance": license_obj.max_monthly_audits,
        "billing_period_ends_at": license_obj.billing_period_ends_at.isoformat() if license_obj.billing_period_ends_at else None,
        "message": "License state was reconciled from the verified current Paddle subscription snapshot.",
    }


@app.post("/api/v1/admin/subscriptions/cancel")
async def admin_cancel_subscription(
    payload: AdminSubscriptionCancel,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    """Request cancellation through Paddle; provider webhook remains authoritative for entitlement state."""
    _require_admin_key(request)
    subscription_id = payload.subscription_id.strip()
    if not re.fullmatch(r"sub_[A-Za-z0-9]+", subscription_id):
        raise HTTPException(status_code=422, detail="Paddle subscription identifier is invalid.")
    if not hmac.compare_digest(subscription_id, payload.confirm_subscription_id.strip()):
        raise HTTPException(status_code=422, detail="Subscription confirmation does not match.")
    from sqlalchemy import select
    # Serialize operator cancellation with webhook lifecycle updates and admin
    # reconciliation for this subscription. The provider remains authoritative
    # for the eventual entitlement transition; this lock only orders the request.
    await _lock_paddle_webhook_resource(db, subscription_id)
    event = await _get_paddle_subscription_license_event(db, subscription_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Subscription is not linked to a recorded customer billing event.")
    if not os.getenv("PADDLE_API_KEY", "").strip():
        raise HTTPException(status_code=503, detail="Paddle API is not configured.")
    try:
        provider = await asyncio.to_thread(
            _paddle_api_request,
            f"/subscriptions/{subscription_id}/cancel",
            "POST",
            {"effective_from": payload.effective_from},
        )
        data = provider.get("data") if isinstance(provider, dict) else None
        if not isinstance(data, dict) or data.get("id") != subscription_id:
            raise RuntimeError("Paddle returned an unexpected subscription response")
    except Exception as exc:
        logger.warning("Admin Paddle cancellation request failed (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Paddle did not confirm the subscription cancellation request.") from None
    await _write_admin_log(db, "subscription.cancellation_requested", "subscription", subscription_id, {
        "effective_from": payload.effective_from,
        "provider_status": str(data.get("status") or "")[:40],
        "license_id": event.license_id,
        "reason": payload.reason.strip(),
    })
    await db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "cancellation_requested",
        "subscription_id": subscription_id,
        "effective_from": payload.effective_from,
        "provider_status": data.get("status"),
        "message": "Paddle accepted the cancellation request. Local access changes only when the verified subscription webhook is processed.",
    }


async def _count_sorted_admin_customer_email_union(operational_emails, legacy_emails):
    """Count two distinct, ascending email streams without materializing either source."""
    operational_iter = operational_emails.__aiter__()
    legacy_iter = legacy_emails.__aiter__()
    sentinel = object()

    async def next_value(iterator):
        try:
            return await iterator.__anext__()
        except StopAsyncIteration:
            return sentinel

    operational_value = await next_value(operational_iter)
    legacy_value = await next_value(legacy_iter)
    total = 0
    while operational_value is not sentinel and legacy_value is not sentinel:
        if operational_value == legacy_value:
            total += 1
            operational_value = await next_value(operational_iter)
            legacy_value = await next_value(legacy_iter)
        elif operational_value < legacy_value:
            total += 1
            operational_value = await next_value(operational_iter)
        else:
            total += 1
            legacy_value = await next_value(legacy_iter)

    while operational_value is not sentinel:
        total += 1
        operational_value = await next_value(operational_iter)
    while legacy_value is not sentinel:
        total += 1
        legacy_value = await next_value(legacy_iter)
    return total


def _merge_admin_customer_directory_candidates(operational_candidates, legacy_candidates):
    """Merge cross-database customer candidates with deterministic newest-first ordering."""
    def timestamp(value):
        if value is None:
            return float("-inf")
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()

    merged = {}
    for candidate in [*operational_candidates, *legacy_candidates]:
        email = candidate.email
        activity_at = candidate.activity_at
        current = merged.get(email)

        if current is None or timestamp(activity_at) > timestamp(current["activity_at"]):
            merged[email] = {"email": email, "activity_at": activity_at}

    # Stable two-pass ordering keeps email ascending when activity timestamps tie.
    candidates = sorted(merged.values(), key=lambda item: item["email"])
    candidates.sort(key=lambda item: timestamp(item["activity_at"]), reverse=True)
    return candidates


@app.get("/api/v1/admin/customers")
async def admin_customer_directory(
    request: Request,
    response: Response,
    search: str = Query(default="", max_length=254),
    limit: int = Query(default=50, ge=1, le=100),
    # Both stores are queried for offset + limit candidates before their pages
    # are merged in Python. Bound the offset to keep that candidate window safe.
    offset: int = Query(default=0, ge=0, le=10000),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Merge canonical billing identities with Hostinger operational customer accounts."""
    _require_admin_key(request)
    from sqlalchemy import select, func as sql_func, union, literal
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    normalized = search.strip().lower()

    # The operational customer directory is the union of billing identities and
    # authenticated customer accounts. A customer must remain discoverable even
    # before the first payment event or after a billing mirror has been reconciled.
    identity_sources = union(
        select(
            sql_func.lower(CustomerBillingEvent.recipient_email).label("email"),
            CustomerBillingEvent.license_key.label("license_key"),
            CustomerBillingEvent.updated_at.label("activity_at"),
        ).where(
            CustomerBillingEvent.recipient_email.is_not(None),
            CustomerBillingEvent.recipient_email != "",
        ),
        select(
            sql_func.lower(CustomerAccount.email).label("email"),
            CustomerAccount.license_key.label("license_key"),
            literal(None).label("activity_at"),
        ).where(
            CustomerAccount.email.is_not(None),
            CustomerAccount.email != "",
        ),
    ).subquery("customer_identity_sources")

    search_term = normalized.replace("%", "").replace("_", "")
    operational_filter = identity_sources.c.email.ilike(f"%{search_term}%") if normalized else None
    legacy_email = sql_func.lower(PaymentWebhookEvent.recipient_email)
    legacy_filters = [
        PaymentWebhookEvent.recipient_email.is_not(None),
        PaymentWebhookEvent.recipient_email != "",
        PaymentWebhookEvent.license_id.is_not(None),
    ]
    if normalized:
        legacy_filters.append(legacy_email.ilike(f"%{search_term}%"))

    # PostgreSQL remains canonical for webhook/license history while Hostinger
    # contains operational customer identities. Merge both sources on every
    # request; a partially migrated customer must not disappear merely because
    # another customer's operational mirror is already present.
    operational_email_stream = await operational_db.stream(
        select(identity_sources.c.email).distinct().where(
            *([operational_filter] if operational_filter is not None else [])
        ).order_by(identity_sources.c.email.asc())
    )
    legacy_email_stream = None
    try:
        legacy_email_stream = await db.stream(
            select(legacy_email).where(*legacy_filters).distinct().order_by(legacy_email.asc())
        )
        total = await _count_sorted_admin_customer_email_union(
            operational_email_stream.scalars(),
            legacy_email_stream.scalars(),
        )
    finally:
        try:
            await operational_email_stream.close()
        finally:
            if legacy_email_stream is not None:
                await legacy_email_stream.close()

    candidate_limit = offset + limit
    operational_candidates_query = select(
        identity_sources.c.email.label("email"),
        sql_func.max(identity_sources.c.activity_at).label("activity_at"),
    ).group_by(identity_sources.c.email)
    if operational_filter is not None:
        operational_candidates_query = operational_candidates_query.where(operational_filter)
    operational_candidates = (await operational_db.execute(
        operational_candidates_query
        .order_by(sql_func.max(identity_sources.c.activity_at).desc().nullslast(), identity_sources.c.email.asc())
        .limit(candidate_limit)
    )).all()

    legacy_candidates = (await db.execute(
        select(
            legacy_email.label("email"),
            sql_func.max(PaymentWebhookEvent.updated_at).label("activity_at"),
        ).where(*legacy_filters)
        .group_by(legacy_email)
        .order_by(sql_func.max(PaymentWebhookEvent.updated_at).desc(), legacy_email.asc())
        .limit(candidate_limit)
    )).all()

    candidate_rows = _merge_admin_customer_directory_candidates(
        operational_candidates, legacy_candidates
    )
    rows = candidate_rows[offset:offset + limit]
    page_emails = [row["email"] for row in rows]

    license_keys_by_email = {email: set() for email in page_emails}
    if page_emails:
        operational_license_rows = (await operational_db.execute(
            select(identity_sources.c.email, identity_sources.c.license_key)
            .where(identity_sources.c.email.in_(page_emails))
            .distinct()
        )).all()
        for identity in operational_license_rows:
            if identity.license_key:
                license_keys_by_email.setdefault(identity.email, set()).add(identity.license_key)

        legacy_license_rows = (await db.execute(
            select(legacy_email.label("email"), SoftwareLicense.license_key)
            .join(PaymentWebhookEvent, PaymentWebhookEvent.license_id == SoftwareLicense.id)
            .where(legacy_email.in_(page_emails))
            .distinct()
        )).all()
        for identity in legacy_license_rows:
            if identity.license_key:
                license_keys_by_email.setdefault(identity.email, set()).add(identity.license_key)

    # Resolve all licenses for the current page in one PostgreSQL query rather
    # than issuing one query per customer email (up to 100 extra round trips).
    page_license_keys = sorted({
        license_key
        for keys in license_keys_by_email.values()
        for license_key in keys
    })
    license_by_key = {}
    if page_license_keys:
        page_license_rows = (await db.execute(
            select(SoftwareLicense).where(SoftwareLicense.license_key.in_(page_license_keys))
        )).scalars().all()
        license_by_key = {item.license_key: item for item in page_license_rows}

    items = []
    now = datetime.now(timezone.utc)
    for row in rows:
        license_rows = [
            license_by_key[license_key]
            for license_key in license_keys_by_email.get(row["email"], set())
            if license_key in license_by_key
        ]
        active = sum(
            1 for lic in license_rows
            if lic.is_active and (
                lic.expires_at is None
                or (lic.expires_at.replace(tzinfo=timezone.utc) if lic.expires_at.tzinfo is None else lic.expires_at) >= now
            )
        )
        items.append({
            "email": row["email"],
            "license_count": len(license_rows),
            "active_license_count": active,
            "inactive_license_count": len(license_rows) - active,
            "last_billing_activity": row["activity_at"].isoformat() if row["activity_at"] else None,
        })
    return {"items": items, "page": {
        "limit": limit, "offset": offset, "total": total,
        "has_more": offset + len(items) < total,
    }}

@app.get("/api/v1/admin/customers/detail")
async def admin_customer_account_detail(
    email: str = Query(..., min_length=3, max_length=254),
    license_limit: int = Query(default=100, ge=1, le=100),
    license_offset: int = Query(default=0, ge=0, le=1000000),
    session_limit: int = Query(default=50, ge=1, le=100),
    session_offset: int = Query(default=0, ge=0, le=1000000),
    wordpress_limit: int = Query(default=50, ge=1, le=100),
    wordpress_offset: int = Query(default=0, ge=0, le=1000000),
    note_limit: int = Query(default=50, ge=1, le=100),
    note_offset: int = Query(default=0, ge=0, le=1000000),
    billing_limit: int = Query(default=50, ge=1, le=100),
    # Billing rows are merged from two databases in Python; bound the candidate window.
    billing_offset: int = Query(default=0, ge=0, le=10000),
    request: Request = None,
    response: Response = None,
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Return an account-wide view across licenses, billing, sessions and support notes."""
    _require_admin_key(request)
    from sqlalchemy import select, func as sql_func, or_
    normalized = email.strip().lower()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    # Stream every distinct Hostinger identity key into a transaction-scoped
    # PostgreSQL temp table in bounded batches. This keeps cross-database transfer
    # memory bounded without imposing an arbitrary per-customer key ceiling.
    from sqlalchemy import text, union, table, column, String
    identity_table = table(
        "admin_customer_identity_keys",
        column("license_key", String(100)),
    )
    await db.execute(text(
        "CREATE TEMP TABLE admin_customer_identity_keys "
        "(license_key VARCHAR(100) PRIMARY KEY) ON COMMIT DROP"
    ))
    identity_keys_query = select(CustomerBillingEvent.license_key.label("license_key")).where(
        sql_func.lower(CustomerBillingEvent.recipient_email) == normalized,
        CustomerBillingEvent.license_key.is_not(None),
    ).union(
        select(CustomerAccount.license_key.label("license_key")).where(
            sql_func.lower(CustomerAccount.email) == normalized,
            CustomerAccount.license_key.is_not(None),
        )
    ).order_by("license_key")
    identity_key_stream = None
    try:
        identity_key_stream = await operational_db.stream(identity_keys_query)
        identity_values = identity_key_stream.scalars()
        while True:
            identity_batch = await identity_values.fetchmany(500)
            if not identity_batch:
                break
            await db.execute(
                text(
                    "INSERT INTO admin_customer_identity_keys (license_key) "
                    "VALUES (:license_key) ON CONFLICT (license_key) DO NOTHING"
                ),
                [{"license_key": key} for key in identity_batch],
            )
    except Exception:
        await db.rollback()
        raise
    finally:
        if identity_key_stream is not None:
            await identity_key_stream.close()

    matched_license_ids = union(
        select(SoftwareLicense.id.label("license_id")).join(
            identity_table, identity_table.c.license_key == SoftwareLicense.license_key
        ),
        select(SoftwareLicense.id.label("license_id")).join(
            PaymentWebhookEvent, PaymentWebhookEvent.license_id == SoftwareLicense.id
        ).where(sql_func.lower(PaymentWebhookEvent.recipient_email) == normalized),
    ).subquery("admin_customer_matched_license_ids")
    try:
        license_total = int((await db.execute(
            select(sql_func.count()).select_from(matched_license_ids)
        )).scalar_one() or 0)
        rows = (await db.execute(
            select(SoftwareLicense)
            .join(matched_license_ids, matched_license_ids.c.license_id == SoftwareLicense.id)
            .order_by(SoftwareLicense.created_at.desc(), SoftwareLicense.id.desc())
            .offset(license_offset).limit(license_limit)
        )).scalars().all()
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    if not rows and license_offset == 0:
        raise HTTPException(status_code=404, detail="Customer account not found.")
    ids = [item.id for item in rows]
    license_keys = [item.license_key for item in rows]
    hostinger_identity_keys = identity_keys_query.subquery("admin_customer_hostinger_identity_keys")
    hostinger_license_keys = select(hostinger_identity_keys.c.license_key)
    session_base = select(CustomerSession).where(CustomerSession.license_key.in_(hostinger_license_keys))
    session_total = int((await operational_db.execute(
        select(sql_func.count()).select_from(session_base.subquery())
    )).scalar_one() or 0)
    sessions = (await operational_db.execute(
        session_base.order_by(CustomerSession.created_at.desc(), CustomerSession.token_hash.desc())
        .offset(session_offset).limit(session_limit)
    )).scalars().all()
    # Count the cross-database event union without materializing every event ID.
    # Canonical PostgreSQL events and Hostinger mirrors may share an event_id.
    billing_host_keys = select(hostinger_identity_keys.c.license_key)
    host_billing_filter = CustomerBillingEvent.license_key.in_(billing_host_keys)
    # The temporary identity table is committed/dropped before this point.
    # Match every legacy event by the account email as well as the visible page IDs.
    pg_billing_filter = or_(
        PaymentWebhookEvent.license_id.in_(ids),
        sql_func.lower(PaymentWebhookEvent.recipient_email) == normalized,
    )
    host_event_ids = await operational_db.stream_scalars(
        select(CustomerBillingEvent.event_id).where(host_billing_filter).order_by(CustomerBillingEvent.event_id.asc())
    )
    pg_event_ids = await db.stream_scalars(
        select(PaymentWebhookEvent.event_id).where(pg_billing_filter).order_by(PaymentWebhookEvent.event_id.asc())
    )
    try:
        billing_total = await _count_sorted_billing_event_id_union(pg_event_ids, host_event_ids)
    finally:
        await pg_event_ids.close()
        await host_event_ids.close()

    candidate_limit = billing_offset + billing_limit
    payments = (await operational_db.execute(
        select(CustomerBillingEvent).where(host_billing_filter)
        .order_by(CustomerBillingEvent.updated_at.desc(), CustomerBillingEvent.event_id.desc())
        .limit(candidate_limit)
    )).scalars().all()
    # Keep legacy PostgreSQL events visible during gradual migration; canonical
    # PostgreSQL rows take precedence when the same event_id exists in both stores.
    legacy_payments = (await db.execute(
        select(PaymentWebhookEvent).where(pg_billing_filter)
        .order_by(PaymentWebhookEvent.updated_at.desc(), PaymentWebhookEvent.event_id.desc())
        .limit(candidate_limit)
    )).scalars().all()
    merged_payments = {item.event_id: item for item in payments}
    merged_payments.update({item.event_id: item for item in legacy_payments})
    payments = sorted(
        merged_payments.values(),
        key=lambda item: (
            item.updated_at.replace(tzinfo=timezone.utc) if item.updated_at and item.updated_at.tzinfo is None
            else item.updated_at or item.created_at or datetime.min.replace(tzinfo=timezone.utc),
            item.event_id,
        ),
        reverse=True,
    )[billing_offset:billing_offset + billing_limit]
    note_base = select(AdminCustomerNote).where(
        sql_func.lower(AdminCustomerNote.customer_email) == normalized
    )
    note_total = int((await operational_db.execute(
        select(sql_func.count()).select_from(note_base.subquery())
    )).scalar_one() or 0)
    notes = (await operational_db.execute(
        note_base.order_by(AdminCustomerNote.created_at.desc(), AdminCustomerNote.id.desc())
        .offset(note_offset).limit(note_limit)
    )).scalars().all()
    wordpress_base = select(WordPressInstallation).where(
        WordPressInstallation.license_key.in_(hostinger_license_keys)
    )
    wordpress_total = int((await operational_db.execute(
        select(sql_func.count()).select_from(wordpress_base.subquery())
    )).scalar_one() or 0)
    wordpress_sites = (await operational_db.execute(
        wordpress_base.order_by(WordPressInstallation.created_at.desc(), WordPressInstallation.id.desc())
        .offset(wordpress_offset).limit(wordpress_limit)
    )).scalars().all()
    # The visible license page is independent of the account's session and
    # billing pages. Resolve license IDs for only the current sublist rows so
    # off-page licenses still retain their correct tenant association.
    related_license_keys = {
        item.license_key
        for item in sessions
        if item.license_key
    }
    related_license_keys.update(
        key for key in (
            getattr(item, "license_key", None)
            for item in payments
        ) if key
    )
    related_license_ids = {}
    if related_license_keys:
        related_license_rows = (await db.execute(
            select(SoftwareLicense.id, SoftwareLicense.license_key).where(
                SoftwareLicense.license_key.in_(related_license_keys)
            )
        )).all()
        related_license_ids = {
            license_key: license_id
            for license_id, license_key in related_license_rows
        }
    now = datetime.now(timezone.utc)
    return {
        "email": normalized,
        "license_page": {
            "limit": license_limit,
            "offset": license_offset,
            "total": license_total,
            "has_more": license_offset + len(rows) < license_total,
        },
        "licenses": [{
            "id": item.id, "client_name": item.client_name, "tier": item.tier,
            "is_active": bool(item.is_active), "expired": bool(item.expires_at and (item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at.tzinfo is None else item.expires_at) < now),
            "monthly_limit": item.max_monthly_audits,
            "expires_at": item.expires_at.isoformat() if item.expires_at else None,
            "billing_period_ends_at": item.billing_period_ends_at.isoformat() if item.billing_period_ends_at else None,
            "created_at": item.created_at.isoformat() if item.created_at else None,
        } for item in rows],
        "session_page": {
            "limit": session_limit, "offset": session_offset, "total": session_total,
            "has_more": session_offset + len(sessions) < session_total,
        },
        "wordpress_page": {
            "limit": wordpress_limit, "offset": wordpress_offset, "total": wordpress_total,
            "has_more": wordpress_offset + len(wordpress_sites) < wordpress_total,
        },
        "note_page": {
            "limit": note_limit, "offset": note_offset, "total": note_total,
            "has_more": note_offset + len(notes) < note_total,
        },
        "billing_page": {
            "limit": billing_limit, "offset": billing_offset, "total": billing_total,
            "has_more": billing_offset + len(payments) < billing_total,
        },
        "sessions": [{
            "email": item.email,
            "license_id": related_license_ids.get(item.license_key),
            "status": "revoked" if item.revoked_at else ("expired" if (item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at.tzinfo is None else item.expires_at) <= now else "active"),
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "last_seen_at": item.last_seen_at.isoformat() if item.last_seen_at else None,
            "expires_at": item.expires_at.isoformat() if item.expires_at else None,
            "revoked_at": item.revoked_at.isoformat() if item.revoked_at else None,
        } for item in sessions],
        "billing_events": [{
            "event_id": item.event_id, "license_id": related_license_ids.get(getattr(item, "license_key", None), getattr(item, "license_id", None)), "status": item.status,
            "transaction_id": item.transaction_id, "subscription_id": item.subscription_id,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
        } for item in payments],
        "support_notes": [{
            "id": item.id, "note": item.note, "created_by": item.created_by,
            "created_at": item.created_at.isoformat() if item.created_at else None,
        } for item in notes],
        "wordpress_sites": [{
            "site_id": item.id, "site_url": item.site_url,
            "site_host": item.site_host, "admin_email": item.admin_email,
            "wordpress_version": item.wordpress_version, "woocommerce_version": item.woocommerce_version,
            "plugin_version": item.plugin_version, "status": item.status,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "last_seen_at": item.last_seen_at.isoformat() if item.last_seen_at else None,
            "disconnected_at": item.disconnected_at.isoformat() if item.disconnected_at else None,
        } for item in wordpress_sites],
    }


@app.post("/api/v1/admin/customers/actions")
async def admin_customer_account_action(
    payload: AdminCustomerAccountAction,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Apply an explicit account-wide lifecycle action with bounded identity streaming."""
    _require_admin_key(request)
    from sqlalchemy import select, func as sql_func, update, union, table, column, String
    normalized = payload.confirm_email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", normalized):
        raise HTTPException(status_code=422, detail="Enter a valid customer email for confirmation.")

    # Transfer the operational identity union into PostgreSQL in fixed-size batches.
    # The temporary table avoids an account-sized Python set / IN clause and lets
    # canonical license rows be locked in deterministic primary-key order.
    identity_table = table(
        "admin_customer_action_license_keys",
        column("license_key", String(100)),
    )
    await db.execute(text(
        "CREATE TEMP TABLE admin_customer_action_license_keys "
        "(license_key VARCHAR(100) PRIMARY KEY) ON COMMIT DROP"
    ))
    operational_identity_query = select(
        CustomerBillingEvent.license_key.label("license_key")
    ).where(
        sql_func.lower(CustomerBillingEvent.recipient_email) == normalized,
        CustomerBillingEvent.license_key.is_not(None),
    ).union(
        select(CustomerAccount.license_key.label("license_key")).where(
            sql_func.lower(CustomerAccount.email) == normalized,
            CustomerAccount.license_key.is_not(None),
        )
    ).order_by("license_key")
    identity_stream = None
    locked_stream = None
    license_count = 0
    changed = 0
    now = datetime.now(timezone.utc)
    try:
        identity_stream = await operational_db.stream(operational_identity_query)
        identity_values = identity_stream.scalars()
        while True:
            identity_batch = await identity_values.fetchmany(500)
            if not identity_batch:
                break
            await db.execute(
                text(
                    "INSERT INTO admin_customer_action_license_keys (license_key) "
                    "VALUES (:license_key) ON CONFLICT (license_key) DO NOTHING"
                ),
                [{"license_key": key} for key in identity_batch],
            )
    except Exception:
        await db.rollback()
        raise
    finally:
        if identity_stream is not None:
            await identity_stream.close()

    matched_license_ids = union(
        select(SoftwareLicense.id.label("license_id")).join(
            identity_table, identity_table.c.license_key == SoftwareLicense.license_key
        ),
        select(SoftwareLicense.id.label("license_id")).join(
            PaymentWebhookEvent, PaymentWebhookEvent.license_id == SoftwareLicense.id
        ).where(sql_func.lower(PaymentWebhookEvent.recipient_email) == normalized),
    ).subquery("admin_customer_action_license_ids")
    locked_query = (
        select(SoftwareLicense)
        .join(matched_license_ids, matched_license_ids.c.license_id == SoftwareLicense.id)
        .order_by(SoftwareLicense.id.asc())
        .with_for_update()
    )
    try:
        locked_stream = await db.stream(locked_query)
        locked_rows = locked_stream.scalars()
        while True:
            batch = await locked_rows.fetchmany(500)
            if not batch:
                break
            license_count += len(batch)
            lifecycle_events = []
            for item in batch:
                if payload.action in {"suspend", "reactivate"}:
                    active = (
                        payload.action == "reactivate"
                        and _license_expiry_allows_reactivation(item, now)
                    )
                    if bool(item.is_active) != active:
                        changed += 1
                    item.is_active = active
                    outbox_action = "reactivate" if active else "suspend"
                else:
                    outbox_action = "revoke_sessions"
                lifecycle_events.append(CustomerLifecycleSyncOutbox(
                    id=secrets.token_urlsafe(24),
                    license_key=item.license_key,
                    action=outbox_action,
                    status="pending",
                    attempts=0,
                    next_attempt_at=now,
                    created_at=now,
                ))
            db.add_all(lifecycle_events)
        if locked_stream is not None:
            await locked_stream.close()
            locked_stream = None
        if license_count == 0:
            await db.rollback()
            raise HTTPException(status_code=404, detail="Customer account not found.")
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    finally:
        if locked_stream is not None:
            await locked_stream.close()

    # Use operational-side email/license subqueries for mirror updates. This avoids
    # rebuilding the full cross-database license-key set after the canonical commit.
    operational_license_keys = select(
        CustomerBillingEvent.license_key.label("license_key")
    ).where(
        sql_func.lower(CustomerBillingEvent.recipient_email) == normalized,
        CustomerBillingEvent.license_key.is_not(None),
    ).union(
        select(CustomerAccount.license_key.label("license_key")).where(
            sql_func.lower(CustomerAccount.email) == normalized,
            CustomerAccount.license_key.is_not(None),
        )
    )
    # Release the read-only Hostinger transaction before the independent audit log.
    await operational_db.rollback()
    await _write_admin_log(db, "customer.account_" + payload.action, "customer", normalized, {
        "license_count": license_count,
        "reason": payload.reason.strip(),
        "operational_sync": "queued",
    })
    if payload.action == "suspend":
        await operational_db.execute(update(CustomerAccount).where(
            CustomerAccount.license_key.in_(operational_license_keys)
        ).values(status="suspended", updated_at=now))
        session_result = await operational_db.execute(update(CustomerSession).where(
            CustomerSession.license_key.in_(operational_license_keys),
            CustomerSession.revoked_at.is_(None),
        ).values(revoked_at=now))
        changed += int(session_result.rowcount or 0)
    elif payload.action == "revoke_sessions":
        session_result = await operational_db.execute(update(CustomerSession).where(
            CustomerSession.license_key.in_(operational_license_keys),
            CustomerSession.created_at <= now,
            CustomerSession.revoked_at.is_(None),
        ).values(revoked_at=now))
        changed = int(session_result.rowcount or 0)
    # Reactivation is applied only by the lifecycle worker after it rechecks
    # canonical effective access. Do not mark every operational account active
    # here: some licenses in this customer identity may already be expired.
    await operational_db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    action_status = {"suspend": "suspended", "reactivate": "reactivation_queued", "revoke_sessions": "sessions_revoked"}[payload.action]
    action_message = (
        "Reactivation queued for eligible licenses. Expired licenses remain suspended until their expiry is extended."
        if payload.action == "reactivate"
        else None
    )
    response_body = {"status": action_status, "email": normalized, "license_count": license_count, "changed_count": changed}
    if action_message:
        response_body["message"] = action_message
    return response_body


@app.post("/api/v1/admin/customers/notes")
async def admin_add_customer_note(
    payload: AdminCustomerNoteInput,
    email: str = Query(..., min_length=3, max_length=254),
    request: Request = None,
    response: Response = None,
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Append a bounded internal support note to a customer identity."""
    _require_admin_key(request)
    from sqlalchemy import select, func as sql_func
    normalized = email.strip().lower()
    operational_note_keys = select(CustomerBillingEvent.license_key.label("license_key")).where(
        sql_func.lower(CustomerBillingEvent.recipient_email) == normalized,
        CustomerBillingEvent.license_key.is_not(None),
    ).union(
        select(CustomerAccount.license_key.label("license_key")).where(
            sql_func.lower(CustomerAccount.email) == normalized,
            CustomerAccount.license_key.is_not(None),
        )
    ).subquery("admin_customer_note_operational_keys")
    operational_note_key = await operational_db.scalar(
        select(sql_func.min(operational_note_keys.c.license_key))
    )
    legacy_note_key = await db.scalar(select(sql_func.min(SoftwareLicense.license_key)).join(
        PaymentWebhookEvent, PaymentWebhookEvent.license_id == SoftwareLicense.id
    ).where(
        sql_func.lower(PaymentWebhookEvent.recipient_email) == normalized,
        SoftwareLicense.license_key.is_not(None),
    ))
    candidate_note_keys = [key for key in (operational_note_key, legacy_note_key) if key]
    if not candidate_note_keys:
        raise HTTPException(status_code=404, detail="Customer account not found.")
    created = AdminCustomerNote(
        license_key=min(candidate_note_keys),
        customer_email=normalized,
        note=payload.note.strip(),
        created_by="admin",
        created_at=datetime.now(timezone.utc),
    )
    operational_db.add(created)
    await operational_db.commit()
    await _write_admin_log(db, "customer.support_note_added", "customer", normalized, {"note_id": created.id})
    await db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"id": created.id, "email": normalized, "created_at": created.created_at.isoformat() if created.created_at else None}


@app.get("/api/v1/admin/clients/{license_id}/sessions")
async def admin_list_client_sessions(
    license_id: int,
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000000),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """List customer session metadata without exposing bearer tokens or token digests."""
    _require_admin_key(request)
    from sqlalchemy import select, func
    client = (await db.execute(
        select(SoftwareLicense).where(SoftwareLicense.id == license_id)
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    session_base = select(CustomerSession).where(CustomerSession.license_key == client.license_key)
    total = int((await operational_db.execute(
        select(func.count()).select_from(session_base.subquery())
    )).scalar_one() or 0)
    rows = (await operational_db.execute(
        session_base.order_by(CustomerSession.created_at.desc(), CustomerSession.token_hash.desc())
        .offset(offset).limit(limit)
    )).scalars().all()
    now = datetime.now(timezone.utc)
    items = []
    for item in rows:
        expiry = item.expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        state = "revoked" if item.revoked_at is not None else ("expired" if expiry <= now else "active")
        items.append({
            "email": item.email,
            "status": state,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "last_seen_at": item.last_seen_at.isoformat() if item.last_seen_at else None,
            "expires_at": expiry.isoformat(),
            "revoked_at": item.revoked_at.isoformat() if item.revoked_at else None,
        })
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "client_id": license_id, "items": items, "limit": limit, "offset": offset,
        "total": total, "has_more": offset + len(items) < total,
    }


@app.post("/api/v1/admin/clients/{license_id}/sessions/revoke-all")
async def admin_revoke_client_sessions(
    license_id: int,
    payload: AdminAPIKeyRevoke,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Revoke all browser sessions for a selected customer and record the operator action."""
    _require_admin_key(request)
    from sqlalchemy import select, update
    client = (await db.execute(
        select(SoftwareLicense).where(SoftwareLicense.id == license_id)
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    now = datetime.now(timezone.utc)
    result = await operational_db.execute(update(CustomerSession).where(
        CustomerSession.license_key == client.license_key,
        CustomerSession.revoked_at.is_(None),
    ).values(revoked_at=now))
    count = int(result.rowcount or 0)
    await operational_db.commit()
    await _write_admin_log(db, "client.sessions_revoked", "client", license_id, {
        "revoked_count": count,
        "reason": payload.reason.strip(),
    })
    await db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "revoked", "client_id": license_id, "revoked_count": count}


@app.get("/api/v1/admin/clients/{license_id}/wordpress-links")
async def admin_list_client_wordpress_links(
    license_id: int,
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000000),
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """List connected WordPress installation metadata for an operator-selected license."""
    _require_admin_key(request)
    from sqlalchemy import select, func
    client = (await db.execute(
        select(SoftwareLicense).where(SoftwareLicense.id == license_id)
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    wordpress_base = select(WordPressInstallation).where(
        WordPressInstallation.license_key == client.license_key
    )
    total = int((await operational_db.execute(
        select(func.count()).select_from(wordpress_base.subquery())
    )).scalar_one() or 0)
    rows = (await operational_db.execute(
        wordpress_base.order_by(
            WordPressInstallation.created_at.desc(),
            WordPressInstallation.id.desc(),
        ).offset(offset).limit(limit)
    )).scalars().all()
    now = datetime.now(timezone.utc)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "client_id": license_id,
        "items": [{
            "site_id": item.id,
            "site_url": item.site_url,
            "site_host": item.site_host,
            "admin_email": item.admin_email,
            "wordpress_version": item.wordpress_version,
            "woocommerce_version": item.woocommerce_version,
            "plugin_version": item.plugin_version,
            "status": item.status,
            "connection_health": (
                "not_connected" if item.status != "active" else
                "stale" if (
                    item.last_seen_at is None or
                    (item.last_seen_at.replace(tzinfo=timezone.utc) if item.last_seen_at.tzinfo is None else item.last_seen_at)
                    < now - timedelta(days=7)
                ) else "healthy"
            ),
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "last_seen_at": item.last_seen_at.isoformat() if item.last_seen_at else None,
            "disconnected_at": item.disconnected_at.isoformat() if item.disconnected_at else None,
        } for item in rows],
        "limit": limit,
        "offset": offset,
        "total": total,
        "has_more": offset + len(rows) < total,
    }


@app.delete("/api/v1/admin/clients/{license_id}/wordpress-links")
async def admin_unlink_client_wordpress_site(
    license_id: int,
    payload: AdminWordPressLinkUnlink,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
    operational_db: AsyncSession = Depends(get_hostinger_db),
):
    """Disconnect one customer WordPress installation with an auditable operator reason."""
    _require_admin_key(request)
    from sqlalchemy import select, update
    # Serialize with plugin registration, identity claims and customer
    # disconnect by taking the canonical PostgreSQL license lock first.
    client = await db.scalar(
        select(SoftwareLicense).where(SoftwareLicense.id == license_id).with_for_update()
    )
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    reason = payload.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="An operator reason is required.")
    site_url = payload.site_url.strip()
    if not site_url:
        raise HTTPException(status_code=422, detail="A WordPress site URL is required.")
    site = (await operational_db.execute(
        select(WordPressInstallation).where(
            WordPressInstallation.license_key == client.license_key,
            WordPressInstallation.site_url == site_url,
            WordPressInstallation.status == "active",
        ).with_for_update()
    )).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=404, detail="Active WordPress site not found for this client.")
    now = datetime.now(timezone.utc)
    site.status = "disconnected"
    site.disconnected_at = now
    await operational_db.execute(
        update(WordPressSiteLinkChallenge)
        .where(
            WordPressSiteLinkChallenge.license_key == client.license_key,
            WordPressSiteLinkChallenge.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    await operational_db.commit()
    await _write_admin_log(db, "client.wordpress_site_disconnected", "client", license_id, {
        "site_id": site.id,
        "site_url": site.site_url,
        "site_host": site.site_host,
        "reason": reason,
    })
    await db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "disconnected", "client_id": license_id, "site_id": site.id, "site_url": site.site_url}


@app.get("/api/v1/admin/clients/{license_id}/api-keys")
async def admin_list_client_api_keys(
    license_id: int,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    """Return key metadata for a selected client without exposing key secrets."""
    _require_admin_key(request)
    from sqlalchemy import select

    client = (await db.execute(
        select(SoftwareLicense).where(SoftwareLicense.id == license_id)
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    rows = (await db.execute(
        select(APIKey).where(APIKey.license_id == license_id)
        .order_by(APIKey.created_at.desc(), APIKey.id.desc()).limit(100)
    )).scalars().all()
    expires_at = client.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if not plan_features(client.tier)["direct_api_access"]:
        can_create_reason = "plan_not_eligible"
    elif expires_at is not None and expires_at <= datetime.now(timezone.utc):
        can_create_reason = "account_expired"
    elif not client.is_active:
        can_create_reason = "account_inactive"
    elif len(rows) >= 10:
        can_create_reason = "key_limit_reached"
    else:
        can_create_reason = "available"
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "client_id": license_id,
        "items": [
            {
                "id": item.id,
                "key_prefix": item.key_prefix,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in rows
        ],
        "limit": 100,
        "tier": client.tier,
        "direct_api_access": plan_features(client.tier)["direct_api_access"],
        "key_count": len(rows),
        "max_keys": 10,
        "can_create": can_create_reason == "available",
        "can_create_reason": can_create_reason,
    }


@app.post("/api/v1/admin/clients/{license_id}/api-keys", status_code=201)
async def admin_create_client_api_key(
    license_id: int,
    payload: AdminAPIKeyCreate,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    """Create a customer integration key as an explicitly authorized admin action."""
    _require_admin_key(request)
    from sqlalchemy import select, func as sql_func

    if payload.client_id != license_id:
        raise HTTPException(status_code=422, detail="Client ID in the path and body must match.")
    # Serialize admin-issued key creation on the owning license row as well;
    # otherwise parallel operator requests could bypass the account's 10-key cap.
    client = (await db.execute(
        select(SoftwareLicense).where(SoftwareLicense.id == license_id).with_for_update()
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    if not plan_features(client.tier)["direct_api_access"]:
        await db.rollback()
        raise HTTPException(
            status_code=403,
            detail="Direct API access is not included in this client's current plan.",
        )
    expires_at = client.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at is not None and expires_at <= datetime.now(timezone.utc):
        await db.rollback()
        raise HTTPException(status_code=402, detail="Client license is expired; renew before issuing an API key.")
    if not client.is_active:
        await db.rollback()
        raise HTTPException(status_code=403, detail="Client license is inactive; reactivate before issuing an API key.")
    current_count = int((await db.execute(
        select(sql_func.count(APIKey.id)).where(APIKey.license_id == license_id)
    )).scalar_one() or 0)
    if current_count >= 10:
        await db.rollback()
        raise HTTPException(status_code=409, detail="This account already has 10 API keys.")
    raw_key = "eaa_" + secrets.token_urlsafe(32)
    item = APIKey(
        license_id=license_id,
        api_key_hash=APIKey.hash_key(raw_key),
        key_prefix=raw_key[:10],
    )
    db.add(item)
    try:
        await db.flush()
        await _write_admin_log(db, "client.api_key_created", "client", license_id, {
            "api_key_id": item.id, "key_prefix": item.key_prefix, "label": payload.label,
        })
        await db.commit()
        await db.refresh(item)
    except Exception:
        await db.rollback()
        logger.error("Admin API key creation failed (client_id=%s)", license_id)
        raise HTTPException(status_code=503, detail="API key could not be created. Please retry.") from None
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {
        "id": item.id,
        "client_id": license_id,
        "key": raw_key,
        "key_prefix": item.key_prefix,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "warning": "Copy this key now. It cannot be retrieved again.",
    }


@app.delete("/api/v1/admin/clients/{license_id}/api-keys/{key_id}")
async def admin_revoke_client_api_key(
    license_id: int,
    key_id: int,
    payload: AdminAPIKeyRevoke,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    """Revoke one client API key with an auditable, account-scoped admin action."""
    _require_admin_key(request)
    from sqlalchemy import delete, select

    # Match API-key creation's license-first lock order. This serializes admin
    # revocation with key issuance and prevents concurrent duplicate revoke logs.
    client = (await db.execute(
        select(SoftwareLicense).where(SoftwareLicense.id == license_id).with_for_update()
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    item = (await db.execute(
        select(APIKey).where(APIKey.id == key_id, APIKey.license_id == license_id).with_for_update()
    )).scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=404, detail="API key not found for this client.")
    prefix = item.key_prefix
    await db.execute(delete(APIKey).where(APIKey.id == key_id, APIKey.license_id == license_id))
    await _write_admin_log(db, "client.api_key_revoked", "client", license_id, {
        "api_key_id": key_id, "key_prefix": prefix, "reason": payload.reason.strip(),
    })
    await db.commit()
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return {"status": "revoked", "client_id": license_id, "key_id": key_id}


@app.patch("/api/v1/admin/clients/{license_id}")
async def admin_update_client(license_id: int, payload: AdminClientUpdate, request: Request,
                              response: Response,
                              db: AsyncSession = Depends(get_async_db)):
    """Allow an authenticated operator to adjust a customer's entitlement and account status."""
    _require_admin_key(request)
    await _ensure_admin_tables(db)
    from sqlalchemy import select
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Provide at least one field to update.")
    if "client_name" in changes:
        value = (changes["client_name"] or "").strip()
        if not value or len(value) > 255:
            raise HTTPException(status_code=422, detail="Client name must be between 1 and 255 characters.")
        changes["client_name"] = value
    if "tier" in changes:
        value = (changes["tier"] or "").strip().lower()
        if not value or len(value) > 50 or not re.fullmatch(r"[a-z0-9_-]+", value):
            raise HTTPException(status_code=422, detail="Package tier identifier is invalid.")
        changes["tier"] = value
    if "max_monthly_audits" in changes:
        value = changes["max_monthly_audits"]
        if value is None or value < 1 or value > 10000000:
            raise HTTPException(status_code=422, detail="Monthly audit limit must be between 1 and 10,000,000.")
    if "expires_at" in changes and changes["expires_at"] is not None:
        if changes["expires_at"].tzinfo is None:
            changes["expires_at"] = changes["expires_at"].replace(tzinfo=timezone.utc)
    client = (await db.execute(
        select(SoftwareLicense).where(SoftwareLicense.id == license_id).with_for_update()
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    lifecycle_now = datetime.now(timezone.utc)
    previous_active = _license_is_current(client, lifecycle_now)
    audited_fields = ("client_name", "tier", "max_monthly_audits", "is_active", "expires_at")
    previous_values = {
        key: (getattr(client, key).isoformat() if isinstance(getattr(client, key), datetime) else getattr(client, key))
        for key in audited_fields
    }
    if "tier" in changes:
        package = (await db.execute(text("""
            SELECT monthly_audit_allowance, is_active
            FROM saas_plan_packages WHERE tier=:tier
        """), {"tier": changes["tier"]})).mappings().first()
        if package is None:
            raise HTTPException(status_code=422, detail="Select a package that exists in admin package management.")
        if not bool(package["is_active"]):
            raise HTTPException(status_code=422, detail="Cannot assign a deactivated package. Reactivate it first or choose an active package.")
        if "max_monthly_audits" not in changes:
            changes["max_monthly_audits"] = int(package["monthly_audit_allowance"])
    allowed = {"client_name", "tier", "max_monthly_audits", "is_active", "expires_at"}
    for key, value in changes.items():
        if key not in allowed:
            raise HTTPException(status_code=422, detail="Unsupported client update field.")
        setattr(client, key, value)
    # Route every direct suspend/reactivate transition through the same durable
    # lifecycle outbox used by account-wide admin actions. Without this record,
    # the canonical license changes but Hostinger customer status and browser
    # sessions can remain stale indefinitely.
    current_active = _license_is_current(client, lifecycle_now)
    if current_active != previous_active:
        db.add(CustomerLifecycleSyncOutbox(
            id=secrets.token_urlsafe(24),
            license_key=client.license_key,
            action="reactivate" if current_active else "suspend",
            status="pending",
            attempts=0,
            next_attempt_at=lifecycle_now,
            created_at=lifecycle_now,
        ))
    await db.commit()
    await db.refresh(client)
    current_values = {
        key: (getattr(client, key).isoformat() if isinstance(getattr(client, key), datetime) else getattr(client, key))
        for key in audited_fields
    }
    await _write_admin_log(db, "client.updated", "client", client.id, {
        "fields": sorted(changes),
        "previous": previous_values,
        "updated": current_values,
    })
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    # Deliberately log only the client ID and field names, never license keys or credentials.
    logger.info("Admin updated client account (client_id=%s, fields=%s)", client.id, ",".join(sorted(changes)))
    return {
        "status": "updated", "client": {
            "id": client.id, "client_name": client.client_name, "tier": client.tier,
            "is_active": bool(client.is_active), "monthly_limit": client.max_monthly_audits,
            "expires_at": client.expires_at.isoformat() if client.expires_at else None,
        }
    }