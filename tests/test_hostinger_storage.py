import hashlib
import io
import json
from unittest.mock import patch

import pytest

import hostinger_storage as storage


def test_storage_config_requires_exact_https_bridge_endpoint(monkeypatch):
    monkeypatch.setenv(
        "HOSTINGER_STORAGE_BASE_URL",
        "https://storage.example.com/eaa-storage/api/index.php",
    )
    monkeypatch.setenv("HOSTINGER_STORAGE_HMAC_SECRET", "s" * 32)
    assert storage._storage_config()[0] == (
        "https://storage.example.com/eaa-storage/api/index.php"
    )

    for invalid_url in (
        "https://storage.example.com/",
        "https://storage.example.com/other/index.php",
        "https://:443/eaa-storage/api/index.php",
        "https://storage.example.com:70000/eaa-storage/api/index.php",
    ):
        monkeypatch.setenv("HOSTINGER_STORAGE_BASE_URL", invalid_url)
        with pytest.raises(storage.HostingerStorageError):
            storage._storage_config()


def test_storage_keys_are_opaque_and_allow_listed():
    storage._validate_key("reports/" + "a" * 64 + ".pdf")
    storage._validate_key("logos/" + "b" * 64 + ".png")
    storage._validate_key("scan-evidence/" + "c" * 64 + ".jpg")
    for invalid in (
        "../reports/" + "a" * 64 + ".pdf",
        "reports/customer-123/report.pdf",
        "logos/" + "c" * 64 + ".svg",
        "reports/" + "A" * 64 + ".pdf",
        "scan-evidence/" + "D" * 64 + ".jpg",
    ):
        with pytest.raises(storage.HostingerStorageError):
            storage._validate_key(invalid)


def test_post_signature_canonicalization_is_stable():
    body = b"%PDF-test"
    canonical = storage._canonical_request(
        "1760000000", "a" * 48, "upload", "reports/" + "b" * 64 + ".pdf",
        "application/pdf", body,
    )
    expected = "\n".join((
        "POST", "1760000000", "a" * 48, "upload",
        "reports/" + "b" * 64 + ".pdf", "application/pdf",
        hashlib.sha256(body).hexdigest(),
    )).encode("utf-8")
    assert canonical == expected


def test_upload_report_requires_pdf_signature_and_verifies_receipt():
    payload = b"%PDF-1.7 test"
    digest = hashlib.sha256(payload).hexdigest()

    def fake_request(operation, key, body, mime_type):
        assert operation == "upload"
        assert body == payload
        assert mime_type == "application/pdf"
        return json.dumps({
            "storage_key": key,
            "sha256": digest,
            "byte_size": len(payload),
        }).encode("utf-8")

    with patch.object(storage, "_request", side_effect=fake_request):
        receipt = storage.upload_report(payload)

    assert receipt.storage_key.startswith("reports/")
    assert receipt.storage_key.endswith(".pdf")
    assert receipt.sha256 == digest
    assert receipt.byte_size == len(payload)


def test_upload_report_rejects_non_pdf():
    with pytest.raises(storage.HostingerStorageError):
        storage.upload_report(b"not a pdf")


def test_upload_scan_evidence_requires_bounded_jpeg_and_deterministic_identifier():
    payload = b"\xff\xd8\xff" + b"evidence"
    digest = hashlib.sha256(payload).hexdigest()

    def fake_request(operation, key, body, mime_type):
        assert operation == "upload"
        assert key == "scan-evidence/" + "d" * 64 + ".jpg"
        assert body == payload
        assert mime_type == "image/jpeg"
        return json.dumps({
            "storage_key": key,
            "sha256": digest,
            "byte_size": len(payload),
        }).encode("utf-8")

    with patch.object(storage, "_request", side_effect=fake_request):
        receipt = storage.upload_scan_evidence(payload, "d" * 64)

    assert receipt.storage_key == "scan-evidence/" + "d" * 64 + ".jpg"
    assert receipt.sha256 == digest
    from hostinger_models import ScanEvidenceFile
    key_column_length = ScanEvidenceFile.__table__.c.storage_key.type.length
    assert len(receipt.storage_key) <= key_column_length <= 191
    with pytest.raises(storage.HostingerStorageError):
        storage.upload_scan_evidence(b"not a jpeg", "d" * 64)
    with pytest.raises(storage.HostingerStorageError):
        storage.upload_scan_evidence(payload, "invalid")



