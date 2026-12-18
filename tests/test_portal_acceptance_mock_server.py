import http.client
import json
import threading
from urllib.parse import urlsplit

import pytest

from scripts import portal_acceptance_mock_server as mock_api


@pytest.fixture
def mock_api_url(monkeypatch):
    monkeypatch.setattr(mock_api, "MOCK_CUSTOMER_PROFILE", {"client_name": "Synthetic Customer"})
    monkeypatch.setattr(mock_api, "MOCK_CUSTOMER_EMAIL", "customer@example.test")
    monkeypatch.setattr(mock_api, "MOCK_CUSTOMER_API_KEYS", [])
    monkeypatch.setattr(mock_api, "MOCK_EMAIL_CHANGE", None)
    monkeypatch.setattr(mock_api, "MOCK_AGENCY_ROLE", "viewer")
    monkeypatch.setattr(mock_api, "MOCK_AGENCY_BATCHES", [])
    monkeypatch.setattr(mock_api, "MOCK_AGENCY_REQUESTS", {})
    monkeypatch.setattr(mock_api, "MOCK_ADMIN_RETENTION_DAYS", 7)
    monkeypatch.setattr(mock_api, "MOCK_ADMIN_PACKAGES", [])
    server = mock_api.ThreadingHTTPServer(("127.0.0.1", 0), mock_api.PortalMockHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _request(
    base_url,
    method,
    path,
    *,
    payload=None,
    authenticated=True,
    agency_authenticated=False,
    admin_key=None,
):
    parsed = urlsplit(base_url)
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=2)
    body = None if payload is None else json.dumps(payload)
    headers = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if authenticated:
        headers["Authorization"] = f"Bearer {mock_api.MOCK_CUSTOMER_TOKEN}"
    if agency_authenticated:
        headers["Authorization"] = f"Bearer {mock_api.MOCK_AGENCY_TOKEN}"
    if admin_key is not None:
        headers["X-Admin-Key"] = admin_key
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        response_body = response.read()
        return response.status, json.loads(response_body)
    finally:
        connection.close()


def test_customer_profile_and_api_key_fixture_preserve_one_time_secret_contract(mock_api_url):
    status, profile = _request(
        mock_api_url,
        "PATCH",
        "/api/v1/account/profile",
        payload={"client_name": "Updated Synthetic Account"},
    )
    assert status == 200
    assert profile["client_name"] == "Updated Synthetic Account"

    status, created = _request(
        mock_api_url,
        "POST",
        "/api/v1/account/api-keys",
        payload={},
    )
    assert status == 201
    assert created["key"] == "eaa_test_secret_0001"

    status, listing = _request(mock_api_url, "GET", "/api/v1/account/api-keys")
    assert status == 200
    assert listing["items"][0]["key_prefix"] == "eaa_test_0001"
    assert "key" not in listing["items"][0]

    status, revoked = _request(
        mock_api_url,
        "DELETE",
        "/api/v1/account/api-keys/1",
    )
    assert status == 200
    assert revoked["status"] == "revoked"


def test_customer_email_change_fixture_requires_the_synthetic_challenge(mock_api_url):
    status, challenge = _request(
        mock_api_url,
        "POST",
        "/api/v1/account/auth/email-change/request-code",
        payload={"new_email": "updated@example.test"},
    )
    assert status == 202
    assert challenge["message"] == "Synthetic test code issued; no email was sent."

    status, rejected = _request(
        mock_api_url,
        "POST",
        "/api/v1/account/auth/email-change/verify-code",
        payload={"challenge_id": challenge["challenge_id"], "code": "000000"},
    )
    assert status == 400
    assert "invalid" in rejected["detail"].lower()

    status, updated = _request(
        mock_api_url,
        "POST",
        "/api/v1/account/auth/email-change/verify-code",
        payload={"challenge_id": challenge["challenge_id"], "code": "123456"},
    )
    assert status == 200
    assert updated["email"] == "updated@example.test"
    assert "no email was sent" in updated["message"].lower()


