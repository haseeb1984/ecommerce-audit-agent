import base64
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

import scan_evidence
import scan_worker
from hostinger_models import ScanEvidenceFile
from hostinger_storage import StorageReceipt


_IMAGE = b"\xff\xd8\xffbulk-scan-evidence"
_IMAGE_DATA_URI = "data:image/jpeg;base64," + base64.b64encode(_IMAGE).decode("ascii")
_CAPTURE = {
    "data_uri": _IMAGE_DATA_URI,
    "captured_at_utc": "2026-12-18T00:00:00Z",
    "viewport": {"width": 1365, "height": 900},
}
_FINDING = {
    "finding_id": "finding-1",
    "category": "mobile_ux",
    "title": "Rendered issue",
    "status": "verified",
    "severity": "medium",
    "evidence": "Exact page evidence.",
    "explanation": "A rendered issue was observed.",
    "recommendation": "Review the affected page.",
    "source_url": "https://shop.example/products/one?campaign=private",
}


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class FakeEvidenceSession:
    def __init__(self, rows=None):
        self.rows = {row.id: row for row in (rows or [])}
        self.added = []
        self.commits = 0
        self.query_rows = []

    async def get(self, _model, key):
        return self.rows.get(key)

    def add(self, row):
        self.added.append(row)
        self.rows[row.id] = row

    async def execute(self, _statement):
        return FakeResult(self.query_rows)

    async def commit(self):
        self.commits += 1


def _capture_result():
    return {
        "findings": [dict(_FINDING)],
        "summary": {"limitations": []},
        "issue_screenshots_by_url": {
            "https://shop.example/products/one?campaign=private": dict(_CAPTURE),
        },
    }


def _evidence_row(*, result_id="result-1", evidence_id=None, page_url="https://shop.example/products/one"):
    image_hash = hashlib.sha256(_IMAGE).hexdigest()
    evidence_id = evidence_id or scan_evidence.scan_evidence_id(
        "job-1", 1, page_url, image_hash
    )
    return ScanEvidenceFile(
        id=evidence_id,
        job_id="job-1",
        result_id=result_id,
        license_key="license-owner",
        attempt_count=1,
        page_url=page_url,
        page_url_hash=hashlib.sha256(page_url.encode()).hexdigest(),
        finding_ids_json=json.dumps(["finding-1"]),
        storage_key=f"scan-evidence/{evidence_id}.jpg",
        sha256=image_hash,
        mime_type="image/jpeg",
        byte_size=len(_IMAGE),
        captured_at_utc=datetime(2026, 12, 18, tzinfo=timezone.utc),
        viewport_width=1365,
        viewport_height=900,
        status="available",
        created_at=datetime.now(timezone.utc),
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )


def test_capture_validation_is_exact_page_scoped_bounded_and_sanitized():
    findings = [
        dict(_FINDING),
        {**_FINDING, "finding_id": "finding-other", "source_url": "https://other.example/"},
    ]
    captures = {
        "https://shop.example/products/one?session=discarded#fragment": dict(_CAPTURE),
        "https://attacker.example/products/one": dict(_CAPTURE),
    }

    validated = scan_evidence.validate_issue_screenshots(
        captures,
        "https://shop.example/",
        findings,
    )

    assert len(validated) == 1
    assert validated[0].page_url == "https://shop.example/products/one"
    assert validated[0].image_bytes == _IMAGE
    assert validated[0].finding_ids == ("finding-1",)


def test_capture_validation_rejects_malformed_or_oversized_images():
    malformed = dict(_CAPTURE, data_uri="data:image/png;base64,ZmFrZQ==")
    oversized = dict(_CAPTURE, data_uri="data:image/jpeg;base64," + base64.b64encode(
        b"\xff\xd8\xff" + b"x" * (scan_evidence.MAX_SCAN_EVIDENCE_BYTES + 1)
    ).decode("ascii"))

    assert scan_evidence.validate_issue_screenshots(
        {"https://shop.example/products/one": malformed},
        "https://shop.example/",
        [_FINDING],
    ) == []
    assert scan_evidence.validate_issue_screenshots(
        {"https://shop.example/products/one": oversized},
        "https://shop.example/",
        [_FINDING],
    ) == []


