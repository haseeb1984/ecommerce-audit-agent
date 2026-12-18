import hashlib
import hmac
import json
import time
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


class FakeWebhookSession:
    def __init__(self, license_obj=None):
        self.license_obj = license_obj
        self.licenses = [license_obj] if license_obj is not None else []
        self.pending_licenses = []
        self.events = []
        self.pending = []
        self.commits = 0

    async def execute(self, statement):
        compiled = statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"render_postcompile": True},
        )
        sql = str(compiled).lower()
        params = compiled.params
        if "update payment_webhook_events" in sql:
            event_id = next(
                (value for name, value in params.items() if "event_id" in name),
                None,
            )
            event = next(
                (item for item in self.events if item.event_id == event_id),
                None,
            )
            if event is not None:
                updated_at = event.updated_at
                if updated_at is not None and updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=timezone.utc)
                stale_claim = (
                    event.status == "email_sending"
                    and updated_at is not None
                    and updated_at < datetime.now(timezone.utc) - timedelta(minutes=5)
                )
                if event.status == "email_pending" or stale_claim:
                    event.status = "email_sending"
                    event.updated_at = datetime.now(timezone.utc)
                    return ScalarResult(event_id)
            return ScalarResult(None)
        if "from software_licenses" in sql:
            license_id = next(
                (value for name, value in params.items() if name.startswith("id_")),
                None,
            )
            return ScalarResult(next(
                (item for item in self.licenses if item.id == license_id),
                None,
            ))
        if "from payment_webhook_events" in sql:
            event_id = next(
                (value for name, value in params.items() if "event_id" in name),
                None,
            )
            transaction_id = next(
                (value for name, value in params.items() if "transaction_id" in name),
                None,
            )
            subscription_id = next(
                (value for name, value in params.items() if "subscription_id" in name),
                None,
            )
            statuses = [
                value for name, value in params.items() if "status" in name
            ]
            if event_id is not None:
                match = next(
                    (event for event in self.events if event.event_id == event_id),
                    None,
                )
            elif transaction_id is not None:
                match = next(
                    (
                        event for event in self.events
                        if event.transaction_id == transaction_id
                        and event.status in statuses
                    ),
                    None,
                )
            elif subscription_id is not None:
                match = next(
                    (
                        event for event in self.events
                        if event.subscription_id == subscription_id
                        and event.status in statuses
                    ),
                    None,
                )
            else:
                match = None
            return ScalarResult(match)
        raise AssertionError(f"Unexpected webhook query: {sql}")

    def add(self, event):
        if isinstance(event, main.SoftwareLicense):
            event.id = event.id or 404
            self.pending_licenses.append(event)
        else:
            self.pending.append(event)

    async def flush(self):
        return None

    async def commit(self):
        self.licenses.extend(self.pending_licenses)
        self.pending_licenses.clear()
        self.events.extend(self.pending)
        self.pending.clear()
        self.commits += 1


def _signed_request(monkeypatch, event):
    secret = "mocked-webhook-secret"
    timestamp = int(time.time())
    body = json.dumps(event, separators=(",", ":")).encode()
    digest = hmac.new(
        secret.encode(),
        str(timestamp).encode() + b":" + body,
        hashlib.sha256,
    ).hexdigest()
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", secret)

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({
        "type": "http",
        "method": "POST",
        "path": "/api/v1/billing/paddle-webhook",
        "headers": [
            (b"content-type", b"application/json"),
            (b"paddle-signature", f"ts={timestamp};h1={digest}".encode()),
            (b"content-length", str(len(body)).encode()),
        ],
    }, receive)


def _failure_event(event_id):
    return {
        "event_id": event_id,
        "event_type": "transaction.payment_failed",
        "occurred_at": "2026-12-18T00:00:00Z",
        "data": {
            "id": "txn-failed-once",
            "subscription_id": "sub-account-b",
            "customer_id": "paddle-customer-untrusted",
            "customer": {"email": "untrusted@example.test"},
        },
    }


def _linked_purchase():
    return SimpleNamespace(
        license_id=202,
        recipient_email="owner-b@example.test",
        paddle_customer_id="paddle-customer-b",
    )


def _completed_transaction(event_id):
    return {
        "event_id": event_id,
        "event_type": "transaction.completed",
        "occurred_at": "2026-12-18T00:00:00Z",
        "data": {
            "id": "txn-new-purchase",
            "status": "completed",
            "customer": {
                "email": "new-owner@example.test",
                "name": "New Owner",
            },
            "custom_data": {"license_tier": "starter"},
            "items": [{"price": {"id": "pri_starter"}}],
        },
    }


def _patch_webhook_side_effects(monkeypatch, linked_event):
    async def no_op(*_args, **_kwargs):
        return None

    async def find_linked(_db, _subscription_id):
        return linked_event()

    monkeypatch.setattr(main, "_lock_paddle_webhook_resource", no_op)
    monkeypatch.setattr(main, "_get_paddle_subscription_license_event", find_linked)
    monkeypatch.setattr(main, "_sync_billing_event_to_hostinger", no_op)
    monkeypatch.setattr(main, "_record_operation_event", no_op)