def test_mock_portal_pages_disclose_synthetic_in_memory_mode(mock_api_url):
    parsed = urlsplit(mock_api_url)
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=2)
    try:
        connection.request("GET", "/admin_portal.html")
        response = connection.getresponse()
        body = response.read().decode("utf-8")
    finally:
        connection.close()

    assert response.status == 200
    assert "Synthetic local acceptance mode" in body
    assert "writes are in-memory" in body
    assert "No database, Paddle, email, or external service is connected." in body


def test_mock_portal_admin_route_fails_closed_for_missing_and_wrong_keys(mock_api_url):
    status, _ = _request(
        mock_api_url,
        "GET",
        "/api/v1/admin/overview",
        authenticated=False,
    )
    assert status == 401

    status, _ = _request(
        mock_api_url,
        "GET",
        "/api/v1/admin/overview",
        authenticated=False,
        admin_key="wrong-key",
    )
    assert status == 403


def test_admin_mock_retention_and_package_writes_are_authenticated_and_in_memory(mock_api_url):
    status, rejected = _request(
        mock_api_url,
        "PUT",
        "/api/v1/admin/settings/report-retention?days=30",
        payload={},
        authenticated=False,
    )
    assert status == 401
    assert "administrator authentication" in rejected["detail"].lower()

    status, current = _request(
        mock_api_url,
        "GET",
        "/api/v1/admin/settings/report-retention",
        authenticated=False,
        admin_key=mock_api.MOCK_ADMIN_KEY,
    )
    assert status == 200
    assert current["retention_days"] == 7

    status, saved = _request(
        mock_api_url,
        "PUT",
        "/api/v1/admin/settings/report-retention?days=30",
        payload={},
        authenticated=False,
        admin_key=mock_api.MOCK_ADMIN_KEY,
    )
    assert status == 200
    assert saved["retention_days"] == 30

    status, rejected = _request(
        mock_api_url,
        "PUT",
        "/api/v1/admin/settings/report-retention?days=0",
        payload={},
        authenticated=False,
        admin_key=mock_api.MOCK_ADMIN_KEY,
    )
    assert status == 422
    assert "whole number" in rejected["detail"].lower()

    package_payload = {
        "tier": "pro",
        "label": "Synthetic Pro",
        "monthly_audit_allowance": 100,
        "max_concurrent_audits": 2,
        "paddle_price_id": "pri_mock123",
        "is_active": True,
    }
    status, created = _request(
        mock_api_url,
        "POST",
        "/api/v1/admin/packages",
        payload=package_payload,
        authenticated=False,
        admin_key=mock_api.MOCK_ADMIN_KEY,
    )
    assert status == 201
    assert created["status"] == "created"

    status, packages = _request(
        mock_api_url,
        "GET",
        "/api/v1/admin/packages",
        authenticated=False,
        admin_key=mock_api.MOCK_ADMIN_KEY,
    )
    assert status == 200
    assert packages["packages"] == [{
        "tier": "pro",
        "label": "Synthetic Pro",
        "monthly_audit_allowance": 100,
        "max_concurrent_audits": 2,
        "price_id": "pri_mock123",
        "is_active": True,
    }]

    status, rejected = _request(
        mock_api_url,
        "POST",
        "/api/v1/admin/packages",
        payload=package_payload,
        authenticated=False,
        admin_key=mock_api.MOCK_ADMIN_KEY,
    )
    assert status == 409
    assert "already exists" in rejected["detail"].lower()


def test_mock_agency_history_requires_agency_session_and_returns_empty_page(mock_api_url):
    status, rejected = _request(
        mock_api_url,
        "GET",
        "/api/v1/agency/team/workspaces/1/audits?limit=50&offset=0",
        authenticated=False,
    )
    assert status == 401
    assert "agency authentication" in rejected["detail"].lower()

    status, history = _request(
        mock_api_url,
        "GET",
        "/api/v1/agency/team/workspaces/1/audits?limit=50&offset=0",
        authenticated=False,
        agency_authenticated=True,
    )
    assert status == 200
    assert history["items"] == []
    assert history["page"]["limit"] == 50


