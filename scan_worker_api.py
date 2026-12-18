"""Authenticated Vercel cron entry point for the durable scan worker."""
import hmac
import os

from fastapi import APIRouter, Header, HTTPException, Query, Response
from sqlalchemy.exc import SQLAlchemyError

from scan_worker import process_scan_queue

router = APIRouter()


def _valid_worker_bearer_tokens(*, include_legacy: bool = False) -> list[str]:
    names = (
        ("CRON_SECRET", "SCAN_WORKER_TOKEN", "SCAN_WORKER_SECRET")
        if include_legacy else ("CRON_SECRET", "SCAN_WORKER_TOKEN")
    )
    valid_tokens = []
    for name in names:
        value = os.getenv(name, "").strip()
        if len(value.encode("utf-8")) >= 32:
            valid_tokens.append(value)
    return valid_tokens


@router.get("/api/v1/internal/scan-worker", include_in_schema=False)
async def run_legacy_scan_worker(
    authorization: str | None = Header(default=None),
):
    """Backward-compatible one-job scheduler endpoint for existing deployments."""
    expected_tokens = _valid_worker_bearer_tokens(include_legacy=True)
    supplied = authorization or ""
    if not expected_tokens:
        raise HTTPException(status_code=503, detail="Scan worker is not configured.")
    if not any(hmac.compare_digest(supplied, f"Bearer {token}") for token in expected_tokens):
        raise HTTPException(status_code=401, detail="Unauthorized.")
    try:
        return await process_scan_queue(max_jobs=1)
    except (RuntimeError, SQLAlchemyError):
        # Keep database connection/pool/driver failures retryable to the external
        # scheduler without exposing provider or connection details.
        raise HTTPException(status_code=503, detail="Scan worker database is unavailable.") from None


@router.post("/internal/scan-worker/run")
async def run_scan_worker(
    response: Response,
    max_jobs: int = Query(10, ge=1, le=10),
    authorization: str | None = Header(default=None),
):
    response.headers["Cache-Control"] = "no-store"
    # Vercel Cron sends Authorization: Bearer <CRON_SECRET> automatically.
    # SCAN_WORKER_TOKEN remains supported for controlled non-Vercel invocations.
    expected_tokens = _valid_worker_bearer_tokens()
    if not expected_tokens:
        raise HTTPException(status_code=503, detail="Scan worker is not configured.")
    supplied = authorization or ""
    if not any(hmac.compare_digest(supplied, f"Bearer {token}") for token in expected_tokens):
        raise HTTPException(status_code=401, detail="Unauthorized.")
    try:
        return await process_scan_queue(max_jobs=max_jobs)
    except (RuntimeError, SQLAlchemyError):
        # Keep database connection/pool/driver failures retryable to the external
        # scheduler without exposing provider or connection details.
        raise HTTPException(status_code=503, detail="Scan worker database is unavailable.") from None