def test_download_checks_sha256():
    payload = b"%PDF-1.7 test"
    digest = hashlib.sha256(payload).hexdigest()
    with patch.object(storage, "_request", return_value=payload):
        assert storage.download_file("reports/" + "d" * 64 + ".pdf", digest) == payload
    with patch.object(storage, "_request", return_value=b"tampered"):
        with pytest.raises(storage.HostingerStorageError):
            storage.download_file("reports/" + "d" * 64 + ".pdf", digest)



def test_storage_http_client_refuses_redirects():
    from urllib.request import Request

    handler = storage._NoRedirectHandler()
    request = Request("https://storage.example/eaa-storage/api/index.php")
    assert handler.redirect_request(
        request, None, 302, "Found", {}, "https://attacker.example/collect"
    ) is None


def test_storage_http_response_reads_are_bounded():
    response = io.BytesIO(b"x" * 1025)
    response.headers = {}
    with pytest.raises(storage.HostingerStorageError, match="exceeds the allowed size"):
        storage._read_limited_response(response, 1024)


def test_storage_http_response_rejects_oversized_content_length_before_read():
    response = io.BytesIO(b"")
    response.headers = {"Content-Length": "2048"}
    with pytest.raises(storage.HostingerStorageError, match="exceeds the allowed size"):
        storage._read_limited_response(response, 1024)



def test_invalid_upload_receipt_triggers_private_object_cleanup():
    operations = []

    def fake_request(operation, storage_key, body=b"", mime_type="application/octet-stream"):
        operations.append(operation)
        if operation == "upload":
            return b"{}"
        return b'{"deleted":true}'

    with patch.object(storage, "_request", side_effect=fake_request):
        with pytest.raises(storage.HostingerStorageError, match="invalid upload receipt"):
            storage.upload_report(b"%PDF-1.7 test")

    assert operations == ["upload", "delete"]


def test_ambiguous_upload_failure_attempts_idempotent_cleanup():
    operations = []

    def fake_request(operation, storage_key, body=b"", mime_type="application/octet-stream"):
        operations.append(operation)
        if operation == "upload":
            raise storage.HostingerStorageError("simulated network timeout")
        return b'{"deleted":true}'

    with patch.object(storage, "_request", side_effect=fake_request):
        with pytest.raises(storage.HostingerStorageError, match="simulated network timeout"):
            storage.upload_report(b"%PDF-1.7 test")

    assert operations == ["upload", "delete"]


@pytest.mark.asyncio
async def test_migration_cleanup_preserves_objects_referenced_after_ambiguous_commit(monkeypatch):
    from contextlib import asynccontextmanager
    from scripts import migrate_report_pdfs_to_hostinger as migration

    referenced = "reports/" + "a" * 64 + ".pdf"
    orphaned = "reports/" + "b" * 64 + ".pdf"
    deleted = []

    class Result:
        def scalars(self):
            return self

        def all(self):
            return [referenced]

    class VerificationSession:
        async def execute(self, statement):
            return Result()

    @asynccontextmanager
    async def session_factory():
        yield VerificationSession()

    monkeypatch.setattr(migration, "AsyncSessionLocal", session_factory)
    monkeypatch.setattr(migration, "delete_file", lambda key: deleted.append(key))
    await migration._cleanup_unreferenced_uploads([referenced, orphaned])

    assert deleted == [orphaned]


@pytest.mark.asyncio
async def test_migration_cleanup_preserves_all_objects_when_reference_check_fails(monkeypatch):
    from contextlib import asynccontextmanager
    from scripts import migrate_report_pdfs_to_hostinger as migration

    keys = ["reports/" + "c" * 64 + ".pdf"]
    deleted = []

    @asynccontextmanager
    async def session_factory():
        raise RuntimeError("database unavailable")
        yield  # pragma: no cover

    monkeypatch.setattr(migration, "AsyncSessionLocal", session_factory)
    monkeypatch.setattr(migration, "delete_file", lambda key: deleted.append(key))
    await migration._cleanup_unreferenced_uploads(keys)

    assert deleted == []