@pytest.mark.asyncio
async def test_worker_persists_owner_scoped_evidence_before_upload_and_reuses_retry(monkeypatch):
    session = FakeEvidenceSession()
    monkeypatch.setattr(scan_worker, "get_report_retention_days", AsyncMock(return_value=7))
    monkeypatch.setattr(
        scan_worker,
        "download_file",
        lambda storage_key, sha256: _IMAGE
        if storage_key.endswith(".jpg") and sha256 == hashlib.sha256(_IMAGE).hexdigest()
        else pytest.fail("Unexpected screenshot verification input."),
    )
    uploads = []

    def fake_upload(image_bytes, evidence_id):
        assert session.commits == 1
        row = session.rows[evidence_id]
        assert row.status == "pending_upload"
        uploads.append(evidence_id)
        return StorageReceipt(
            storage_key=row.storage_key,
            sha256=hashlib.sha256(image_bytes).hexdigest(),
            byte_size=len(image_bytes),
            mime_type="image/jpeg",
        )

    monkeypatch.setattr(scan_worker, "upload_scan_evidence", fake_upload)
    result = _capture_result()

    evidence_ids = await scan_worker._persist_issue_screenshots(
        session,
        job_id="job-1",
        license_key="license-owner",
        attempt_count=1,
        target_url="https://shop.example/",
        result=result,
    )

    evidence_id = next(iter(evidence_ids))
    row = session.rows[evidence_id]
    assert row.license_key == "license-owner"
    assert row.job_id == "job-1"
    assert row.status == "available"
    assert row.expires_at > row.created_at
    assert result["findings"][0]["screenshot_evidence_id"] == evidence_id
    assert "storage_key" not in result["findings"][0]
    assert uploads == [evidence_id]

    retry_result = _capture_result()
    retry_ids = await scan_worker._persist_issue_screenshots(
        session,
        job_id="job-1",
        license_key="license-owner",
        attempt_count=1,
        target_url="https://shop.example/",
        result=retry_result,
    )
    assert retry_ids == evidence_ids
    assert uploads == [evidence_id]


@pytest.mark.asyncio
async def test_worker_records_upload_failure_without_exposing_unavailable_reference(monkeypatch):
    session = FakeEvidenceSession()
    async def retention(_db):
        return 7

    def failed_upload(*_args):
        raise scan_worker.HostingerStorageError("private storage unavailable")

    monkeypatch.setattr(scan_worker, "get_report_retention_days", retention)
    monkeypatch.setattr(scan_worker, "upload_scan_evidence", failed_upload)
    result = _capture_result()

    evidence_ids = await scan_worker._persist_issue_screenshots(
        session,
        job_id="job-1",
        license_key="license-owner",
        attempt_count=2,
        target_url="https://shop.example/",
        result=result,
    )

    assert evidence_ids == set()
    assert "screenshot_evidence_id" not in result["findings"][0]
    assert next(iter(session.rows.values())).status == "failed"
    assert "could not be stored" in result["summary"]["limitations"][-1]


@pytest.mark.asyncio
async def test_worker_retry_verifies_existing_object_and_reuploads_drift(monkeypatch):
    session = FakeEvidenceSession()
    monkeypatch.setattr(scan_worker, "get_report_retention_days", AsyncMock(return_value=7))
    monkeypatch.setattr(
        scan_worker,
        "download_file",
        lambda *_args: (_ for _ in ()).throw(
            scan_worker.HostingerStorageError("stored object missing")
        ),
    )
    uploads = []

    def recovered_upload(image_bytes, evidence_id):
        uploads.append(evidence_id)
        row = session.rows[evidence_id]
        return StorageReceipt(
            storage_key=row.storage_key,
            sha256=hashlib.sha256(image_bytes).hexdigest(),
            byte_size=len(image_bytes),
            mime_type="image/jpeg",
        )

    monkeypatch.setattr(scan_worker, "upload_scan_evidence", recovered_upload)
    result = _capture_result()

    evidence_ids = await scan_worker._persist_issue_screenshots(
        session,
        job_id="job-1",
        license_key="license-owner",
        attempt_count=1,
        target_url="https://shop.example/",
        result=result,
    )

    evidence_id = next(iter(evidence_ids))
    assert session.rows[evidence_id].status == "available"

    retry_result = _capture_result()
    retry_ids = await scan_worker._persist_issue_screenshots(
        session,
        job_id="job-1",
        license_key="license-owner",
        attempt_count=1,
        target_url="https://shop.example/",
        result=retry_result,
    )

    assert retry_ids == evidence_ids
    assert len(uploads) == 2
    assert retry_result["findings"][0]["screenshot_evidence_id"] == evidence_id


