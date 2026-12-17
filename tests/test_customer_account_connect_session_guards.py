"""Regression tests for customer account connection session lifecycle guards."""

from pathlib import Path


PORTAL = Path(__file__).resolve().parents[1] / "customer_portal.html"


def _connect_handler():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index('  $("connect").addEventListener("click", async () => {')
    end = source.index('  $("logoutOtherSessions").addEventListener', start)
    return source[start:end]


def test_clear_account_view_disables_audit_controls():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("function clearAccountView()")
    end = source.index('  $("requestLoginCode").addEventListener', start)
    clear = source[start:end]

    assert "auditAccess = false;" in clear
    assert '$("runAudit").disabled = true;' in clear
    assert '$("submitBulkScans").disabled = true;' in clear
    assert '$("refreshScanBatches").disabled = true;' in clear


def test_final_connection_ui_mutations_require_current_session():
    handler = _connect_handler()
    assert "if (attemptSessionVersion !== accountSessionVersion) return;\n      const unavailable =" in handler
    assert 'auditAccess = results[1].status === "fulfilled" && results[1].value.entitlement_state === "active";' in handler
    assert "if (attemptSessionVersion !== accountSessionVersion) return;\n      clearAccountView();" in handler
    assert 'if (attemptSessionVersion === accountSessionVersion) $("connect").disabled = false;' in handler


def test_report_list_request_is_invalidated_and_released_on_account_switch():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadReports({reset = true} = {})")
    end = source.index("function renderReports()", start)
    loader = source[start:end]
    clear_start = source.index("function clearAccountView()")
    clear_end = source.index('  $("requestLoginCode").addEventListener', clear_start)
    clear = source[clear_start:clear_end]

    assert "const requestSessionVersion = accountSessionVersion;" in loader
    assert "reportsLoadingSessionVersion === requestSessionVersion" in loader
    assert "const requestVersion = ++reportsRequestVersion;" in loader
    assert "requestVersion !== reportsRequestVersion || requestSessionVersion !== accountSessionVersion" in loader
    assert "if (requestVersion === reportsRequestVersion)" in loader
    assert "reportsRequestVersion += 1;" in clear
    assert "reportsLoading = false;" in clear
    assert "reportsLoadingSessionVersion = -1;" in clear
    assert '$("loadMoreReports").disabled = true;' in clear


def test_obsolete_report_request_cannot_clear_new_account_loading_state():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadReports({reset = true} = {})")
    end = source.index("function renderReports()", start)
    loader = source[start:end]

    finally_block = loader[loader.index("    } finally {"):]
    assert "if (requestVersion === reportsRequestVersion)" in finally_block
    assert "reportsLoading = false;" in finally_block
    assert "reportsLoadingSessionVersion = -1;" in finally_block


def test_saved_evidence_request_is_invalidated_on_account_switch():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadEvidencePage()")
    end = source.index('$("previousEvidencePage").addEventListener', start)
    loader = source[start:end]
    clear_start = source.index("function clearAccountView()")
    clear_end = source.index('  $("requestLoginCode").addEventListener', clear_start)
    clear = source[clear_start:clear_end]

    assert "const requestSessionVersion = accountSessionVersion;" in loader
    assert "const requestVersion = ++evidenceRequestVersion;" in loader
    assert "const requestReportId = activeEvidenceReportId;" in loader
    assert "requestSessionVersion !== accountSessionVersion" in loader
    assert "activeEvidenceReportId !== requestReportId" in loader
    assert "if (requestVersion === evidenceRequestVersion)" in loader
    assert "evidenceRequestVersion += 1;" in clear
    assert "evidenceLoading = false;" in clear
    assert "evidenceLoadingSessionVersion = -1;" in clear


def test_saved_report_actions_do_not_update_a_new_account_view():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("function renderReports()")
    end = source.index("async function loadEvidencePage()", start)
    renderer = source[start:end]

    assert renderer.count("const operationSessionVersion = accountSessionVersion;") == 4
    assert renderer.count("if (operationSessionVersion !== accountSessionVersion) return;") == 3
    assert renderer.count("if (operationSessionVersion === accountSessionVersion) setStatus(") == 3
    assert "finally { if (operationSessionVersion === accountSessionVersion) send.disabled = false; }" in renderer


def test_closing_evidence_panel_invalidates_pending_request():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index('$("closeEvidence").addEventListener')
    end = source.index('$("applyReportFilter").addEventListener', start)
    handler = source[start:end]

    assert "evidenceRequestVersion += 1;" in handler
    assert "evidenceLoading = false;" in handler
    assert "activeEvidenceReportId = null;" in handler


def test_selecting_another_report_supersedes_pending_evidence_request():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadEvidencePage()")
    end = source.index('$("previousEvidencePage").addEventListener', start)
    loader = source[start:end]
    open_start = source.index("const openEvidence = async (kind) =>")
    open_end = source.index("const evidence =", open_start)
    opener = source[open_start:open_end]

    assert "const requestVersion = ++evidenceRequestVersion;" in loader
    assert "evidenceLoading && evidenceLoadingSessionVersion" not in loader
    assert "activeEvidenceReportId = item.id;" in opener
    assert "await loadEvidencePage();" in opener
    assert "requestVersion !== evidenceRequestVersion" in loader


