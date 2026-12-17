from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import main


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return self.rows


class _RecoveryDB:
    def __init__(self, rows=()):
        self.rows = list(rows)

    async def execute(self, statement):
        return _Rows(self.rows)


@pytest.mark.asyncio
async def test_subscription_updated_past_due_attention_is_cleared_after_verified_recovery():
    now = datetime.now(timezone.utc)
    failure = SimpleNamespace(
        event_id="evt-past-due",
        status="subscription_updated_past_due",
        subscription_id="sub-recovered",
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
    )
    recovery = SimpleNamespace(
        event_id="evt-recovered",
        status="subscription_updated_active",
        subscription_id="sub-recovered",
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(hours=1),
    )

    visible = await main._filter_recovered_billing_attention_events(
        [failure],
        _RecoveryDB([recovery]),
        _RecoveryDB(),
    )

    assert visible == []


@pytest.mark.asyncio
async def test_subscription_updated_past_due_attention_remains_without_later_recovery():
    now = datetime.now(timezone.utc)
    failure = SimpleNamespace(
        event_id="evt-past-due-open",
        status="subscription_updated_past_due",
        subscription_id="sub-still-past-due",
        created_at=now,
        updated_at=now,
    )

    visible = await main._filter_recovered_billing_attention_events(
        [failure],
        _RecoveryDB(),
        _RecoveryDB(),
    )

    assert visible == [failure]


def test_admin_operations_includes_subscription_updated_past_due_in_attention_counts():
    import inspect

    source = inspect.getsource(main.admin_operations)

    assert '"subscription_updated_past_due"' in source
    assert '"subscription_updated_past_due_events": billing_attention_counts["subscription_updated_past_due"]' in source


@pytest.mark.parametrize(
    "status",
    ["active", "trialing", "paused", "past_due", "canceled", "cancelled"],
)
def test_paddle_subscription_status_recognizes_supported_provider_states(status):
    assert main._is_supported_paddle_subscription_status(status)


@pytest.mark.parametrize(
    "status",
    ["", "unknown", "incomplete_expired", None, 123, True],
)
def test_paddle_subscription_status_rejects_unknown_or_malformed_states(status):
    assert not main._is_supported_paddle_subscription_status(status)


def test_unknown_paddle_subscription_status_cannot_mutate_entitlements():
    import inspect

    source = inspect.getsource(main.paddle_webhook)
    assert "status_supported = _is_supported_paddle_subscription_status(provider_status)" in source
    assert "elif status_supported:" in source
    assert 'event_status = "subscription_update_unrecognized_status"' in source
    assert '"unrecognized_subscription_status_ignored"' in source


def test_admin_operations_surfaces_unknown_paddle_subscription_states():
    import inspect

    source = inspect.getsource(main.admin_operations)
    assert '"subscription_update_unrecognized_status"' in source
    assert '"subscription_unrecognized_status_events": billing_attention_counts["subscription_update_unrecognized_status"]' in source



@pytest.mark.asyncio
async def test_unrecognized_subscription_status_attention_clears_after_later_verified_recovery():
    now = datetime.now(timezone.utc)
    unknown = SimpleNamespace(
        event_id="evt-unknown-status",
        status="subscription_update_unrecognized_status",
        subscription_id="sub-status-recovered",
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
    )
    recovery = SimpleNamespace(
        event_id="evt-known-status",
        status="subscription_updated_active",
        subscription_id="sub-status-recovered",
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(hours=1),
    )

    visible = await main._filter_recovered_billing_attention_events(
        [unknown],
        _RecoveryDB([recovery]),
        _RecoveryDB(),
    )

    assert visible == []