@pytest.mark.asyncio
async def test_private_pdf_uses_only_result_owned_exact_page_evidence(monkeypatch):
    row = _evidence_row()
    session = FakeEvidenceSession([row])
    session.query_rows = [row]
    rendered = {}

    def fake_download(storage_key, expected_sha256):
        assert storage_key == row.storage_key
        assert expected_sha256 == row.sha256
        return _IMAGE

    def fake_render(result, **kwargs):
        rendered["result"] = result
        rendered.update(kwargs)
        return b"%PDF-private"

    monkeypatch.setattr(scan_evidence, "download_file", fake_download)
    monkeypatch.setattr(scan_evidence, "render_audit_pdf", fake_render)
    finding = {
        **_FINDING,
        "source_url": row.page_url,
        "screenshot_evidence_id": row.id,
    }
    pdf = await scan_evidence.render_scan_result_pdf(
        session,
        job_id="job-1",
        license_key="license-owner",
        target_url="https://shop.example/",
        result_id="result-1",
        findings=[finding],
        check_outcomes=[],
        coverage={},
        summary={"checked_at_utc": "2026-12-18T00:00:00Z"},
    )

    assert pdf == b"%PDF-private"
    assert set(rendered["issue_screenshots_by_url"]) == {row.page_url}
    assert "screenshot_evidence_id" not in rendered["result"].findings[0].dict()


@pytest.mark.asyncio
async def test_private_pdf_renders_a_real_stored_jpeg_for_its_matching_finding(monkeypatch):
    from PIL import Image

    image_buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color=(30, 90, 150)).save(image_buffer, format="JPEG")
    image_bytes = image_buffer.getvalue()
    image_hash = hashlib.sha256(image_bytes).hexdigest()
    page_url = "https://shop.example/products/one"
    evidence_id = scan_evidence.scan_evidence_id(
        "job-1", 1, page_url, image_hash
    )
    row = _evidence_row(
        result_id="result-1",
        evidence_id=evidence_id,
        page_url=page_url,
    )
    row.sha256 = image_hash
    row.byte_size = len(image_bytes)
    session = FakeEvidenceSession([row])
    session.query_rows = [row]
    monkeypatch.setattr(
        scan_evidence,
        "download_file",
        lambda key, digest: image_bytes
        if key == row.storage_key and digest == image_hash
        else pytest.fail("PDF requested an unexpected stored object."),
    )
    finding = {
        **_FINDING,
        "source_url": page_url,
        "screenshot_evidence_id": evidence_id,
    }

    pdf = await scan_evidence.render_scan_result_pdf(
        session,
        job_id="job-1",
        license_key="license-owner",
        target_url="https://shop.example/",
        result_id="result-1",
        findings=[finding],
        check_outcomes=[],
        coverage={},
        summary={"checked_at_utc": "2026-12-18T00:00:00Z"},
    )

    assert pdf.startswith(b"%PDF-")
    assert b"/Subtype /Image" in pdf


@pytest.mark.asyncio
async def test_expired_evidence_cleanup_retries_failures_and_is_bounded(monkeypatch):
    expired = _evidence_row()
    expired.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    failed = _evidence_row(evidence_id="b" * 64)
    session = FakeEvidenceSession([expired, failed])
    session.query_rows = [expired, failed]
    calls = []

    def fake_delete(storage_key):
        calls.append(storage_key)
        if storage_key == failed.storage_key:
            raise scan_evidence.HostingerStorageError("temporary storage failure")

    monkeypatch.setattr(scan_evidence, "delete_file", fake_delete)
    now = datetime.now(timezone.utc)
    outcome = await scan_evidence.cleanup_expired_scan_evidence(
        session,
        now=now,
        retry_after=now - timedelta(minutes=10),
        batch_size=2,
    )

    assert outcome == {"processed": 2, "deleted": 1, "failed": 1}
    assert expired.status == "deleted"
    assert expired.deleted_at == now
    assert failed.status == "available"
    assert failed.cleanup_attempts == 1
    assert failed.cleanup_last_attempt_at == now
    assert len(calls) == 2