@pytest.mark.asyncio
async def test_payment_failure_webhook_is_idempotent_and_stays_with_linked_account(monkeypatch):
    db = FakeWebhookSession()
    _patch_webhook_side_effects(monkeypatch, _linked_purchase)

    first = await main.paddle_webhook(
        _signed_request(monkeypatch, _failure_event("evt-failure-a")),
        db=db,
    )
    duplicate = await main.paddle_webhook(
        _signed_request(monkeypatch, _failure_event("evt-failure-a")),
        db=db,
    )

    assert first == {
        "status": "payment_failed",
        "event_id": "evt-failure-a",
        "license_id": 202,
    }
    assert duplicate == {"status": "already_processed", "event_id": "evt-failure-a"}
    assert len(db.events) == 1
    assert db.commits == 1
    saved = db.events[0]
    assert saved.license_id == 202
    assert saved.recipient_email == "owner-b@example.test"
    assert saved.paddle_customer_id == "paddle-customer-untrusted"


@pytest.mark.asyncio
async def test_failure_notification_retries_after_subscription_link_becomes_available(monkeypatch):
    db = FakeWebhookSession()
    linked = {"event": None}
    _patch_webhook_side_effects(monkeypatch, lambda: linked["event"])
    event = _failure_event("evt-unlinked-failure")

    with pytest.raises(HTTPException) as raised:
        await main.paddle_webhook(_signed_request(monkeypatch, event), db=db)
    assert raised.value.status_code == 503
    assert db.events == []
    assert db.commits == 0

    linked["event"] = _linked_purchase()
    result = await main.paddle_webhook(_signed_request(monkeypatch, event), db=db)

    assert result["status"] == "payment_failed"
    assert len(db.events) == 1
    assert db.events[0].license_id == 202


@pytest.mark.asyncio
async def test_distinct_failure_event_ids_for_same_transaction_do_not_duplicate_history(monkeypatch):
    db = FakeWebhookSession()
    _patch_webhook_side_effects(monkeypatch, _linked_purchase)

    first = await main.paddle_webhook(
        _signed_request(monkeypatch, _failure_event("evt-failure-first")),
        db=db,
    )
    second = await main.paddle_webhook(
        _signed_request(monkeypatch, _failure_event("evt-failure-redelivery")),
        db=db,
    )

    assert first["status"] == "payment_failed"
    assert second == {
        "status": "already_processed",
        "event_id": "evt-failure-first",
    }
    assert len(db.events) == 1
    assert db.commits == 1


@pytest.mark.asyncio
async def test_subscription_cancellation_is_idempotent_and_revokes_linked_license(monkeypatch):
    license_obj = SimpleNamespace(
        id=202,
        is_active=True,
        expires_at=None,
    )
    db = FakeWebhookSession(license_obj)
    _patch_webhook_side_effects(monkeypatch, _linked_purchase)

    async def current_event(_db, _subscription_id, _occurred_at, _event_id):
        return False

    def no_projection(*_args, **_kwargs):
        return None

    monkeypatch.setattr(main, "_paddle_subscription_event_is_stale", current_event)
    monkeypatch.setattr(main, "_queue_customer_lifecycle_projection", no_projection)
    cancellation = {
        "event_id": "evt-subscription-canceled",
        "event_type": "subscription.canceled",
        "occurred_at": "2026-12-18T00:00:00Z",
        "data": {"id": "sub-account-b"},
    }

    result = await main.paddle_webhook(_signed_request(monkeypatch, cancellation), db=db)
    replay = await main.paddle_webhook(_signed_request(monkeypatch, cancellation), db=db)

    assert result == {
        "status": "cancellation_applied",
        "event_id": "evt-subscription-canceled",
    }
    assert replay == {
        "status": "already_canceled",
        "event_id": "evt-subscription-canceled",
    }
    assert license_obj.is_active is False
    assert len(db.events) == 1
    assert db.events[0].status == "subscription_canceled"
    assert db.commits == 1


@pytest.mark.asyncio
async def test_delayed_resume_cannot_reactivate_a_canceled_subscription(monkeypatch):
    license_obj = SimpleNamespace(id=202, is_active=False, expires_at=None)
    db = FakeWebhookSession(license_obj)
    db.events.append(SimpleNamespace(
        event_id="evt-canceled",
        status="subscription_canceled",
        subscription_id="sub-account-b",
    ))
    _patch_webhook_side_effects(monkeypatch, _linked_purchase)

    async def current_event(_db, _subscription_id, _occurred_at, _event_id):
        return False

    monkeypatch.setattr(main, "_paddle_subscription_event_is_stale", current_event)
    resumed = {
        "event_id": "evt-delayed-resume",
        "event_type": "subscription.resumed",
        "occurred_at": "2026-12-18T00:01:00Z",
        "data": {"id": "sub-account-b"},
    }

    result = await main.paddle_webhook(_signed_request(monkeypatch, resumed), db=db)

    assert result == {
        "status": "ignored_after_cancellation",
        "event_id": "evt-delayed-resume",
    }
    assert license_obj.is_active is False
    assert len(db.pending) == 0
    assert db.commits == 0


