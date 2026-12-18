"""Regression contracts for agency customer portal pagination and account lifecycle guards."""

import inspect
from pathlib import Path

import main


def test_agency_client_inventory_endpoint_has_deterministic_bounded_pagination():
    source = inspect.getsource(main.list_business_agency_clients)
    assert "limit: int = Query(default=100, ge=1, le=100)" in source
    assert "offset: int = Query(default=0, ge=0, le=1000000)" in source
    assert "func.count(AgencyClientWorkspace.id)" in source
    assert ".offset(offset).limit(limit)" in source
    assert "AgencyClientWorkspace.id.desc()" in source
    assert '"has_more": offset + len(clients) < total' in source
    assert ".limit(500)" not in source


def test_agency_client_portal_appends_pages_without_dropping_existing_workspace_options():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("async function loadAgencyDashboard(")
    end = portal.index("async function loadAgencyClientAuditResults(", start)
    source = portal[start:end]
    assert 'limit=100&offset=' in source
    assert "agencyClientRequestVersion" in source
    assert "accountSessionVersion" in source
    assert "if (!append) {\n      workspaceSelect.replaceChildren();" in source
    assert "if (!append) teamWorkspaceSelect.replaceChildren();" in source
    assert "if (!append) container.replaceChildren();" in source
    assert "data.page?.has_more" in source
    assert 'id="loadMoreAgencyClients"' in portal
    assert "loadAgencyDashboard(true)" in portal


def test_customer_account_clear_invalidates_agency_client_page_requests():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("function clearAccountView()")
    end = portal.index('$("requestLoginCode")', start)
    source = portal[start:end]
    assert "agencyClientRequestVersion += 1;" in source
    assert '$("loadMoreAgencyClients").hidden = true;' in source


def test_agency_usage_endpoint_returns_bounded_workspace_pages_and_global_total():
    source = inspect.getsource(main.get_business_agency_usage)
    assert "limit: int = Query(default=100, ge=1, le=100)" in source
    assert "offset: int = Query(default=0, ge=0, le=1000000)" in source
    assert ".offset(offset).limit(limit)" in source
    assert "workspace_total" in source
    assert '"has_more": offset + len(workspaces) < workspace_total' in source
    assert '"agency_completed": agency_completed' in source
    assert "AgencyUsageEvent.workspace_id.in_(workspace_ids)" in source


def test_agency_usage_portal_supports_load_more_and_session_stale_response_guards():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("async function loadAgencyUsage(")
    end = portal.index("async function loadAgencyDashboard(", start)
    source = portal[start:end]

    assert 'limit=100&offset=' in source
    assert "agencyUsageRequestVersion" in source
    assert "accountSessionVersion" in source
    assert "data.page?.has_more" in source
    assert 'id="loadMoreAgencyUsage"' in portal
    assert 'loadAgencyUsage(true)' in portal


def test_account_clear_invalidates_pending_agency_usage_requests():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index("function clearAccountView()")
    end = portal.index('$("requestLoginCode")', start)
    source = portal[start:end]
    assert "agencyUsageRequestVersion += 1;" in source
    assert '$("loadMoreAgencyUsage").hidden = true;' in source
