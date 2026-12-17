import pytest

from pathlib import Path


def test_admin_customer_detail_ignores_stale_account_responses_and_signout_invalidates_requests():
    source = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text()
    assert "let customerDetailRequestVersion = 0;" in source
    assert "const requestVersion=++customerDetailRequestVersion;" in source
    assert "if(requestVersion!==customerDetailRequestVersion" in source
    assert "customerDirectoryRequestVersion++;customerDetailRequestVersion++;" in source
    assert 'selectedCustomerEmail="";' in source


def test_admin_customer_directory_merges_legacy_and_operational_identities():
    from datetime import datetime, timezone, timedelta
    from types import SimpleNamespace

    from main import _merge_admin_customer_directory_candidates

    recent = datetime(2026, 11, 7, 10, 0, tzinfo=timezone.utc)
    operational = [
        SimpleNamespace(email="shared@example.com", activity_at=recent),
        SimpleNamespace(email="operational-only@example.com", activity_at=None),
    ]
    legacy = [
        SimpleNamespace(email="shared@example.com", activity_at=recent - timedelta(days=1)),
        SimpleNamespace(email="legacy-only@example.com", activity_at=recent - timedelta(days=2)),
    ]

    merged = _merge_admin_customer_directory_candidates(operational, legacy)

    assert [item["email"] for item in merged] == [
        "shared@example.com",
        "legacy-only@example.com",
        "operational-only@example.com",
    ]
    assert merged[0]["activity_at"] == recent


def test_admin_customer_directory_resolves_page_licenses_in_one_batched_query():
    import inspect

    from main import admin_customer_directory

    source = inspect.getsource(admin_customer_directory)
    assert "page_license_keys = sorted({" in source
    assert "page_license_rows = (await db.execute(" in source
    assert "license_by_key = {item.license_key: item for item in page_license_rows}" in source
    assert "license_by_key[license_key]" in source
    assert "await db.execute(" not in source[source.index("items = []"):source.index('return {"items": items')]


def test_admin_customer_directory_counts_cross_database_email_union_with_sorted_streams():
    import asyncio

    from main import _count_sorted_admin_customer_email_union

    async def values(items):
        for item in items:
            yield item

    assert asyncio.run(_count_sorted_admin_customer_email_union(
        values(["a@example.com", "b@example.com", "d@example.com"]),
        values(["b@example.com", "c@example.com", "d@example.com", "e@example.com"]),
    )) == 5


def test_admin_customer_directory_streams_distinct_email_counts_and_closes_both_streams():
    import inspect

    from main import admin_customer_directory

    source = inspect.getsource(admin_customer_directory)
    assert "operational_email_stream = await operational_db.stream(" in source
    assert "legacy_email_stream = await db.stream(" in source
    assert "_count_sorted_admin_customer_email_union(" in source
    assert "await operational_email_stream.close()" in source
    assert "await legacy_email_stream.close()" in source
    assert "operational_emails = set(" not in source
    assert "legacy_emails = set(" not in source

    assert "offset: int = Query(default=0, ge=0, le=10000)" in source
    assert "candidate_limit = offset + limit" in source


def test_admin_customer_detail_streams_all_identity_keys_and_paginates_license_inventory():
    import inspect

    from main import admin_customer_account_detail

    source = inspect.getsource(admin_customer_account_detail)
    assert 'license_limit: int = Query(default=100, ge=1, le=100)' in source
    assert 'license_offset: int = Query(default=0, ge=0, le=1000000)' in source
    assert 'CREATE TEMP TABLE admin_customer_identity_keys' in source
    assert 'identity_values.fetchmany(500)' in source
    assert 'ON CONFLICT (license_key) DO NOTHING' in source
    assert 'await identity_key_stream.close()' in source
    assert 'identity_keys_truncated' not in source
    assert 'select(sql_func.count()).select_from(matched_license_ids)' in source
    assert '.offset(license_offset).limit(license_limit)' in source
    assert '"has_more": license_offset + len(rows) < license_total' in source


def test_admin_customer_detail_ui_supports_load_more_license_pages():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text()
    assert 'Load more licenses' in source
    assert 'license_offset=' in source
    assert 'license_page.has_more' in source
    assert 'identity_keys_truncated' not in source


def test_admin_customer_note_chooses_canonical_key_with_database_minima():
    import inspect

    from main import admin_add_customer_note

    source = inspect.getsource(admin_add_customer_note)
    assert 'select(sql_func.min(operational_note_keys.c.license_key))' in source
    assert 'sql_func.min(SoftwareLicense.license_key)' in source
    assert 'candidate_note_keys = [key for key in (operational_note_key, legacy_note_key) if key]' in source
    assert 'note_license_keys = set(' not in source
    assert 'note_license_keys.update(' not in source