def test_profile_load_ignores_response_from_previous_account_session():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadProfile()")
    end = source.index("async function loadBranding()", start)
    loader = source[start:end]

    assert "const requestSessionVersion = accountSessionVersion;" in loader
    assert loader.count("requestSessionVersion !== accountSessionVersion") == 2
    assert loader.index("requestSessionVersion !== accountSessionVersion") < loader.index('$("profileName").value')
    assert loader.rindex("requestSessionVersion !== accountSessionVersion") < loader.index('$("profileMeta").textContent')


def test_branding_and_logo_load_ignore_previous_account_session():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadBranding()")
    end = source.index("async function saveBranding()", start)
    loader = source[start:end]

    assert "const requestSessionVersion = accountSessionVersion;" in loader
    assert loader.count("requestSessionVersion !== accountSessionVersion") == 4
    assert loader.index("requestSessionVersion !== accountSessionVersion") < loader.index('$("brandName").value')
    assert loader.index("await api(\"/api/v1/account/branding/logo\")") < loader.rindex("requestSessionVersion !== accountSessionVersion")
    assert loader.rindex("requestSessionVersion !== accountSessionVersion") < loader.index("URL.createObjectURL(logoBlob)")


def test_usage_load_ignores_response_from_previous_account_session():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadUsage()")
    end = source.index("let activityRows", start)
    loader = source[start:end]

    assert "const requestSessionVersion = accountSessionVersion;" in loader
    assert loader.count("requestSessionVersion !== accountSessionVersion") == 2
    assert loader.index("requestSessionVersion !== accountSessionVersion") < loader.index("renderUsageHistory(usage.history)")
    assert loader.rindex("requestSessionVersion !== accountSessionVersion") < loader.index('$("usageSummary").textContent')


def test_branding_mutations_do_not_update_a_different_account_after_switch():
    source = PORTAL.read_text(encoding="utf-8")
    for name, end in [
        ("async function saveBranding()", "async function uploadBrandLogo()"),
        ("async function uploadBrandLogo()", "async function removeBrandLogo()"),
        ("async function removeBrandLogo()", "async function loadAgencyUsage("),
    ]:
        start = source.index(name)
        finish = source.index(end, start + len(name))
        handler = source[start:finish]
        assert "const operationSessionVersion = accountSessionVersion;" in handler
        assert "operationSessionVersion !== accountSessionVersion" in handler
        assert "operationSessionVersion === accountSessionVersion" in handler