@pytest.mark.asyncio
async def test_unrecognized_subscription_status_attention_remains_without_later_recovery():
    now = datetime.now(timezone.utc)
    unknown = SimpleNamespace(
        event_id="evt-unknown-status-open",
        status="subscription_update_unrecognized_status",
        subscription_id="sub-status-open",
        created_at=now,
        updated_at=now,
    )

    visible = await main._filter_recovered_billing_attention_events(
        [unknown],
        _RecoveryDB(),
        _RecoveryDB(),
    )

    assert visible == [unknown]



def test_admin_operations_exposes_bounded_billing_mirror_retry_queue():
    import inspect

    source = inspect.getsource(main.admin_operations)

    assert '"billing_mirror_pending_events": billing_mirror_pending_count' in source
    assert '"billing_mirror_due_events": billing_mirror_due_count' in source
    assert '"billing_mirror_sync_events"' in source
    assert ".limit(50)" in source
    assert 'BillingMirrorSyncOutbox.status == "pending"' in source



@pytest.mark.asyncio
async def test_unknown_subscription_status_is_included_in_stale_event_ordering_query():
    from sqlalchemy.dialects import postgresql

    class _ScalarResult:
        def scalar_one_or_none(self):
            return None

    class _CaptureDB:
        statement = None

        async def execute(self, statement):
            self.statement = statement
            return _ScalarResult()

    db = _CaptureDB()
    await main._latest_paddle_subscription_lifecycle_event(db, "sub-unknown-state")
    compiled = db.statement.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"render_postcompile": True},
    )

    assert "payment_webhook_events.status IN" in str(compiled)
    assert "subscription_update_unrecognized_status" in compiled.params.values()



def test_admin_payment_event_total_uses_streamed_sorted_union():
    import inspect
    import main

    source = inspect.getsource(main.admin_payment_events)
    assert "db.stream_scalars(" in source
    assert "operational_db.stream_scalars(" in source
    assert "_count_sorted_billing_event_id_union(" in source
    assert "pg_ids_statement.order_by(PaymentWebhookEvent.event_id.asc())" in source
    assert "host_ids_statement.order_by(CustomerBillingEvent.event_id.asc())" in source
    assert "await host_id_stream.close()" in source
    assert "await pg_id_stream.close()" in source
    assert "set((await db.execute(pg_ids_statement)).scalars().all())" not in source
    assert "set((await operational_db.execute(host_ids_statement)).scalars().all())" not in source


@pytest.mark.asyncio
async def test_paddle_subscription_license_conflict_lookup_is_limited_to_two_rows():
    from fastapi import HTTPException
    from sqlalchemy.dialects import postgresql

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return ["license-a", "license-b"]

    class _CaptureDB:
        statement = None

        async def execute(self, statement):
            self.statement = statement
            return _Result()

    db = _CaptureDB()
    with pytest.raises(HTTPException) as error:
        await main._get_paddle_subscription_license_event(db, "sub-many-licenses")

    assert error.value.status_code == 409
    compiled = db.statement.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"render_postcompile": True},
    )
    assert "LIMIT" in str(compiled).upper()
    assert 2 in compiled.params.values()


def test_paddle_checkout_legacy_duplicate_detection_fetches_at_most_two_license_ids():
    import inspect

    source = inspect.getsource(main.create_paddle_checkout)
    start = source.index("legacy_ids =")
    end = source.index("if len(legacy_ids) > 1:", start)
    lookup = source[start:end]
    assert ".distinct().limit(2)" in lookup
    assert "legacy_ids = (await db.execute(" in lookup



