from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

import scan_worker
from audit_checks import AuditCheckResult


def _base_result():
    return AuditCheckResult(
        target_url="https://shop.example/",
        checked_at_utc=datetime.now(timezone.utc).isoformat(),
        pages_checked=["https://shop.example/"],
    )


def _browser_outcome():
    return {
        "check_id": "mobile_ux.rendered_viewport_matrix",
        "category": "mobile_ux",
        "page_url": "https://shop.example/",
        "outcome": "pass",
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "method": "Playwright test",
        "evidence": "Seven viewport widths checked; no overflow.",
        "evidence_ref": "browser.viewport_matrix",
    }


def _browser_metadata_outcome():
    return {
        "check_id": "seo.javascript_rendered_metadata",
        "category": "technical_seo",
        "page_url": "https://shop.example/",
        "outcome": "pass",
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "method": "Playwright hydrated DOM metadata presence/shape inspection",
        "evidence": "Rendered title characters: 42; meta description tags: 1; canonical tags: 1.",
        "evidence_ref": "browser.seo.rendered_metadata.homepage",
    }



def _browser_lab_vitals_outcome():
    return {
        "check_id": "performance.browser_lab_vitals",
        "category": "performance",
        "page_url": "https://shop.example/",
        "outcome": "pass",
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "method": "Chromium PerformanceObserver short-run lab diagnostics",
        "evidence": "Observed LCP: 1800ms; maximum CLS session window: 0.02; Long Tasks: 0.",
        "evidence_ref": "browser.performance.lab_vitals",
    }



def _browser_contrast_outcome():
    return {
        "check_id": "accessibility.rendered_text_contrast",
        "category": "accessibility",
        "page_url": "https://shop.example/",
        "outcome": "warning",
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "method": "Playwright computed foreground/opaque-background color contrast heuristic",
        "evidence": "Visible text candidates measured: 20; low-contrast text candidates: 2.",
        "evidence_ref": "browser.accessibility.text_contrast",
    }


def _install_static_audit_mocks(monkeypatch):
    from ecommerce_agent import StoreAuditMetrics

    monkeypatch.setattr(scan_worker, "run_phase_one_checks", AsyncMock(return_value=_base_result()))
    monkeypatch.setattr(scan_worker, "run_bounded_site_crawl", AsyncMock(return_value=([], [], [])))
    monkeypatch.setattr(scan_worker, "run_conversion_paid_traffic_checks", AsyncMock(return_value=([], [], [])))

    class FakeAgent:
        async def run_audit(self, target_url):
            return StoreAuditMetrics(
                domain="shop.example", mobile_score=80, speed_index_sec=2.5, is_slow=False
            )

    monkeypatch.setattr(scan_worker, "UniversalEcommerceAgent", FakeAgent)


@pytest.mark.asyncio
async def test_scan_worker_persists_successful_browser_outcomes_in_existing_result(monkeypatch):
    _install_static_audit_mocks(monkeypatch)
    monkeypatch.setattr(
        scan_worker,
        "run_browser_audit",
        AsyncMock(return_value={
            "findings": [],
            "check_outcomes": [_browser_outcome(), _browser_metadata_outcome(), _browser_lab_vitals_outcome(), _browser_contrast_outcome()],
            "summary": {
                "viewports": [320, 360, 375, 390, 414, 768, 1365],
                "issue_screenshots_by_url": {
                    "https://shop.example/": {"data_uri": "data:image/jpeg;base64,private-image"},
                },
            },
        }),
    )

    result = await scan_worker._execute_audit("https://shop.example/")
    outcomes = {item["check_id"]: item for item in result["check_outcomes"]}

    assert result["summary"]["modules"]["browser_rendered"] == "completed"
    assert outcomes["mobile_ux.rendered_viewport_matrix"]["outcome"] == "pass"
    assert outcomes["seo.javascript_rendered_metadata"]["outcome"] == "pass"
    assert outcomes["performance.browser_lab_vitals"]["outcome"] == "pass"
    assert outcomes["accessibility.rendered_text_contrast"]["outcome"] == "warning"
    assert "crawl.javascript_rendered_dom" not in outcomes
    assert "crawl.javascript_internal_pages" not in outcomes
    assert scan_worker.run_browser_audit.await_args.kwargs["capture_issue_screenshots"] is False
    assert "issue_screenshots_by_url" not in result["summary"]
    assert any("private evidence storage is not configured" in item for item in result["summary"]["limitations"])


@pytest.mark.asyncio
async def test_scan_worker_returns_bounded_capture_payload_only_when_enabled(monkeypatch):
    _install_static_audit_mocks(monkeypatch)
    captures = {
        "https://shop.example/": {
            "data_uri": "data:image/jpeg;base64,/9j/AA==",
            "captured_at_utc": "2026-12-18T00:00:00Z",
            "viewport": {"width": 1365, "height": 900},
        },
    }
    monkeypatch.setattr(
        scan_worker,
        "run_browser_audit",
        AsyncMock(return_value={
            "findings": [],
            "check_outcomes": [_browser_outcome()],
            "summary": {"viewports": [320, 1365], "issue_screenshots_by_url": captures},
        }),
    )

    result = await scan_worker._execute_audit(
        "https://shop.example/",
        capture_issue_screenshots=True,
    )

    assert scan_worker.run_browser_audit.await_args.kwargs["capture_issue_screenshots"] is True
    assert result["issue_screenshots_by_url"] == captures
    assert "issue_screenshots_by_url" not in result["summary"]


@pytest.mark.asyncio
async def test_scan_worker_marks_browser_checks_not_assessed_when_service_unavailable(monkeypatch):
    _install_static_audit_mocks(monkeypatch)

    async def unavailable(_target_url, **_kwargs):
        raise scan_worker.BrowserAuditUnavailable("Isolated browser service is not configured")

    monkeypatch.setattr(scan_worker, "run_browser_audit", unavailable)
    result = await scan_worker._execute_audit("https://shop.example/")
    outcomes = {item["check_id"]: item for item in result["check_outcomes"]}

    assert result["summary"]["modules"]["browser_rendered"] == "unavailable"
    assert outcomes["crawl.javascript_rendered_dom"]["outcome"] == "not_assessed"
    assert outcomes["crawl.javascript_internal_pages"]["outcome"] == "not_assessed"
    assert outcomes["seo.javascript_rendered_metadata"]["outcome"] == "not_assessed"
    assert outcomes["mobile_ux.rendered_viewport_matrix"]["outcome"] == "not_assessed"
    assert outcomes["performance.browser_console_errors"]["outcome"] == "not_assessed"
    assert outcomes["performance.browser_network_failures"]["outcome"] == "not_assessed"
    assert outcomes["performance.browser_lab_vitals"]["outcome"] == "not_assessed"
    assert outcomes["accessibility.rendered_text_contrast"]["outcome"] == "not_assessed"