@pytest.mark.asyncio
async def test_license_delivery_failure_retries_without_duplicate_provisioning(monkeypatch):
    db = FakeWebhookSession()
    _patch_webhook_side_effects(monkeypatch, _linked_purchase)
    sent = []

    async def payment_plans(_db, active_only=False):
        assert active_only is False
        return [{
            "tier": "starter",
            "price_id": "pri_starter",
            "monthly_audit_allowance": 25,
        }]

    async def fake_to_thread(function, *args):
        assert function is main._send_license_email
        sent.append(args)
        if len(sent) == 1:
            raise RuntimeError("mock SMTP outage")
        return None

    monkeypatch.setattr(main, "_db_payment_plans", payment_plans)
    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)
    event = _completed_transaction("evt-purchase-delivery")

    with pytest.raises(HTTPException) as raised:
        await main.paddle_webhook(_signed_request(monkeypatch, event), db=db)
    assert raised.value.status_code == 502
    assert len(db.licenses) == 1
    assert len(db.events) == 1
    assert db.events[0].status == "email_pending"

    result = await main.paddle_webhook(_signed_request(monkeypatch, event), db=db)

    assert result == {
        "status": "provisioned",
        "event_id": "evt-purchase-delivery",
    }
    assert len(db.licenses) == 1
    assert len(db.events) == 1
    assert db.events[0].status == "delivered"
    assert sent[0] == sent[1]


@pytest.mark.asyncio
async def test_stale_email_sending_claim_is_recovered_after_worker_failure(monkeypatch):
    license_obj = SimpleNamespace(
        id=404,
        license_key="mock-license-key",
        tier="starter",
        max_monthly_audits=25,
    )
    db = FakeWebhookSession(license_obj)
    db.events.append(SimpleNamespace(
        event_id="evt-stale-delivery",
        status="email_sending",
        license_id=license_obj.id,
        recipient_email="new-owner@example.test",
        transaction_id="txn-new-purchase",
        subscription_id=None,
        paddle_customer_id=None,
        updated_at=datetime.now(timezone.utc) - timedelta(minutes=6),
    ))
    _patch_webhook_side_effects(monkeypatch, _linked_purchase)

    async def payment_plans(_db, active_only=False):
        return [{
            "tier": "starter",
            "price_id": "pri_starter",
            "monthly_audit_allowance": 25,
        }]

    async def fake_to_thread(function, *args):
        assert function is main._send_license_email
        return None

    monkeypatch.setattr(main, "_db_payment_plans", payment_plans)
    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    result = await main.paddle_webhook(
        _signed_request(monkeypatch, _completed_transaction("evt-stale-delivery")),
        db=db,
    )

    assert result == {"status": "provisioned", "event_id": "evt-stale-delivery"}
    assert len(db.licenses) == 1
    assert len(db.events) == 1
    assert db.events[0].status == "delivered"


@pytest.mark.asyncio
async def test_billing_mirror_outage_after_license_commit_recovers_on_webhook_retry(monkeypatch):
    db = FakeWebhookSession()
    _patch_webhook_side_effects(monkeypatch, _linked_purchase)
    sync_attempts = []
    email_attempts = []

    async def flaky_sync(_db, event_id):
        sync_attempts.append(event_id)
        if len(sync_attempts) == 1:
            raise RuntimeError("mock Hostinger mirror outage")
        return True

    async def payment_plans(_db, active_only=False):
        return [{
            "tier": "starter",
            "price_id": "pri_starter",
            "monthly_audit_allowance": 25,
        }]

    async def fake_to_thread(function, *args):
        assert function is main._send_license_email
        email_attempts.append(args)
        return None

    monkeypatch.setattr(main, "_sync_billing_event_to_hostinger", flaky_sync)
    monkeypatch.setattr(main, "_db_payment_plans", payment_plans)
    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)
    event = _completed_transaction("evt-mirror-outage")

    with pytest.raises(RuntimeError, match="mock Hostinger mirror outage"):
        await main.paddle_webhook(_signed_request(monkeypatch, event), db=db)
    assert len(db.licenses) == 1
    assert len(db.events) == 1
    assert db.events[0].status == "email_pending"
    assert email_attempts == []

    result = await main.paddle_webhook(_signed_request(monkeypatch, event), db=db)

    assert result == {"status": "provisioned", "event_id": "evt-mirror-outage"}
    assert len(db.licenses) == 1
    assert len(db.events) == 1
    assert db.events[0].status == "delivered"
    assert len(email_attempts) == 1