def test_account_wide_customer_lifecycle_actions_stream_and_lock_in_bounded_batches():
    import inspect

    from main import admin_customer_account_action

    source = inspect.getsource(admin_customer_account_action)
    assert "CREATE TEMP TABLE admin_customer_action_license_keys" in source
    assert "identity_stream = await operational_db.stream(operational_identity_query)" in source
    assert "identity_values.fetchmany(500)" in source
    assert "await identity_stream.close()" in source
    assert "locked_stream = await db.stream(locked_query)" in source
    assert "locked_rows.fetchmany(500)" in source
    assert ".order_by(SoftwareLicense.id.asc())" in source
    assert ".with_for_update()" in source
    assert "db.add_all(lifecycle_events)" in source
    assert '"license_count": license_count' in source
    assert "account_license_keys = set(" not in source
    assert "ids = set(" not in source
    assert "legacy_ids = (" not in source


def test_account_wide_customer_lifecycle_mirror_uses_operational_subquery_not_python_key_list():
    import inspect

    from main import admin_customer_account_action

    source = inspect.getsource(admin_customer_account_action)
    mirror_block = source[source.index("operational_license_keys ="):source.index("await operational_db.commit()")]
    assert "CustomerBillingEvent.recipient_email" in mirror_block
    assert "CustomerAccount.email" in mirror_block
    assert "CustomerSession.license_key.in_(operational_license_keys)" in mirror_block
    assert "in_(license_keys)" not in mirror_block
    assert "license_keys = set(" not in mirror_block
    assert "license_keys = [" not in mirror_block


def test_admin_primary_client_directory_ignores_stale_search_and_filter_responses():
    source = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text(encoding="utf-8")
    start = source.index("async function loadClientPage")
    end = source.index("async function refresh()", start)
    loader = source[start:end]

    assert "clientPageRequestVersion=0" in source
    assert "const requestSessionVersion=adminSessionVersion,requestVersion=++clientPageRequestVersion;" in loader
    assert "requestedSearch!==$(\"search\").value.trim()" in loader
    assert "requestedStatus!==$(\"clientStatusFilter\").value" in loader
    assert "requestedTier!==$(\"clientTierFilter\").value.trim()" in loader
    assert loader.index("requestVersion!==clientPageRequestVersion") < loader.index("render(data)")


def test_admin_logout_invalidates_primary_client_directory_requests():
    source = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text(encoding="utf-8")
    start = source.index("function clearAdminData")
    end = source.index('$("createClientApiKey")', start)
    clear = source[start:end]

    assert "clientPageRequestVersion++" in clear


@pytest.mark.asyncio
async def test_admin_customer_directory_rejects_unbounded_candidate_offset(client):
    response = await client.get("/api/v1/admin/customers?offset=10001")
    assert response.status_code == 422


def test_admin_client_session_and_wordpress_load_errors_ignore_stale_detail():
    source = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text(encoding="utf-8")

    sessions_start = source.index("async function loadClientSessions")
    sessions_end = source.index("async function revokeClientSessions", sessions_start)
    sessions = source[sessions_start:sessions_end]
    wordpress_start = source.index("async function loadClientWordPressLinks")
    wordpress_end = source.index("async function adminDisconnectWordPressSite", wordpress_start)
    wordpress = source[wordpress_start:wordpress_end]

    guard = "expectedDetailVersion===clientDetailVersion&&currentHistoryId===id"
    assert sessions.count(guard) >= 3
    assert wordpress.count(guard) >= 3
    assert "catch(error){if(expectedDetailVersion===clientDetailVersion&&currentHistoryId===id)container.replaceChildren" in sessions
    assert "catch(error){if(expectedDetailVersion===clientDetailVersion&&currentHistoryId===id)container.replaceChildren" in wordpress
    assert "catch(error){more.disabled=false;status(error.message" not in sessions
    assert "catch(error){more.disabled=false;status(error.message" not in wordpress

