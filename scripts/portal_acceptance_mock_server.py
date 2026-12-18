"""Loopback-only synthetic API for browser acceptance smoke tests."""

import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
PORTAL_FILES = {
    "/customer_portal.html": "customer_portal.html",
    "/agency_portal.html": "agency_portal.html",
    "/admin_portal.html": "admin_portal.html",
}
MOCK_CUSTOMER_TOKEN = "synthetic-customer-session"
MOCK_AGENCY_TOKEN = "synthetic-agency-session"
MOCK_ADMIN_KEY = "mock-admin-key"
MOCK_AGENCY_ROLE = "viewer"
MOCK_AGENCY_BATCHES = []
MOCK_AGENCY_REQUESTS = {}
MOCK_ADMIN_RETENTION_DAYS = 7
MOCK_ADMIN_PACKAGES = []
MAX_REQUEST_BYTES = 16 * 1024
MOCK_MODE_BANNER = (
    b'<aside role="note" aria-label="Synthetic test mode" '
    b'style="margin:8px auto;max-width:1180px;padding:8px 12px;border:1px solid #b45309;'
    b'border-radius:8px;background:#fff7ed;color:#7c2d12;font:600 14px/1.4 system-ui">'
    b'Synthetic local acceptance mode: API responses are fake; writes are in-memory and '
    b'discarded when the mock stops. No database, Paddle, email, or external service is connected.'
    b'</aside>'
)
MOCK_CUSTOMER_PROFILE = {"client_name": "Synthetic Customer"}
MOCK_CUSTOMER_EMAIL = "customer@example.test"
MOCK_CUSTOMER_API_KEYS = []
MOCK_EMAIL_CHANGE = None

OVERVIEW_SUMMARY = {
    "clients_total": 0,
    "clients_active": 0,
    "audits_this_month": 0,
    "audits_all_time": 0,
    "reports_saved": 0,
    "clients_inactive_or_expired": 0,
    "clients_expired": 0,
    "clients_expiring_7_days": 0,
    "clients_expiring_30_days": 0,
    "clients_without_expiry": 0,
    "clients_inactive_flag": 0,
    "active_audit_reservations": 0,
    "payment_webhook_events": 0,
}
OPERATIONS_COUNTS = {
    "total_licenses": 0,
    "inactive_licenses": 0,
    "expired_licenses": 0,
    "expiring_within_7_days": 0,
    "licenses_without_expiry": 0,
    "zero_or_negative_quota_licenses": 0,
    "active_but_expired_licenses": 0,
    "active_without_expiry": 0,
    "inactive_with_future_expiry": 0,
    "licenses_missing_tier": 0,
    "pending_payment_email_events": 0,
    "stale_payment_email_attempts": 0,
    "billing_attention_events": 0,
    "payment_failed_events": 0,
    "subscription_past_due_events": 0,
    "subscription_canceled_events": 0,
    "billing_mirror_pending_events": 0,
    "billing_mirror_due_events": 0,
    "billing_mirror_waiting_retry_events": 0,
    "expired_quota_reservations": 0,
    "active_quota_reservations": 0,
    "audit_and_operation_failures_24h": 0,
}


def _empty_page(limit=50):
    return {"offset": 0, "limit": limit, "total": 0, "has_more": False}


