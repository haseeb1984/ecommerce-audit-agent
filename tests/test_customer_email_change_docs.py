from pathlib import Path


def test_email_change_docs_describe_eventual_cross_database_sync_and_required_migrations():
    root = Path(__file__).resolve().parents[1]
    docs = (root / "docs" / "customer-account-recovery-email-change.md").read_text()

    assert "eventual, not a single atomic transaction" in docs
    assert "customer_email_identity_sync_outbox" in docs
    assert "migrations/20261031_customer_email_change.sql" in docs
    assert "migrations/20261105_customer_email_identity_outbox.sql" in docs
    assert "same existing Hostinger database" in docs
    assert "not create or alter tables" in docs
    assert "Keep the worker running" in docs
