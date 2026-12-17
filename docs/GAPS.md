# Ecommerce Audit Agent Review Gaps

## Current verification snapshot — 2026-12-18

- Latest code commit with full repository CI evidence: `214de0ced81d7310943f2e284760b2e48ed1ae81`, GitHub Actions run [#50132014208](https://github.com/haseeb1984/ecommerce-audit-agent/actions/runs/50132014208): **1,645 passed, 216 warnings**. Dependency pin/hash verification, vulnerability audit, Python compilation, PHP lint, embedded frontend JavaScript syntax, synthetic PDF generation and WordPress package builds passed.
- Real-public-website browser/PDF smoke-test steps were skipped. They remain unverified.
- Subsequent branch commits update documentation only; the code tested by the cited run is unchanged. PR #364 remains draft, open and unmerged.
- Repository CI is not production acceptance. No live database migration, Hostinger storage deployment, production deployment, live Paddle lifecycle test, real SMTP inbox delivery, or customer-site audit is established by this run.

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