def test_billing_attention_recovery_queries_only_latest_event_per_subscription():
    import inspect

    source = inspect.getsource(main._filter_recovered_billing_attention_events)
    assert "sql_func.row_number().over(" in source
    assert "partition_by=PaymentWebhookEvent.subscription_id" in source
    assert "partition_by=CustomerBillingEvent.subscription_id" in source
    assert "pg_ranked_recoveries.c.recovery_rank == 1" in source
    assert "host_ranked_recoveries.c.recovery_rank == 1" in source
    assert "PaymentWebhookEvent.created_at.desc()" in source
    assert "CustomerBillingEvent.created_at.desc()" in source
    assert "updated_at.desc()" not in source
    assert ".scalars().all()" not in source


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "incoming_event_id, expected_stale",
    [
        ("evt_older", True),
        ("evt_same", True),
        ("evt_znewer", False),
    ],
)
async def test_equal_timestamp_subscription_events_use_event_id_tie_break(
    incoming_event_id, expected_stale
):
    timestamp = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
    latest = SimpleNamespace(
        event_id="evt_same",
        updated_at=timestamp,
        created_at=timestamp,
    )

    class _LatestLifecycleDB:
        async def execute(self, statement):
            class _Result:
                def scalar_one_or_none(self):
                    return latest
            return _Result()

    assert await main._paddle_subscription_event_is_stale(
        _LatestLifecycleDB(),
        "sub-equal-time",
        timestamp,
        incoming_event_id,
    ) is expected_stale



@pytest.mark.asyncio
async def test_email_delivery_retry_does_not_make_old_payment_look_like_new_recovery():
    now = datetime.now(timezone.utc)
    failure = SimpleNamespace(
        event_id="evt-renewal-failed",
        status="payment_failed",
        subscription_id="sub-email-retry",
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
    )
    # The original successful purchase happened before the failed renewal, but
    # its license email was retried afterward and therefore has a newer updated_at.
    old_purchase_email_retry = SimpleNamespace(
        event_id="evt-original-purchase",
        status="delivered",
        subscription_id="sub-email-retry",
        created_at=now - timedelta(days=30),
        updated_at=now - timedelta(minutes=5),
    )

    visible = await main._filter_recovered_billing_attention_events(
        [failure],
        _RecoveryDB([old_purchase_email_retry]),
        _RecoveryDB(),
    )

    assert visible == [failure]


@pytest.mark.asyncio
async def test_later_successful_transaction_still_clears_payment_failure_attention():
    now = datetime.now(timezone.utc)
    failure = SimpleNamespace(
        event_id="evt-renewal-failed",
        status="payment_failed",
        subscription_id="sub-real-recovery",
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
    )
    later_success = SimpleNamespace(
        event_id="evt-renewal-success",
        status="delivered",
        subscription_id="sub-real-recovery",
        created_at=now - timedelta(hours=1),
        updated_at=now,
    )

    visible = await main._filter_recovered_billing_attention_events(
        [failure],
        _RecoveryDB([later_success]),
        _RecoveryDB(),
    )

    assert visible == []


def test_completed_paddle_transactions_store_provider_occurrence_time():
    import inspect

    source = inspect.getsource(main.paddle_webhook)
    transaction_block = source[source.index('if event_type != "transaction.completed":'):]

    # Canceled late transactions, successful renewals and initial purchases all
    # represent provider events; their immutable chronology must not be email time.
    assert transaction_block.count("created_at=occurred_at") >= 3
    assert transaction_block.count("updated_at=occurred_at") >= 3

def test_paddle_subscription_ordering_uses_immutable_provider_timestamp():
    import inspect

    linked_query = inspect.getsource(main._get_paddle_subscription_license_event)
    latest_query = inspect.getsource(main._latest_paddle_subscription_lifecycle_event)
    stale_check = inspect.getsource(main._paddle_subscription_event_is_stale)

    # Verified email changes update PaymentWebhookEvent.updated_at. They must
    # not make an older Paddle lifecycle event appear newer than a later event.
    for query in (linked_query, latest_query):
        assert ".order_by(\n            PaymentWebhookEvent.created_at.desc()," in query
        assert "PaymentWebhookEvent.event_id.desc()" in query
        assert "PaymentWebhookEvent.updated_at.desc()" not in query
    assert "latest.created_at" in stale_check
    assert "latest.updated_at" not in stale_check
    assert "latest_order = (" in stale_check
