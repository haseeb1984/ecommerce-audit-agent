import inspect

from sqlalchemy.dialects import postgresql

import main


def test_completed_transaction_lookup_is_scoped_to_paid_transaction_states():
    statement = main._paddle_completed_transaction_event_query("txn-paid")
    compiled = statement.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"render_postcompile": True},
    )
    sql = str(compiled).lower()

    assert "payment_webhook_events.transaction_id =" in sql
    assert "payment_webhook_events.license_id is not null" in sql
    assert "payment_webhook_events.status in" in sql
    assert "payment_webhook_events.created_at desc" in sql
    assert "payment_webhook_events.event_id desc" in sql
    assert "txn-paid" in compiled.params.values()
    assert {"delivered", "email_pending", "email_sending", "subscription_renewed"}.issubset(
        set(compiled.params.values())
    )


def test_subscription_linked_delayed_failure_checks_completed_transaction_before_insert():
    source = inspect.getsource(main.paddle_webhook)
    failure_start = source.index(
        'if event_type in {"transaction.payment_failed", "transaction.past_due", "subscription.past_due"}:'
    )
    failure_end = source.index(
        "# Keep non-cancellation subscription state transitions", failure_start
    )
    failure_branch = source[failure_start:failure_end]
    subscription_path = failure_branch[
        failure_branch.index("if subscription_id:"):
        failure_branch.index("elif is_transaction_failure and failed_transaction_id:")
    ]

    lookup = subscription_path.index(
        "_paddle_completed_transaction_event_query(failed_transaction_id)"
    )
    ignored_return = subscription_path.index(
        '"status": "ignored_after_transaction_completion"'
    )
    event_insert = failure_branch.index("db.add(PaymentWebhookEvent(")

    assert lookup < ignored_return < event_insert

def test_transaction_webhook_deduplication_uses_immutable_provider_ordering():
    source = inspect.getsource(main.paddle_webhook)

    # Customer email identity sync updates updated_at on historical payment
    # events. The two remaining transaction-history queries in this handler
    # must use immutable provider occurrence time and a stable event ID tie-break.
    # Successful-transaction deduplication is centralized in the separately
    # tested _paddle_completed_transaction_event_query helper.
    assert source.count(
        "PaymentWebhookEvent.created_at.desc(), PaymentWebhookEvent.event_id.desc()"
    ) >= 2
    assert (
        ".order_by(PaymentWebhookEvent.updated_at.desc(), "
        "PaymentWebhookEvent.created_at.desc())"
    ) not in source
    assert (
        ".order_by(PaymentWebhookEvent.updated_at.desc())"
    ) not in source[source.index("async def paddle_webhook"):]

def test_earlier_failure_does_not_suppress_later_successful_transaction():
    source = inspect.getsource(main.paddle_webhook)
    subscription_renewal_start = source.index("prior_renewal =")
    subscription_renewal_end = source.index("renewal_now =", subscription_renewal_start)
    subscription_renewal_lookup = source[subscription_renewal_start:subscription_renewal_end]

    generic_dedup_start = source.index("prior_transaction_event =", source.index("Paddle retries normally reuse event_id"))
    generic_dedup_end = source.index("if prior_transaction_event is not None:", generic_dedup_start)
    generic_dedup_lookup = source[generic_dedup_start:generic_dedup_end]

    assert "_paddle_completed_transaction_event_query(transaction_id)" in subscription_renewal_lookup
    assert "_paddle_completed_transaction_event_query(transaction_id)" in generic_dedup_lookup
    assert "PaymentWebhookEvent.transaction_id == transaction_id" not in subscription_renewal_lookup
    assert "PaymentWebhookEvent.transaction_id == transaction_id" not in generic_dedup_lookup
