from datetime import datetime, timezone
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
