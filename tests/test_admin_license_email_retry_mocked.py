from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from starlette.requests import Request

import main


class ScalarResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class FakeAdminSession:
    def __init__(self, event, license_obj):
        self.event = event
        self.license_obj = license_obj
        self.execute_calls = 0
        self.commits = 0

    async def execute(self, statement):
        self.execute_calls += 1
        compiled = statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"render_postcompile": True},
        )
        sql = str(compiled).lower()
        params = compiled.params
        if "from payment_webhook_events" in sql:
            return ScalarResult(self.event)
        if "from software_licenses" in sql:
            license_id = next(
                (value for name, value in params.items() if name.startswith("id_")),
                None,
            )
            if self.license_obj is not None and self.license_obj.id == license_id:
                return ScalarResult(self.license_obj)
            return ScalarResult(None)
        raise AssertionError(f"Unexpected admin retry query: {sql}")

    async def commit(self):
        self.commits += 1


def _request(admin_key):
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request({
        "type": "http",
        "method": "POST",
        "path": "/api/v1/admin/payment-events/evt-admin-retry/retry-email",
        "headers": [(b"x-admin-key", admin_key.encode())],
    }, receive)


def _event(status="email_pending", updated_at=None):
    return SimpleNamespace(
        event_id="evt-admin-retry",
        status=status,
        recipient_email="owner@example.test",
        license_id=404,
        updated_at=updated_at or datetime.now(timezone.utc),
    )


def _license():
    return SimpleNamespace(
        id=404,
        license_key="mock-license-key",
        tier="starter",
        max_monthly_audits=25,
    )


def _patch_admin_retry(monkeypatch):
    logs = []

    async def no_op(*_args, **_kwargs):
        return None

    async def write_log(_db, action, entity_type, entity_id, details):
        logs.append((action, entity_type, entity_id, details))

    monkeypatch.setattr(main, "_ensure_admin_tables", no_op)
    monkeypatch.setattr(main, "_sync_billing_event_to_hostinger", no_op)
    monkeypatch.setattr(main, "_write_admin_log", write_log)
    return logs


@pytest.mark.asyncio
async def test_license_email_retry_requires_admin_auth_before_database_access(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "expected-admin-key")
    db = FakeAdminSession(_event(), _license())
    _patch_admin_retry(monkeypatch)

    with pytest.raises(HTTPException) as raised:
        await main.admin_retry_license_email(
            "evt-admin-retry",
            _request("wrong-admin-key"),
            db=db,
        )

    assert raised.value.status_code == 403
    assert db.execute_calls == 0
    assert db.commits == 0


@pytest.mark.asyncio
async def test_license_email_retry_rejects_non_delivery_billing_events(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "expected-admin-key")
    db = FakeAdminSession(_event(status="payment_failed"), _license())
    _patch_admin_retry(monkeypatch)
    sends = []

    async def fake_to_thread(function, *args):
        sends.append((function, args))

    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    with pytest.raises(HTTPException) as raised:
        await main.admin_retry_license_email(
            "evt-admin-retry",
            _request("expected-admin-key"),
            db=db,
        )

    assert raised.value.status_code == 409
    assert sends == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_license_email_retry_resets_failed_send_and_records_success(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "expected-admin-key")
    event = _event()
    db = FakeAdminSession(event, _license())
    logs = _patch_admin_retry(monkeypatch)
    sends = []

    async def fake_to_thread(function, *args):
        assert function is main._send_license_email
        sends.append(args)
        if len(sends) == 1:
            raise RuntimeError("mock SMTP outage")

    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    with pytest.raises(HTTPException) as raised:
        await main.admin_retry_license_email(
            "evt-admin-retry",
            _request("expected-admin-key"),
            db=db,
        )

    assert raised.value.status_code == 502
    assert event.status == "email_pending"

    result = await main.admin_retry_license_email(
        "evt-admin-retry",
        _request("expected-admin-key"),
        db=db,
    )

    assert result == {"status": "delivered", "event_id": "evt-admin-retry"}
    assert event.status == "delivered"
    assert sends[0] == sends[1]
    assert logs == [(
        "payment.license_email_retried",
        "payment_event",
        "evt-admin-retry",
        {"license_id": 404, "delivery_status": "delivered"},
    )]


@pytest.mark.asyncio
async def test_license_email_retry_recovers_stale_claim_but_rejects_fresh_claim(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "expected-admin-key")
    _patch_admin_retry(monkeypatch)
    sends = []

    async def fake_to_thread(function, *args):
        assert function is main._send_license_email
        sends.append(args)

    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)
    stale = _event(
        status="email_sending",
        updated_at=datetime.now(timezone.utc) - timedelta(minutes=11),
    )
    stale_db = FakeAdminSession(stale, _license())

    result = await main.admin_retry_license_email(
        "evt-admin-retry",
        _request("expected-admin-key"),
        db=stale_db,
    )

    assert result == {"status": "delivered", "event_id": "evt-admin-retry"}
    assert stale.status == "delivered"

    fresh = _event(
        status="email_sending",
        updated_at=datetime.now(timezone.utc) - timedelta(minutes=2),
    )
    fresh_db = FakeAdminSession(fresh, _license())

    with pytest.raises(HTTPException) as raised:
        await main.admin_retry_license_email(
            "evt-admin-retry",
            _request("expected-admin-key"),
            db=fresh_db,
        )

    assert raised.value.status_code == 409
    assert len(sends) == 1
