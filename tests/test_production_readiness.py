"""Production configuration readiness contract tests."""

import pytest

from scripts.check_production_readiness import (
    REQUIRED_ENV_GROUPS,
    _configuration_status,
    _valid_scan_worker_url,
)


@pytest.mark.parametrize(
    "value",
    [
        "https://app.example.com/internal/scan-worker/run",
        "https://worker.example.com/internal/scan-worker/run?batch=5",
    ],
)
def test_scan_worker_url_accepts_secure_absolute_urls(value):
    assert _valid_scan_worker_url(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "http://app.example.com/internal/scan-worker/run",
        "https:///internal/scan-worker/run",
        "https://user:password@app.example.com/run",
        "https://app.example.com/internal/scan-worker/run#fragment",
        "https://app.example.com/wrong/path",
        "https://app.example.com:bad/internal/scan-worker/run",
        "not-a-url",
    ],
)
def test_scan_worker_url_rejects_insecure_or_malformed_values(value):
    assert not _valid_scan_worker_url(value)


def _set_complete_configuration(monkeypatch):
    values = {
        "ADMIN_API_KEY": "admin-test-key",
        "PADDLE_API_KEY": "paddle-test-key",
        "PADDLE_WEBHOOK_SECRET": "paddle-webhook-test",
        "PADDLE_CLIENT_TOKEN": "paddle-client-test",
        "PADDLE_PRICE_ID_STARTER": "pri_starter123",
        "PADDLE_PRICE_ID_PRO": "pri_pro123",
        "PADDLE_PRICE_ID_BUSINESS": "pri_business123",
        "SMTP_HOST": "smtp.example.com",
        "SMTP_FROM": "noreply@example.com",
        "GOOGLE_PAGESPEED_API_KEY": "pagespeed-test",
        "GROQ_API_KEY": "groq-test",
        "ACCOUNT_AUTH_SECRET": "a" * 40,
        "HOSTINGER_DATABASE_URL": "mysql+asyncmy://test:test@localhost/test",
        "HOSTINGER_STORAGE_BASE_URL": "https://storage.example.com/eaa-storage/api/index.php",
        "HOSTINGER_STORAGE_HMAC_SECRET": "s" * 48,
        "PUBLIC_APP_URL": "https://app.example.com",
        "EAA_CONTACT_FORM_SECRET": "contact-test-secret",
        "EAA_CONTACT_TO_EMAIL": "contact@example.com",
        "PADDLE_ENVIRONMENT": "sandbox",
        "SMTP_PORT": "587",
        "SMTP_TLS_MODE": "starttls",
        "DATABASE_SSL": "true",
        "HOSTINGER_DB_SSL": "true",
        "CRON_SECRET": "cron-test-secret",
        "SCAN_WORKER_URL": "https://app.example.com/internal/scan-worker/run",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_readiness_requires_worker_url_and_scheduler_secret(monkeypatch, capsys):
    _set_complete_configuration(monkeypatch)
    monkeypatch.delenv("SCAN_WORKER_URL")

    failed, details = _configuration_status()

    assert "scheduled_scan_worker" in failed
    assert any("SCAN_WORKER_URL" in detail for detail in details)
    assert "scheduled_scan_worker" in REQUIRED_ENV_GROUPS


def test_readiness_accepts_worker_url_and_required_scheduler_secret(monkeypatch):
    _set_complete_configuration(monkeypatch)

    failed, details = _configuration_status()

    assert "scheduled_scan_worker" not in failed
    assert not any("SCAN_WORKER_URL" in detail for detail in details)
    assert not any("CRON_SECRET" in detail for detail in details)


def test_direct_worker_token_does_not_mask_missing_scheduler_secret(monkeypatch):
    _set_complete_configuration(monkeypatch)
    monkeypatch.delenv("CRON_SECRET")
    monkeypatch.setenv("SCAN_WORKER_TOKEN", "direct-api-token")

    failed, details = _configuration_status()

    assert "scheduled_scan_worker" in failed
    assert any("CRON_SECRET" in detail for detail in details)


def test_hostinger_private_storage_url_requires_secure_credential_free_endpoint():
    from scripts.check_production_readiness import _valid_hostinger_storage_url

    assert _valid_hostinger_storage_url("https://storage.example.com/eaa-storage/api/index.php")
    assert not _valid_hostinger_storage_url("http://storage.example.com/eaa-storage/api/index.php")
    assert not _valid_hostinger_storage_url("https:///eaa-storage/api/index.php")
    assert not _valid_hostinger_storage_url("https://user:password@storage.example.com/api")
    assert not _valid_hostinger_storage_url("https://storage.example.com/api?token=secret")
    assert not _valid_hostinger_storage_url("https://storage.example.com/api#fragment")
    assert not _valid_hostinger_storage_url("https://:443/eaa-storage/api/index.php")
    assert not _valid_hostinger_storage_url("https://storage.example.com:70000/eaa-storage/api/index.php")
    assert not _valid_hostinger_storage_url("https://storage.example.com:bad/eaa-storage/api/index.php")
    assert not _valid_hostinger_storage_url("https://storage.example.com/")
    assert not _valid_hostinger_storage_url("https://storage.example.com/other/api/index.php")


def test_readiness_requires_hostinger_private_storage_url_and_hmac_secret(monkeypatch):
    _set_complete_configuration(monkeypatch)
    monkeypatch.delenv("HOSTINGER_STORAGE_BASE_URL")
    monkeypatch.setenv("HOSTINGER_STORAGE_HMAC_SECRET", "short")

    failed, details = _configuration_status()

    assert "hostinger_private_storage" in failed
    assert any("HOSTINGER_STORAGE_BASE_URL" in detail for detail in details)
    assert any("HOSTINGER_STORAGE_HMAC_SECRET" in detail for detail in details)


def test_readiness_accepts_valid_hostinger_private_storage_configuration(monkeypatch):
    _set_complete_configuration(monkeypatch)

    failed, details = _configuration_status()

    assert "hostinger_private_storage" not in failed
    assert not any("HOSTINGER_STORAGE_" in detail for detail in details)

def test_production_readiness_requires_browser_worker_isolation_and_burst_acceptance():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    guide = (root / "docs" / "production-readiness.md").read_text(encoding="utf-8")
    assert "exactly one instance until replay protection is shared" in guide
    assert "container/network egress blocks private, loopback, link-local and metadata destinations" in guide
    assert "two-slot concurrency limit" in guide
    assert "not_assessed" in guide


def test_production_readiness_docs_match_backend_ci_triggers():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    guide = (root / "docs" / "production-readiness.md").read_text(encoding="utf-8")
    workflow = (root / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert "pull requests targeting `main`" in guide
    assert "A push to a feature/fix branch by itself does not trigger" in guide
    assert 'branches: ["main"]' in workflow
    assert "workflow_dispatch" in workflow


def test_env_example_documents_the_required_scan_worker_endpoint():
    from pathlib import Path

    example = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")

    assert "SCAN_WORKER_URL=https://your-public-app-domain.example/internal/scan-worker/run" in example



def test_readiness_requires_public_contact_form_secret_and_valid_recipient(monkeypatch):
    _set_complete_configuration(monkeypatch)
    monkeypatch.delenv("EAA_CONTACT_FORM_SECRET")
    monkeypatch.setenv("EAA_CONTACT_TO_EMAIL", "not-an-email")

    failed, details = _configuration_status()

    assert "public_contact_form" in failed
    assert any("EAA_CONTACT_FORM_SECRET" in detail for detail in details)
    assert any("EAA_CONTACT_TO_EMAIL" in detail for detail in details)


def test_readiness_accepts_valid_public_contact_form_configuration(monkeypatch):
    _set_complete_configuration(monkeypatch)

    failed, details = _configuration_status()

    assert "public_contact_form" not in failed
    assert not any("EAA_CONTACT_" in detail for detail in details)



def test_env_example_documents_public_contact_form_settings():
    from pathlib import Path

    example = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")

    assert "EAA_CONTACT_FORM_SECRET=replace-with-a-unique-random-contact-form-secret" in example
    assert "EAA_CONTACT_TO_EMAIL=contact@example.com" in example