def test_agency_dashboard_rechecks_session_after_team_refresh():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadAgencyDashboard(")
    end = source.index("async function refreshWebsiteStatus(", start)
    loader = source[start:end]

    team_refresh = loader.index("await loadAgencyTeam();")
    session_guard = loader.index(
        "if (requestVersion !== agencyClientRequestVersion || sessionVersion !== accountSessionVersion) return;",
        team_refresh,
    )
    render_clients = loader.index('const container = $("agencyClients");', team_refresh)

    assert team_refresh < session_guard < render_clients


def test_bulk_scan_submission_accepts_passwordless_customer_sessions():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function submitBulkScans()")
    end = source.index('$("submitBulkScans").addEventListener', start)
    handler = source[start:end]

    assert "if (!credential && !sessionToken)" in handler
    assert "const operationSessionVersion = accountSessionVersion;" in handler
    assert "if (operationSessionVersion !== accountSessionVersion) return;" in handler
    assert "if (operationSessionVersion === accountSessionVersion) setStatus(\"bulkScanStatus\", error.message, \"error\");" in handler
    assert "if (operationSessionVersion === accountSessionVersion) button.disabled = !auditAccess;" in handler


def test_passwordless_customer_sessions_can_generate_wordpress_link_codes():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index('$("generateWordPressLinkCode").addEventListener')
    end = source.index('$("copyWordPressLinkCode").addEventListener', start)
    handler = source[start:end]

    assert "if (!credential && !sessionToken)" in handler
    assert "button.disabled = !credential && !sessionToken;" in handler


def test_passwordless_customer_sessions_can_run_comprehensive_audits():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index('$("auditForm").addEventListener')
    end = source.index('})();', start)
    handler = source[start:end]

    assert 'if (!credential && !sessionToken)' in handler
    assert 'api("/api/v1/comprehensive-audit?' in handler


def test_agency_team_mutations_stop_after_customer_account_switch():
    source = PORTAL.read_text(encoding="utf-8")
    team_start = source.index("async function loadAgencyTeam(")
    invite_start = source.index("async function inviteAgencyTeam(", team_start)
    team_loader = source[team_start:invite_start]

    assert team_loader.count("const operationSessionVersion = accountSessionVersion;") == 3
    assert team_loader.count("if (operationSessionVersion !== accountSessionVersion) return;") >= 6
    assert 'if (operationSessionVersion === accountSessionVersion) setStatus("agencyStatus", error.message, "error");' in team_loader
    assert "if (operationSessionVersion === accountSessionVersion) saveAccess.disabled = false;" in team_loader

    create_start = source.index("async function createAgencyClient(", invite_start)
    usage_start = source.index("function renderUsageHistory(", create_start)
    invite_handler = source[invite_start:create_start]
    create_handler = source[create_start:usage_start]

    for handler in (invite_handler, create_handler):
        assert "const operationSessionVersion = accountSessionVersion;" in handler
        assert "if (operationSessionVersion !== accountSessionVersion) return;" in handler
        assert "if (operationSessionVersion === accountSessionVersion) setStatus(\"agencyStatus\", error.message, \"error\");" in handler
        assert "if (operationSessionVersion === accountSessionVersion) button.disabled = !credential && !sessionToken;" in handler


def test_agency_dashboard_stops_between_requests_after_account_switch():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadAgencyDashboard(")
    end = source.index("async function refreshWebsiteStatus(", start)
    loader = source[start:end]

    provision = loader.index('const provision = await api("/api/v1/account/agency"')
    first_guard = loader.index("if (requestVersion !== agencyClientRequestVersion || sessionVersion !== accountSessionVersion) return;", provision)
    provision_json = loader.index("const agency = await provision.json();", first_guard)
    second_guard = loader.index("if (requestVersion !== agencyClientRequestVersion || sessionVersion !== accountSessionVersion) return;", provision_json)
    clients_request = loader.index('const response = await api("/api/v1/account/agency/clients?', second_guard)
    third_guard = loader.index("if (requestVersion !== agencyClientRequestVersion || sessionVersion !== accountSessionVersion) return;", clients_request)

    assert provision < first_guard < provision_json < second_guard < clients_request < third_guard


def test_agency_client_actions_are_scoped_to_the_originating_session():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadAgencyDashboard(")
    end = source.index("async function loadAgencyClientAuditResults(", start)
    dashboard = source[start:end]

    assert dashboard.count("const operationSessionVersion = accountSessionVersion;") >= 4
    assert dashboard.count("if (operationSessionVersion !== accountSessionVersion) return;") >= 8
    assert 'if (operationSessionVersion === accountSessionVersion) setStatus("agencyStatus", error.message, "error");' in dashboard


def test_website_inventory_actions_do_not_write_into_a_new_account_view():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadWebsites(")
    end = source.index("const scanBatchPageSize", start)
    loader = source[start:end]

    assert loader.count("const operationSessionVersion = accountSessionVersion;") == 3
    assert "if (operationSessionVersion !== accountSessionVersion) return;" in loader
    assert "if (operationSessionVersion === accountSessionVersion) setStatus(\"connectStatus\", error.message || \"Website label update failed.\", \"error\");" in loader
    assert "if (operationSessionVersion === accountSessionVersion) {\n              historyLoading = false;\n              moreHistory.disabled = false;\n              view.disabled = false;" in loader
    history_loader = loader[loader.index("const loadHistoryPage"):loader.index("const moreHistory")]
    response_guard = history_loader.index("if (operationSessionVersion !== accountSessionVersion) return;")
    response_status = history_loader.index("if (!response.ok)")
    json_parse = history_loader.index("const detailData = await response.json();")
    json_guard = history_loader.index("if (operationSessionVersion !== accountSessionVersion) return;", response_guard + 1)
    assert response_guard < response_status < json_parse < json_guard


def test_bulk_scan_cancellation_does_not_refresh_old_batch_in_new_account():
    source = PORTAL.read_text(encoding="utf-8")
    start = source.index("async function loadScanBatches(")
    end = source.index("async function loadScanBatchDetail(", start)
    loader = source[start:end]

    refresh = loader.index("await loadScanBatches();")
    session_guard = loader.index("if (operationSessionVersion !== accountSessionVersion) return;", refresh)
    detail_refresh = loader.index("await loadScanBatchDetail(batch.id);", session_guard)

    assert refresh < session_guard < detail_refresh

def test_agency_audit_panels_ignore_stale_concurrent_requests():
    source = PORTAL.read_text(encoding="utf-8")
    results_start = source.index("async function loadAgencyClientAuditResults(")
    history_start = source.index("async function loadAgencyClientAudits(", results_start)
    team_start = source.index("async function loadAgencyTeam(", history_start)
    results_loader = source[results_start:history_start]
    history_loader = source[history_start:team_start]

    for loader, marker in (
        (results_loader, "auditResultsRequestVersion"),
        (history_loader, "auditHistoryRequestVersion"),
    ):
        assert f"target.dataset.{marker}" in loader
        assert "const sessionVersion = accountSessionVersion;" in loader
        assert "const isCurrentRequest = () =>" in loader
        assert "sessionVersion === accountSessionVersion" in loader
        request = loader.index("const response = await api(")
        response_guard = loader.index("if (!isCurrentRequest()) return;", request)
        json_parse = loader.index("const data = await response.json();", response_guard)
        json_guard = loader.index("if (!isCurrentRequest()) return;", json_parse)
        assert request < response_guard < json_parse < json_guard

    assert "if (isCurrentRequest()) {" in results_loader
    assert "if (!isCurrentRequest()) return;" in history_loader
