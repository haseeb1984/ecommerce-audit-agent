# Ecommerce Audit Agent Review Gaps

## Current verification snapshot — 2026-12-18

- Implementation branch: `feat/customer-portal-completion`, based on `main` at handover commit `f8cb5b1`.
- Latest merge commit is `a8e9d2d5b2cedb396f38dbfda21aa55d904e2aa2`; PR #364 is merged and must not be redone.

- Latest code commit with full repository CI evidence: `de7a2b89b48d8deb0f58a3cec218dddbaa2c0388`, GitHub Actions run [#50143767278](https://github.com/haseeb1984/ecommerce-audit-agent/actions/runs/50143767278): **1,645 passed, 216 warnings**.
- All required workflow steps passed: dependency pin/hash verification, development dependency installation, vulnerability audit, resolved-version recording, Python compilation, PHP lint, embedded frontend JavaScript syntax, synthetic PDF generation/upload, and WordPress theme/customer-plugin package builds/uploads.
- The six dependency upgrades (SQLAlchemy 2.1.10, asyncmy 0.3.0, FastAPI 0.167.0, Uvicorn 0.56.0, Playwright 1.66.0 and ReportLab 5.1.3) are integrated on the active branch. The vulnerability audit passed on this exact commit.
- Real-public-website browser/PDF smoke-test steps were skipped. They remain unverified.
- PR #364 remains open, draft and unmerged. `main` was not changed. No branch was deleted, no Dependabot PR was closed, and no production deployment or migration was performed.
- Repository CI is not production acceptance. Staging database/schema acceptance, Hostinger storage bridge deployment/lifecycle tests, live Paddle lifecycle, real SMTP inbox delivery, WordPress runtime acceptance and controlled customer-site audits remain separate release gates.

## Current release and runtime gaps

- **Staging database acceptance:** verify the required Supabase PostgreSQL and existing Hostinger WordPress MySQL schemas independently. Confirm migrations against the actual schema history; do not create a second Hostinger database or blindly replay incremental migrations after a fresh baseline.
- **Private report storage:** deploy/test the PHP bridge only in an approved non-production environment first. Verify private-folder/config direct access denial, signed upload/download/delete, nonce replay rejection, logo lifecycle, report retention and cleanup retry behavior.
- **Cross-database lifecycle:** fault-test billing mirror, customer lifecycle and email-identity outboxes with partial commits, retries, duplicate events, worker restarts and ordered per-license delivery.
- **Paddle billing:** complete controlled sandbox lifecycle acceptance for checkout, subscription updates/cancellation, delayed payment failures, reconciliation, billing portal and webhook retry/idempotency. Do not repeat a payment merely to investigate an old notification response.
- **Email delivery:** verify account login/email-change, agency invitation, license delivery and opt-in report email with a controlled inbox. CI and mocked tests do not prove SMTP delivery.
- **Admin/customer authorization:** verify every admin action and customer/agency route against staging identities, including account-wide actions, exact-email confirmation, operator reason, role/workspace grants, session revocation and API-key ownership.
- **WordPress runtime:** install/upgrade/uninstall the customer plugin and separately verify standard and agency connect/disconnect, stale-credential behavior, status refresh and marketing contact flow on a non-production site.
- **Worker operations:** verify scheduled invocation, lease renewal/loss, retry/defer/cancel, multi-worker contention, network egress restrictions and recovery after database/provider outages.
- **Audit/report acceptance:** run controlled public test stores, inspect actual evidence and limitations, and review real generated PDFs. Automated checks remain bounded and do not establish full WCAG conformance, active penetration testing, Google indexing, analytics attribution or conversion impact.
- **Tenant and privacy controls:** complete staging verification of API, database, session, billing and report-download isolation; verify no credentials, signed URLs, query secrets or cross-tenant data appear in PDFs, logs or admin responses.

## Known source-level limitations to retain

- Browser-worker replay protection uses a bounded in-memory cache, not a durable cross-instance replay ledger. Verify whether the deployed topology and network controls make this acceptable.
- Browser egress defense relies partly on deployment/network-level outbound restrictions to mitigate DNS rebinding and browser-process escape. Application-level DNS checks alone are not sufficient evidence.
- Bulk scan workflows span Hostinger MySQL operational records and Supabase PostgreSQL licensing/audit records. Exercise partial-commit and reconciliation paths against production-like staging databases.
- Customer authentication, agency roles, email-code throttling, cookie attributes, CSRF exposure and token rotation require route-by-route security acceptance; a passing unit test or one protected route does not prove every route.
- Browser screenshots are not configured as durable standalone evidence objects; report screenshots are embedded from the audit process/memory. Keep UI/report wording consistent with this boundary.

## Historical verification notes

- The older 547-passed / 33-failed figure is a historical snapshot only. It is superseded as a repository test result by the 18 December 2026 CI run above and must not be quoted as current.
- A read-only Vercel environment inventory dated 2026-11-24 recorded missing Hostinger database/storage, account-auth, cron and public-contact configuration names. Treat that inventory as historical until rechecked; no secret values were read.
- A 2026-11-27 review recorded a Paddle notification HTTP 503 discrepancy despite a corresponding delivered event. Reconcile against the current provider event/notification record before release; do not repeat a payment.
- Earlier source reviews confirmed passwordless sessions, agency workspaces, worker lease handling, admin/customer lifecycle controls and billing outboxes exist in code. Remaining work is release/runtime fault and security acceptance, not treating those modules as absent.