def test_mock_agency_otp_rejects_invalid_code_without_creating_a_session(mock_api_url):
    status, challenge = _request(
        mock_api_url,
        "POST",
        "/api/v1/agency/team/auth/request-code",
        payload={"email": "analyst@example.test"},
        authenticated=False,
    )
    assert status == 200
    assert challenge["status"] == "sent"

    status, rejected = _request(
        mock_api_url,
        "POST",
        "/api/v1/agency/team/auth/verify-code",
        payload={"email": "analyst@example.test", "code": "000000"},
        authenticated=False,
    )
    assert status == 401
    assert "invalid" in rejected["detail"].lower()


def test_mock_agency_viewer_cannot_submit_an_audit_batch(mock_api_url):
    status, _ = _request(
        mock_api_url,
        "POST",
        "/api/v1/agency/team/auth/verify-code",
        payload={"email": "viewer@example.test", "code": "123456"},
        authenticated=False,
    )
    assert status == 200

    status, rejected = _request(
        mock_api_url,
        "POST",
        "/api/v1/agency/team/workspaces/1/scan-batches",
        payload={
            "urls": ["https://client.example.test/"],
            "request_id": "team-0123456789abcdef0123456789abcdef",
        },
        authenticated=False,
        agency_authenticated=True,
    )
    assert status == 403
    assert "cannot submit" in rejected["detail"].lower()


@pytest.mark.parametrize(
    ("email", "expected_role"),
    [
        ("analyst@example.test", "analyst"),
        ("admin@example.test", "admin"),
    ],
)
def test_mock_agency_audit_roles_are_host_scoped_and_appear_in_history(
    mock_api_url, email, expected_role
):
    status, _ = _request(
        mock_api_url,
        "POST",
        "/api/v1/agency/team/auth/verify-code",
        payload={"email": email, "code": "123456"},
        authenticated=False,
    )
    assert status == 200

    status, workspace = _request(
        mock_api_url,
        "GET",
        "/api/v1/agency/team/workspaces",
        authenticated=False,
        agency_authenticated=True,
    )
    assert status == 200
    assert workspace["items"][0]["role"] == expected_role

    status, rejected = _request(
        mock_api_url,
        "POST",
        "/api/v1/agency/team/workspaces/1/scan-batches",
        payload={
            "urls": ["https://other.example.test/"],
            "request_id": "team-0123456789abcdef0123456789abcdef",
        },
        authenticated=False,
        agency_authenticated=True,
    )
    assert status == 422
    assert "connected client host" in rejected["detail"].lower()

    status, queued = _request(
        mock_api_url,
        "POST",
        "/api/v1/agency/team/workspaces/1/scan-batches",
        payload={
            "urls": ["https://client.example.test/products/example"],
            "request_id": "team-0123456789abcdef0123456789abcdef",
        },
        authenticated=False,
        agency_authenticated=True,
    )
    assert status == 202
    assert queued == {"submitted_urls": 1, "batch_count": 1}

    status, retried = _request(
        mock_api_url,
        "POST",
        "/api/v1/agency/team/workspaces/1/scan-batches",
        payload={
            "urls": ["https://client.example.test/products/example"],
            "request_id": "team-0123456789abcdef0123456789abcdef",
        },
        authenticated=False,
        agency_authenticated=True,
    )
    assert status == 202
    assert retried == queued

    status, reused = _request(
        mock_api_url,
        "POST",
        "/api/v1/agency/team/workspaces/1/scan-batches",
        payload={
            "urls": ["https://client.example.test/other"],
            "request_id": "team-0123456789abcdef0123456789abcdef",
        },
        authenticated=False,
        agency_authenticated=True,
    )
    assert status == 409
    assert "different URL list" in reused["detail"]

    status, history = _request(
        mock_api_url,
        "GET",
        "/api/v1/agency/team/workspaces/1/audits?limit=50&offset=0",
        authenticated=False,
        agency_authenticated=True,
    )
    assert status == 200
    assert history["items"][0]["status"] == "queued"
    assert history["items"][0]["total_urls"] == 1
    assert history["page"]["total"] == 1
