"""Shared owner-managed report and evidence retention policy."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hostinger_models import PlatformSetting


def report_retention_days_from_environment() -> int:
    raw_value = os.getenv("REPORT_RETENTION_DAYS", "7").strip()
    try:
        days = int(raw_value)
    except (TypeError, ValueError):
        raise RuntimeError("REPORT_RETENTION_DAYS must be an integer.") from None
    if not 1 <= days <= 3650:
        raise RuntimeError("REPORT_RETENTION_DAYS must be between 1 and 3650.")
    return days


async def get_report_retention_days(operational_db: AsyncSession) -> int:
    setting = (await operational_db.execute(
        select(PlatformSetting).where(PlatformSetting.setting_key == "report_retention_days")
    )).scalar_one_or_none()
    if setting is None:
        return report_retention_days_from_environment()
    try:
        days = int(setting.setting_value)
    except (TypeError, ValueError):
        raise RuntimeError("Stored report_retention_days setting is invalid.") from None
    if not 1 <= days <= 3650:
        raise RuntimeError("Stored report_retention_days setting is outside the supported range.")
    return days


def retention_expiry(created_at: datetime, retention_days: int) -> datetime:
    normalized = created_at.replace(tzinfo=timezone.utc) if created_at.tzinfo is None else created_at
    return normalized + timedelta(days=retention_days)