class PortalMockHandler(BaseHTTPRequestHandler):
    server_version = "PortalAcceptanceMock/1.0"
    sys_version = ""

    def log_message(self, _format, *_args):
        return

    def _send_json(self, status, payload):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length < 0 or length > MAX_REQUEST_BYTES:
            return None
        try:
            value = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def do_GET(self):
        path = urlsplit(self.path).path
        filename = PORTAL_FILES.get(path)
        if filename is not None:
            content = (WORKSPACE_ROOT / filename).read_bytes()
            if b"<body>" not in content:
                raise RuntimeError(f"Portal template is missing its body element: {filename}")
            content = content.replace(b"<body>", b"<body>" + MOCK_MODE_BANNER, 1)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        status, response = self._api_response("GET", path, None)
        self._send_json(status, response)

    def do_POST(self):
        path = urlsplit(self.path).path
        payload = self._read_json()
        if payload is None:
            self._send_json(400, {"detail": "Expected a bounded JSON object."})
            return
        status, response = self._api_response("POST", path, payload)
        self._send_json(status, response)

    def do_PATCH(self):
        path = urlsplit(self.path).path
        payload = self._read_json()
        if payload is None:
            self._send_json(400, {"detail": "Expected a bounded JSON object."})
            return
        status, response = self._api_response("PATCH", path, payload)
        self._send_json(status, response)

    def do_PUT(self):
        parsed = urlsplit(self.path)
        payload = self._read_json()
        if payload is None:
            self._send_json(400, {"detail": "Expected a bounded JSON object."})
            return
        status, response = self._api_response("PUT", parsed.path, payload, parsed.query)
        self._send_json(status, response)

    def do_DELETE(self):
        path = urlsplit(self.path).path
        status, response = self._api_response("DELETE", path, None)
        self._send_json(status, response)

    def _api_response(self, method, path, payload, query=""):
        if path == "/api/v1/billing/plans" and method == "GET":
            return 200, {
                "plans": [{
                    "tier": "starter",
                    "label": "Synthetic Starter",
                    "monthly_audit_allowance": 25,
                }],
            }

        if path == "/api/v1/account/auth/request-code" and method == "POST":
            return 200, {
                "message": "Synthetic test code issued; no email was sent.",
            }
        if path == "/api/v1/account/auth/verify-code" and method == "POST":
            if payload.get("code") != "123456":
                return 401, {"detail": "Synthetic test code is invalid."}
            return 200, {"access_token": MOCK_CUSTOMER_TOKEN}
        if path.startswith("/api/v1/account/") or path in {
            "/api/v1/reports",
            "/api/v1/scan-batches",
            "/api/v1/websites",
        }:
            if self.headers.get("Authorization") != f"Bearer {MOCK_CUSTOMER_TOKEN}":
                return 401, {"detail": "Synthetic customer authentication required."}
            return self._customer_response(method, path, payload)

        if path == "/api/v1/agency/team/auth/request-code" and method == "POST":
            return 200, {"status": "sent"}
        if path == "/api/v1/agency/team/auth/verify-code" and method == "POST":
            if payload.get("code") != "123456":
                return 401, {"detail": "Synthetic test code is invalid."}
            email = str(payload.get("email", "")).strip().lower()
            global MOCK_AGENCY_ROLE, MOCK_AGENCY_BATCHES, MOCK_AGENCY_REQUESTS
            MOCK_AGENCY_ROLE = {
                "analyst@example.test": "analyst",
                "admin@example.test": "admin",
            }.get(email, "viewer")
            MOCK_AGENCY_BATCHES = []
            MOCK_AGENCY_REQUESTS = {}
            return 200, {"access_token": MOCK_AGENCY_TOKEN}
        if path.startswith("/api/v1/agency/team/"):
            if self.headers.get("Authorization") != f"Bearer {MOCK_AGENCY_TOKEN}":
                return 401, {"detail": "Synthetic agency authentication required."}
            return self._agency_response(method, path, payload)

        if path.startswith("/api/v1/admin/"):
            supplied = self.headers.get("X-Admin-Key", "")
            if supplied != MOCK_ADMIN_KEY:
                status = 401 if not supplied else 403
                return status, {"detail": "Synthetic administrator authentication failed."}
            return self._admin_response(method, path, payload, query)

        return 404, {"detail": "No synthetic acceptance route is defined."}

    def _customer_response(self, method, path, payload):
        global MOCK_CUSTOMER_EMAIL, MOCK_EMAIL_CHANGE

        if method == "POST" and path in {
            "/api/v1/account/auth/logout",
            "/api/v1/account/auth/logout-all",
            "/api/v1/account/sessions/revoke-others",
        }:
            return 200, {"status": "ok", "revoked_count": 0}
        if method == "POST" and path == "/api/v1/account/auth/email-change/request-code":
            email = str(payload.get("new_email", "")).strip()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                return 422, {"detail": "Enter a valid synthetic test email."}
            MOCK_EMAIL_CHANGE = {
                "challenge_id": "synthetic-email-change-1",
                "email": email,
            }
            return 202, {
                "challenge_id": MOCK_EMAIL_CHANGE["challenge_id"],
                "message": "Synthetic test code issued; no email was sent.",
            }
        if method == "POST" and path == "/api/v1/account/auth/email-change/verify-code":
            if (
                MOCK_EMAIL_CHANGE is None
                or payload.get("challenge_id") != MOCK_EMAIL_CHANGE["challenge_id"]
                or payload.get("code") != "123456"
            ):
                return 400, {"detail": "Synthetic email-change challenge is invalid."}
            MOCK_CUSTOMER_EMAIL = MOCK_EMAIL_CHANGE["email"]
            MOCK_EMAIL_CHANGE = None
            return 200, {
                "email": MOCK_CUSTOMER_EMAIL,
                "message": "Synthetic account email updated; no email was sent.",
            }
        if method == "PATCH" and path == "/api/v1/account/profile":
            client_name = str(payload.get("client_name", "")).strip()
            if not client_name:
                return 422, {"detail": "Account name cannot be blank."}
            MOCK_CUSTOMER_PROFILE["client_name"] = client_name
            return 200, {
                **MOCK_CUSTOMER_PROFILE,
                "tier": "pro",
                "account_status": "active",
            }
        if method == "POST" and path == "/api/v1/account/api-keys":
            if len(MOCK_CUSTOMER_API_KEYS) >= 10:
                return 409, {"detail": "Synthetic API-key limit reached."}
            key_id = len(MOCK_CUSTOMER_API_KEYS) + 1
            key = {
                "id": key_id,
                "key_prefix": f"eaa_test_{key_id:04d}",
                "created_at": "2026-12-18T00:00:00Z",
            }
            MOCK_CUSTOMER_API_KEYS.append(key)
            return 201, {"key": f"eaa_test_secret_{key_id:04d}"}
        if method == "DELETE" and path.startswith("/api/v1/account/api-keys/"):
            key_id = path.rsplit("/", 1)[-1]
            remaining = [
                key for key in MOCK_CUSTOMER_API_KEYS
                if str(key["id"]) != key_id
            ]
            if len(remaining) == len(MOCK_CUSTOMER_API_KEYS):
                return 404, {"detail": "Synthetic API key not found."}
            MOCK_CUSTOMER_API_KEYS[:] = remaining
            return 200, {"status": "revoked"}
        if method != "GET":
            return 405, {"detail": "This synthetic route is read-only."}
        if path == "/api/v1/account/billing-history":
            return 200, {
                "account": {
                    "client_name": "Synthetic Customer",
                    "tier": "pro",
                    "is_active": True,
                },
                "items": [],
                "page": _empty_page(),
                "attention_items": [],
            }
        if path == "/api/v1/account/profile":
            return 200, {
                **MOCK_CUSTOMER_PROFILE,
                "tier": "pro",
                "account_status": "active",
            }
        if path == "/api/v1/account/auth/sessions":
            return 200, {
                "items": [{
                    "id": "synthetic-current-session",
                    "current": True,
                    "user_agent": "Synthetic browser",
                    "last_seen_at": "2026-12-18T00:00:00Z",
                    "expires_at": "2027-01-18T00:00:00Z",
                }],
            }
        if path == "/api/v1/account/usage":
            return 200, {
                "used": 0,
                "in_progress": 0,
                "monthly_limit": 100,
                "usage_percent": 0,
                "remaining": 100,
                "quota_state": "available",
                "plan_label": "Synthetic Pro",
                "tier": "pro",
                "features": {
                    "standard_audits": True,
                    "direct_api_access": True,
                },
                "history": [],
                "is_active": True,
                "entitlement_state": "active",
            }
        if path == "/api/v1/account/api-keys":
            return 200, {
                "items": list(MOCK_CUSTOMER_API_KEYS),
                "max_keys": 10,
                "can_create": True,
                "can_create_reason": "available",
            }
        if path == "/api/v1/account/activity":
            return 200, {"items": [], "page": _empty_page(20)}
        if path == "/api/v1/account/wordpress-sites":
            return 200, {"items": [], "page": _empty_page(100)}
        if path == "/api/v1/reports":
            return 200, {"reports": [], "total": 0}
        if path == "/api/v1/scan-batches":
            return 200, {"items": [], "page": _empty_page(25)}
        if path == "/api/v1/websites":
            return 200, {"items": [], "page": _empty_page(100)}
        return 404, {"detail": "No synthetic customer route is defined."}

    def _agency_response(self, method, path, payload):
        if method == "POST" and path == "/api/v1/agency/team/auth/logout":
            return 200, {"status": "ok"}
        if method == "POST" and path == "/api/v1/agency/team/workspaces/1/scan-batches":
            if MOCK_AGENCY_ROLE not in {"analyst", "admin"}:
                return 403, {"detail": "Synthetic workspace role cannot submit audits."}
            urls = payload.get("urls")
            request_id = str(payload.get("request_id", ""))
            if (
                not isinstance(urls, list)
                or not urls
                or len(urls) > 1000
                or not re.fullmatch(r"team-[0-9a-f]{32}", request_id)
            ):
                return 422, {"detail": "Synthetic audit batch request is invalid."}
            for value in urls:
                if not isinstance(value, str):
                    return 422, {"detail": "Synthetic audit URLs must be strings."}
                parsed = urlsplit(value)
                if (
                    parsed.scheme != "https"
                    or parsed.hostname != "client.example.test"
                    or parsed.username is not None
                    or parsed.password is not None
                ):
                    return 422, {
                        "detail": "Audit URLs must use HTTPS and match the connected client host."
                    }
            fingerprint = tuple(urls)
            previous = MOCK_AGENCY_REQUESTS.get(request_id)
            if previous is not None:
                if previous["fingerprint"] != fingerprint:
                    return 409, {
                        "detail": "Synthetic request ID was already used for a different URL list."
                    }
                return 202, previous["response"]
            batch_id = len(MOCK_AGENCY_BATCHES) + 1
            MOCK_AGENCY_BATCHES.append({
                "id": batch_id,
                "batch_number": batch_id,
                "status": "queued",
                "total_urls": len(urls),
                "completed": 0,
                "failed": 0,
                "created_at": "2026-12-18T00:00:00Z",
            })
            response = {
                "submitted_urls": len(urls),
                "batch_count": (len(urls) + 9) // 10,
            }
            MOCK_AGENCY_REQUESTS[request_id] = {
                "fingerprint": fingerprint,
                "response": response,
            }
            return 202, response
        if method != "GET":
            return 405, {"detail": "This synthetic route is read-only."}
        if path == "/api/v1/agency/team/auth/me":
            return 200, {"email": "synthetic-member@example.test", "role": MOCK_AGENCY_ROLE}
        if path == "/api/v1/agency/team/branding":
            return 200, {"brand_name": "Synthetic Agency", "primary_color": "#155a8a"}
        if path == "/api/v1/agency/team/workspaces":
            return 200, {
                "items": [{
                    "id": 1,
                    "display_name": "Assigned Test Client",
                    "role": MOCK_AGENCY_ROLE,
                    "website": {
                        "connected": True,
                        "connection_health": "healthy",
                        "site_host": "client.example.test",
                    },
                }],
            }
        if re.fullmatch(r"/api/v1/agency/team/workspaces/\d+/audits", path):
            return 200, {
                "items": list(MOCK_AGENCY_BATCHES),
                "page": {
                    **_empty_page(50),
                    "total": len(MOCK_AGENCY_BATCHES),
                },
            }
        if re.fullmatch(r"/api/v1/agency/team/workspaces/\d+/audit-results", path):
            return 200, {"items": [], "page": _empty_page(25)}
        return 404, {"detail": "No synthetic agency route is defined."}

    def _admin_response(self, method, path, payload, query):
        global MOCK_ADMIN_RETENTION_DAYS

        if path == "/api/v1/admin/overview":
            if method != "GET":
                return 405, {"detail": "This synthetic route is read-only."}
            return 200, {
                "summary": OVERVIEW_SUMMARY,
                "clients": [],
                "client_page": _empty_page(),
                "generated_at": "2026-12-18T00:00:00Z",
            }
        if path == "/api/v1/admin/settings/report-retention":
            if method == "GET":
                return 200, {
                    "retention_days": MOCK_ADMIN_RETENTION_DAYS,
                    "source": "hostinger_mysql",
                }
            if method == "PUT":
                query_values = parse_qs(query, keep_blank_values=True).get("days", [])
                if len(query_values) != 1 or not query_values[0].isdigit():
                    return 422, {"detail": "Enter a whole number from 1 to 3650."}
                days = int(query_values[0])
                if not 1 <= days <= 3650:
                    return 422, {"detail": "Enter a whole number from 1 to 3650."}
                MOCK_ADMIN_RETENTION_DAYS = days
                return 200, {
                    "retention_days": MOCK_ADMIN_RETENTION_DAYS,
                    "source": "hostinger_mysql",
                }
            return 405, {"detail": "Unsupported synthetic retention operation."}
        if path == "/api/v1/admin/customers":
            return 200, {"items": [], "page": _empty_page()}
        if path == "/api/v1/admin/operations":
            return 200, {
                "health": {
                    "database": "healthy",
                    "paddle_api_key_configured": True,
                    "paddle_webhook_secret_configured": True,
                    "smtp_configured": True,
                    "smtp_configuration_issues": [],
                    "admin_key_configured": True,
                },
                "counts": OPERATIONS_COUNTS,
                "license_attention": [],
                "pending_payment_events": [],
                "billing_attention_events": [],
                "billing_mirror_sync_events": [],
                "expired_reservations": [],
                "recent_failures": [],
            }
        if path == "/api/v1/admin/scan-operations":
            return 200, {
                "counts": {},
                "reconciliation_outboxes": {},
                "pending_sync_events": {},
                "failed_jobs": [],
                "failed_jobs_total": 0,
                "failed_jobs_has_more": False,
            }
        if path == "/api/v1/admin/agencies":
            return 200, {"items": [], "page": _empty_page()}
        if path == "/api/v1/admin/packages":
            if method == "POST":
                tier = str(payload.get("tier", "")).strip().lower()
                label = str(payload.get("label", "")).strip()
                price_id = payload.get("paddle_price_id")
                allowance = payload.get("monthly_audit_allowance")
                concurrency = payload.get("max_concurrent_audits")
                if tier not in {"starter", "pro", "business"}:
                    return 422, {"detail": "Unsupported synthetic package tier."}
                if any(package["tier"] == tier for package in MOCK_ADMIN_PACKAGES):
                    return 409, {"detail": "Synthetic package tier already exists."}
                if not label or len(label) > 100:
                    return 422, {"detail": "Synthetic package label is invalid."}
                if (
                    not isinstance(allowance, int)
                    or isinstance(allowance, bool)
                    or not 1 <= allowance <= 10000000
                    or not isinstance(concurrency, int)
                    or isinstance(concurrency, bool)
                    or not 1 <= concurrency <= 10000
                ):
                    return 422, {"detail": "Synthetic package limits are invalid."}
                if price_id is not None and not re.fullmatch(r"pri_[A-Za-z0-9]+", str(price_id)):
                    return 422, {"detail": "Synthetic Paddle price ID is invalid."}
                MOCK_ADMIN_PACKAGES.append({
                    "tier": tier,
                    "label": label,
                    "monthly_audit_allowance": allowance,
                    "max_concurrent_audits": concurrency,
                    "price_id": price_id,
                    "is_active": True,
                })
                return 201, {"status": "created"}
            if method != "GET":
                return 405, {"detail": "Unsupported synthetic package operation."}
            return 200, {"packages": list(MOCK_ADMIN_PACKAGES)}
        if path == "/api/v1/admin/actions":
            return 200, {"actions": [], "page": _empty_page(100)}
        if path == "/api/v1/admin/payment-events":
            return 200, {"items": [], "page": _empty_page(25)}
        if path == "/api/v1/admin/scan-jobs":
            return 200, {"items": [], "page": _empty_page(30)}
        return 404, {"detail": "No synthetic administrator route is defined."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8778)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), PortalMockHandler)
    print(f"Synthetic portal server listening at http://127.0.0.1:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