@pytest.mark.asyncio
async def test_pdf_migration_uses_owner_managed_hostinger_retention_over_environment(monkeypatch):
    from contextlib import asynccontextmanager
    from scripts import migrate_report_pdfs_to_hostinger as migration

    class Result:
        def scalar_one_or_none(self):
            return "30"

    class OperationalSession:
        async def execute(self, statement):
            return Result()

    @asynccontextmanager
    async def session_factory():
        yield OperationalSession()

    monkeypatch.setattr(migration, "HostingerAsyncSessionLocal", session_factory)
    monkeypatch.setenv("REPORT_RETENTION_DAYS", "7")

    assert await migration._effective_retention_days() == 30


@pytest.mark.asyncio
async def test_pdf_migration_uses_environment_default_only_when_no_owner_setting(monkeypatch):
    from contextlib import asynccontextmanager
    from scripts import migrate_report_pdfs_to_hostinger as migration

    class Result:
        def scalar_one_or_none(self):
            return None

    class OperationalSession:
        async def execute(self, statement):
            return Result()

    @asynccontextmanager
    async def session_factory():
        yield OperationalSession()

    monkeypatch.setattr(migration, "HostingerAsyncSessionLocal", session_factory)
    monkeypatch.setenv("REPORT_RETENTION_DAYS", "14")

    assert await migration._effective_retention_days() == 14


@pytest.mark.asyncio
async def test_pdf_migration_requires_hostinger_database_for_authoritative_retention(monkeypatch):
    from scripts import migrate_report_pdfs_to_hostinger as migration

    monkeypatch.setattr(migration, "HostingerAsyncSessionLocal", None)

    with pytest.raises(RuntimeError, match="HOSTINGER_DATABASE_URL"):
        await migration._effective_retention_days()


@pytest.mark.asyncio
async def test_pdf_migration_rejects_invalid_owner_managed_retention(monkeypatch):
    from contextlib import asynccontextmanager
    from scripts import migrate_report_pdfs_to_hostinger as migration

    class Result:
        def scalar_one_or_none(self):
            return "0"

    class OperationalSession:
        async def execute(self, statement):
            return Result()

    @asynccontextmanager
    async def session_factory():
        yield OperationalSession()

    monkeypatch.setattr(migration, "HostingerAsyncSessionLocal", session_factory)

    with pytest.raises(RuntimeError, match="between 1 and 3650"):
        await migration._effective_retention_days()

@pytest.mark.asyncio
async def test_pdf_migration_dry_run_only_counts_eligible_rows(monkeypatch):
    from contextlib import asynccontextmanager
    from scripts import migrate_report_pdfs_to_hostinger as migration

    class Result:
        def scalar_one(self):
            return 3

    class ReadOnlySession:
        async def execute(self, statement):
            return Result()

    @asynccontextmanager
    async def session_factory():
        yield ReadOnlySession()

    async def fake_retention_days():
        return 7

    monkeypatch.setattr(migration, "storage_configured", lambda: False)
    monkeypatch.setattr(migration, "_effective_retention_days", fake_retention_days)
    monkeypatch.setattr(migration, "AsyncSessionLocal", session_factory)

    async def unexpected_upload(*args, **kwargs):
        raise AssertionError("dry-run must not upload or mutate report rows")

    monkeypatch.setattr(migration, "upload_report", unexpected_upload)

    assert await migration.migrate(batch_size=10) == (3, 0)


@pytest.mark.parametrize(
    ("argv", "expected_apply"),
    [
        (["migrate_report_pdfs_to_hostinger.py"], False),
        (["migrate_report_pdfs_to_hostinger.py", "--apply"], True),
    ],
)
def test_pdf_migration_cli_requires_explicit_apply(monkeypatch, argv, expected_apply):
    import sys
    from scripts import migrate_report_pdfs_to_hostinger as migration

    calls = []

    async def fake_migrate(batch_size, apply_changes=False):
        calls.append((batch_size, apply_changes))
        return (2, 0)

    monkeypatch.setattr(migration, "migrate", fake_migrate)
    monkeypatch.setattr(sys, "argv", argv)

    migration.main()

    assert calls == [(10, expected_apply)]