def test_admin_customer_detail_pagination_and_notes_ignore_stale_refreshes():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text(encoding="utf-8")
    start = source.index("async function loadCustomerAccount(")
    end = source.index("\nasync function ", start)
    loader = source[start:end]

    stale_guard = "if(requestVersion!==customerDetailRequestVersion||selectedCustomerEmail!==d.email)return;"
    assert loader.count(stale_guard) == 5
    assert loader.count("if(requestVersion===customerDetailRequestVersion&&selectedCustomerEmail===d.email){more.disabled=false;status(e.message,\"error\")}") == 5
    assert "const noteEmail=d.email,noteDetailVersion=requestVersion;" in loader
    assert "if(noteDetailVersion!==customerDetailRequestVersion||selectedCustomerEmail!==noteEmail)return;" in loader
    assert "await loadCustomerAccount(noteEmail);" in loader
    assert "if(noteDetailVersion===customerDetailRequestVersion&&selectedCustomerEmail===noteEmail)status(e.message,\"error\")" in loader

def test_admin_customer_actions_refresh_only_the_confirmed_detail():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text(encoding="utf-8")
    start = source.index("async function runCustomerAccountAction(")
    end = source.index("\n$(\"customerDirectoryPrev\")", start)
    action = source[start:end]

    assert "const targetEmail=selectedCustomerEmail,targetDetailVersion=customerDetailRequestVersion;" in action
    assert 'confirm_email:targetEmail' in action
    assert 'if(targetDetailVersion===customerDetailRequestVersion&&selectedCustomerEmail===targetEmail)await loadCustomerAccount(targetEmail);' in action
    assert 'labels[action]+" completed for "+targetEmail' in action
    assert "loadCustomerAccount(selectedCustomerEmail)" not in action


def test_admin_customer_subscription_actions_refresh_only_the_original_customer_detail():
    source = (Path(__file__).resolve().parents[1] / "admin_portal.html").read_text(encoding="utf-8")

    reconcile_start = source.index("async function reconcileCustomerSubscription(")
    cancel_start = source.index("async function cancelCustomerSubscription(", reconcile_start)
    account_action_start = source.index("async function runCustomerAccountAction(", cancel_start)
    reconcile = source[reconcile_start:cancel_start]
    cancel = source[cancel_start:account_action_start]

    guard = "if(targetDetailVersion===customerDetailRequestVersion&&selectedCustomerEmail===targetEmail)await loadCustomerAccount(targetEmail)"
    assert "const targetEmail=selectedCustomerEmail,targetDetailVersion=customerDetailRequestVersion;" in reconcile
    assert "const targetEmail=selectedCustomerEmail,targetDetailVersion=customerDetailRequestVersion;" in cancel
    assert guard in reconcile
    assert guard in cancel
    assert "loadCustomerAccount(selectedCustomerEmail)" not in reconcile
    assert "loadCustomerAccount(selectedCustomerEmail)" not in cancel

# Customer-detail inventory pagination contracts live with the admin directory
# race tests because they exercise the same selected-customer view lifecycle.
import inspect
from pathlib import Path

import main


def test_admin_client_sessions_endpoint_has_bounded_offset_pagination():
    source = inspect.getsource(main.admin_list_client_sessions)

    assert "limit: int = Query(default=50, ge=1, le=100)" in source
    assert "offset: int = Query(default=0, ge=0, le=1000000)" in source
    assert "select(func.count()).select_from(session_base.subquery())" in source
    assert "session_base.order_by(CustomerSession.created_at.desc(), CustomerSession.token_hash.desc())" in source
    assert '"has_more": offset + len(items) < total' in source


def test_admin_client_sessions_panel_exposes_load_more_and_stale_response_guard():
    portal = Path("admin_portal.html").read_text()

    assert '"Load more sessions"' in portal
    assert '/sessions?limit=50&offset=0' in portal
    assert '"/sessions?limit="+data.limit+"&offset="+(data.offset+data.limit)' in portal
    assert "expectedDetailVersion!==clientDetailVersion||currentHistoryId!==id" in portal


import inspect
from pathlib import Path

import main


def test_admin_client_wordpress_endpoint_has_bounded_offset_pagination():
    source = inspect.getsource(main.admin_list_client_wordpress_links)

    assert "limit: int = Query(default=50, ge=1, le=100)" in source
    assert "offset: int = Query(default=0, ge=0, le=1000000)" in source
    assert "select(func.count()).select_from(wordpress_base.subquery())" in source
    assert "wordpress_base.order_by(" in source
    assert ").offset(offset).limit(limit)" in source
    assert '"has_more": offset + len(rows) < total' in source


def test_admin_client_wordpress_panel_load_more_is_selection_guarded():
    portal = Path("admin_portal.html").read_text()

    assert '"Load more WordPress sites"' in portal
    assert '/wordpress-links?limit=50&offset=0' in portal
    assert '"/wordpress-links?limit="+data.limit+"&offset="+(data.offset+data.limit)' in portal
    assert "expectedDetailVersion!==clientDetailVersion||currentHistoryId!==id" in portal

