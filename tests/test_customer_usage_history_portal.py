"""Regression tests for defensive customer usage-history metadata decoding."""

import inspect
import json

import main


def test_usage_endpoint_uses_safe_decoder_for_persisted_history():
    source = inspect.getsource(main.get_account_usage)

    assert '"details": _load_customer_usage_details(item.details_json)' in source
    assert '"details": json.loads(item.details_json or "{}")' not in source


def test_usage_details_invalid_json_does_not_break_usage_response():
    details = main._load_customer_usage_details("{not-json")

    assert details == {
        "_warning": "Stored usage details were invalid and have been omitted."
    }


def test_usage_details_non_object_payload_is_omitted():
    details = main._load_customer_usage_details(json.dumps(["unexpected", "list"]))

    assert details == {
        "_warning": "Stored usage details were not an object and have been omitted."
    }


def test_usage_details_redact_credentials_and_bound_nested_values():
    details = main._load_customer_usage_details(json.dumps({
        "job_id": "job-123",
        "api_key": "must-not-leak",
        "nested": {"authorization": "Bearer must-not-leak-either"},
        "large_list": list(range(150)),
    }))

    assert details["job_id"] == "job-123"
    assert details["api_key"] == "[REDACTED]"
    assert details["nested"]["authorization"] == "[REDACTED]"
    assert len(details["large_list"]) == 100
    assert "must-not-leak" not in repr(details)


"""Regression tests for customer usage-history visibility and safe rendering."""

from pathlib import Path


def test_customer_portal_renders_usage_events_from_account_usage_response():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")

    assert 'id="usageHistoryHeading">Usage history' in portal
    assert 'renderUsageHistory(usage.history);' in portal
    assert 'String(item.event_type || "Usage event")' in portal
    assert '"Quantity: " + (Number.isFinite(Number(item.quantity))' in portal
    assert 'metadata.textContent = serialized ? serialized.slice(0, 1200)' in portal


def test_customer_usage_history_uses_text_nodes_and_clears_on_account_switch():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")

    assert 'title.textContent = String(item.event_type || "Usage event")' in portal
    assert 'metadata.textContent = serialized ? serialized.slice(0, 1200)' in portal
    assert 'metadata.innerHTML' not in portal
    assert 'renderUsageHistory([]);' in portal
    assert 'Connect your account to view usage history.' in portal



def test_customer_bulk_scan_reuses_request_id_until_success_or_payload_change():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("async function submitBulkScans()")
    end = portal.index('$("submitBulkScans").addEventListener', start)
    source = portal[start:end]

    assert "pendingBulkScanFingerprint" in source
    assert "pendingBulkScanRequestId" in source
    assert "JSON.stringify({urls,batch_size:batchSize,workspace_id:workspaceId})" in source
    assert "request_id:pendingBulkScanRequestId" in source
    assert 'pendingBulkScanFingerprint="";' in source
    assert 'pendingBulkScanRequestId="";' in source
    assert source.index("await loadScanBatches();") < source.index('pendingBulkScanRequestId="";')


def test_customer_account_switch_clears_pending_bulk_scan_idempotency_key():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("function clearAccountView()")
    end = portal.index("\n  }", start)
    source = portal[start:end]

    assert 'pendingBulkScanFingerprint = "";' in source
    assert 'pendingBulkScanRequestId = "";' in source


def test_customer_portal_preserves_audit_access_entitlement_after_async_requests():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")

    assert "let auditAccess = false;" in portal
    assert "auditAccess = false;" in portal
    assert "auditAccess = usage.entitlement_state === \"active\";" in portal
    assert "return usage;" in portal
    assert 'auditAccess = results[1].status === "fulfilled" && results[1].value.entitlement_state === "active";' in portal
    assert 'if (operationSessionVersion === accountSessionVersion) button.disabled = !auditAccess;' in portal
    assert 'if (auditSessionVersion === accountSessionVersion) button.disabled = !auditAccess;' in portal


def test_successful_audit_is_not_reported_as_failed_when_usage_refresh_fails():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index('$("auditForm").addEventListener')
    end = portal.index('})();', start)
    handler = portal[start:end]

    assert "const refreshResults = await Promise.allSettled([loadReports(), loadUsage()]);" in handler
    assert "refreshResults[0].value === true" in handler
    assert '"Audit completed and the PDF was saved, but report history or account usage could not refresh.' in handler
    assert '"Audit completed and the PDF was saved."' in handler