def test_storage_bridge_nonce_cache_rejects_partial_state_writes():
    from pathlib import Path

    bridge = (
        Path(__file__).resolve().parents[1]
        / "hostinger-storage"
        / "eaa-storage"
        / "api"
        / "index.php"
    ).read_text()
    assert "$writtenBytes = @file_put_contents($temp, $json, LOCK_EX);" in bridge
    assert "$writtenBytes !== strlen($json)" in bridge
    assert "@unlink($temp);" in bridge


def test_storage_bridge_readme_declares_php_8_runtime_requirement():
    from pathlib import Path

    readme = (
        Path(__file__).resolve().parents[1]
        / "hostinger-storage"
        / "README.md"
    ).read_text()
    assert "PHP 8.0 or later" in readme
    assert "marketing" in readme and "PHP 7.4" in readme



def test_storage_response_limits_reserve_large_bodies_for_downloads_only():
    report_key = "reports/" + "a" * 64 + ".pdf"
    logo_key = "logos/" + "b" * 64 + ".png"
    evidence_key = "scan-evidence/" + "c" * 64 + ".jpg"

    assert storage._response_limit("download", report_key) == 25 * 1024 * 1024
    assert storage._response_limit("download", logo_key) == 5 * 1024 * 1024
    assert storage._response_limit("download", evidence_key) == 256_000
    assert storage._response_limit("upload", report_key) == 64 * 1024
    assert storage._response_limit("delete", report_key) == 64 * 1024


def test_storage_bridge_nonce_cache_rejects_malformed_persisted_entries():
    from pathlib import Path

    bridge = (
        Path(__file__).resolve().parents[1]
        / "hostinger-storage"
        / "eaa-storage"
        / "api"
        / "index.php"
    ).read_text()
    assert "Validate the complete persisted schema before pruning anything." in bridge
    assert "preg_match('/^[a-f0-9]{64}$/D', $key)" in bridge
    assert "|| !is_int($seenAt) || $seenAt < 1" in bridge
    assert "if ($seenAt < $cutoff) unset($entries[$key]);" in bridge

def test_storage_bridge_nonce_cache_rejects_non_object_json_roots():
    from pathlib import Path

    bridge = (
        Path(__file__).resolve().parents[1]
        / "hostinger-storage"
        / "eaa-storage"
        / "api"
        / "index.php"
    ).read_text()
    assert "$decoded = json_decode($rawCache);" in bridge
    assert "if (!is_object($decoded)) return false;" in bridge
    assert "$entries = get_object_vars($decoded);" in bridge


def test_storage_bridge_keeps_scan_evidence_private_bounded_and_idempotent():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    bridge = (root / "hostinger-storage" / "eaa-storage" / "api" / "index.php").read_text()
    config = (root / "hostinger-storage" / "eaa-storage" / "config.example.php").read_text()
    assert r"scan-evidence/([a-f0-9]{64})\.jpg" in bridge
    assert "$privateRoot . '/scan-evidence'" in bridge
    assert "min(256000, (int)($config['max_scan_evidence_bytes'] ?? 256000))" in bridge
    assert "if ($existingSize === strlen($body)" in bridge
    assert "'max_scan_evidence_bytes' => 256000" in config

def test_report_generation_generic_failure_uses_durable_storage_compensation():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "main.py").read_text()
    assert (
        "    except Exception as exc:\n"
        "        await db.rollback()\n"
        "        await operational_db.rollback()\n"
        "        if uploaded_report_file_data is not None:\n"
        "            # The operational metadata may already be committed while the\n"
        "            # PostgreSQL transaction fails. Reuse durable compensation so a\n"
        "            # failed object delete leaves an immediately-expiring retry pointer.\n"
        "            await _compensate_customer_report_upload(operational_db, uploaded_report_file_data)"
    ) in source

