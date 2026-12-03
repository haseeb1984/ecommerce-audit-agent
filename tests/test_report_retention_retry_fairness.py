import inspect

import main
from hostinger_models import CustomerBrandingLogoCleanup, CustomerReportFile


def test_report_retention_cleanup_orders_report_retries_fairly():
    source = inspect.getsource(main.cleanup_expired_report_pdfs)
    report_query = source[source.index("select(CustomerReportFile)"):source.index("for report_file in hostinger_rows")]
    assert "case((customerreportfile.cleanup_last_attempt_at.is_(none), 0), else_=1)" in report_query.lower()
    assert "CustomerReportFile.cleanup_last_attempt_at.asc()" in report_query
    assert "CustomerReportFile.expires_at.asc()" in report_query


def test_report_retention_cleanup_orders_logo_retries_by_last_attempt():
    source = inspect.getsource(main.cleanup_expired_report_pdfs)
    logo_query = source[source.index("select(CustomerBrandingLogoCleanup)"):source.index("for cleanup in logo_cleanup_rows")]
    assert "case((customerbrandinglogocleanup.last_attempt_at.is_(none), 0), else_=1)" in logo_query.lower()
    assert "CustomerBrandingLogoCleanup.last_attempt_at.asc()" in logo_query


def test_customer_report_file_model_has_persisted_cleanup_retry_state():
    assert CustomerReportFile.__table__.c.cleanup_attempts.default.arg == 0
    assert CustomerReportFile.__table__.c.cleanup_last_attempt_at.nullable is True


def test_logo_cleanup_model_retains_last_attempt_marker():
    assert CustomerBrandingLogoCleanup.__table__.c.last_attempt_at.nullable is True


def test_legacy_report_retention_cleanup_records_attempts_and_rotates_failures():
    source = inspect.getsource(main.cleanup_expired_report_pdfs)
    legacy_start = source.index("select(AuditReport)")
    legacy_end = source.index("for report in legacy_rows", legacy_start)
    legacy_query = source[legacy_start:legacy_end]
    assert "case((AuditReport.pdf_cleanup_last_attempt_at.is_(None), 0), else_=1)" in legacy_query
    assert "AuditReport.pdf_cleanup_last_attempt_at.asc()" in legacy_query
    assert "report.pdf_cleanup_attempts = int(report.pdf_cleanup_attempts or 0) + 1" in source
    assert "report.pdf_cleanup_last_attempt_at = now" in source


def test_audit_report_model_has_persisted_cleanup_retry_state():
    from models import AuditReport
    assert AuditReport.__table__.c.pdf_cleanup_attempts.default.arg == 0
    assert AuditReport.__table__.c.pdf_cleanup_last_attempt_at.nullable is True


def test_report_retention_cleanup_claims_before_bounded_parallel_storage_io():
    source = inspect.getsource(main.cleanup_expired_report_pdfs)
    assert "retry_after = now - timedelta(minutes=10)" in source
    assert "cleanup_batch_size = 3" in source
    assert source.count("await operational_db.commit()") == 3
    assert "await db.commit()" in source
    claim_end = source.index("await db.commit()")
    network_start = source.index("delete_results = await asyncio.gather")
    assert claim_end < network_start
    assert "return_exceptions=True" in source
    assert "asyncio.to_thread(delete_file, storage_key)" in source


def test_report_retention_cleanup_claims_expire_and_retry_idempotently():
    source = inspect.getsource(main.cleanup_expired_report_pdfs)
    assert "CustomerReportFile.cleanup_last_attempt_at <= retry_after" in source
    assert "CustomerBrandingLogoCleanup.last_attempt_at <= retry_after" in source
    assert "AuditReport.pdf_cleanup_last_attempt_at <= retry_after" in source
    from pathlib import Path
    bridge = Path("hostinger-storage/eaa-storage/api/index.php").read_text()
    assert "if (!is_file($targetPath))" in bridge
    assert "'deleted' => true" in bridge
