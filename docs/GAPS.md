# Ecommerce Audit Agent Review Gaps

## Current verification snapshot — 2026-12-18

- Implementation branch: `feat/customer-portal-completion`, based on `main` at handover commit `f8cb5b1`.
- Latest merge commit is `a8e9d2d5b2cedb396f38dbfda21aa55d904e2aa2`; PR #364 is merged and must not be redone.

- Latest code commit with full repository CI evidence: `de7a2b89b48d8deb0f58a3cec218dddbaa2c0388`, GitHub Actions run [#50143767278](https://github.com/haseeb1984/ecommerce-audit-agent/actions/runs/50143767278): **1,645 passed, 216 warnings**.
- All required workflow steps passed: dependency pin/hash verification, development dependency installation, vulnerability audit, resolved-version recording, Python compilation, PHP lint, embedded frontend JavaScript syntax, synthetic PDF generation/upload, and WordPress theme/customer-plugin package builds/uploads.
- The six dependency upgrades (SQLAlchemy 2.1.10, asyncmy 0.3.0, FastAPI 0.167.0, Uvicorn 0.56.0, Playwright 1.66.0 and ReportLab 5.1.3) are integrated on the active branch. The vulnerability audit passed on this exact commit.
- Real-public-website browser/PDF smoke-test steps were skipped. They remain unverified.
- PR #364 is merged (per the handover); `main` was not modified in this current workspace. The active local branch is `feat/customer-portal-completion` at `5744c1d`, with pre-existing dirty changes preserved. No production deployment or migration was performed.
- Repository CI is not production acceptance. Staging database/schema acceptance, Hostinger storage bridge deployment/lifecycle tests, live Paddle lifecycle, real SMTP inbox delivery, WordPress runtime acceptance and controlled customer-site audits remain separate release gates.

## Current audit-evidence source implementation

- The isolated browser worker captures bounded viewport JPEGs for comprehensive audits (up to six pages, 256 KB each) and labels each with UTC capture time and 1365x900 viewport metadata. The signed client rejects responses over 3 MB; the API sanitizes the URL and metadata and the PDF renderer embeds a capture only for an exact affected-page URL match. Existing private PDF storage retains the finished report.
- Asynchronous bulk scans now request capture only when private storage is configured. Valid captures are persisted as private, checksum-verified objects only when the sanitized page URL exactly matches a finding; customer and agency APIs expose only authenticated image routes and generate PDFs on demand from authorized evidence.
- Focused source-only regression selection passed **104 tests** across capture bounds, client streaming/size/flag handling, async-worker behavior, PDF URL matching, and comprehensive-audit wiring. Python compilation and `git diff --check` passed. Tests used `--noconftest` and placeholder database URLs; no databases, browser deployment, target website, provider, or email service was contacted.
- Real Playwright execution and report retrieval against a controlled public test store remain unverified. This does not close the broader audit/report acceptance gate.

## Bulk-scan screenshot lifecycle source milestone — 2026-12-18

- Bulk scan workers persist bounded JPEG evidence in the private Hostinger storage bridge. `scan_evidence_files` records the owner license, job/result, attempt, sanitized URL, finding IDs, checksum, size, expiry and cleanup retry state; the durable row is committed before object I/O. Deterministic object keys and content-checked duplicate uploads make storage retries idempotent.
- Worker retries now re-download and checksum/size/signature-check existing `available` evidence. If the private object is missing or drifted, the row is marked failed and the same screenshot is re-uploaded before it is attached to the result.
- The latest API/agency test failures were diagnosed and fixed: a missing `select` import in `_agency_team_scan_job_scope`, and an identity mismatch that indexed the agency model as a dictionary instead of reading `owner_license_key`.
- A stale worker required-model contract and two `_execute_audit` test-double signatures were diagnosed and corrected. The implementation contract now includes `PlatformSetting`, `ScanEvidenceFile`, and `capture_issue_screenshots`.
- Result APIs strip internal evidence IDs and storage keys. Customer image/PDF routes scope to the authenticated license, job and result; agency teammate routes additionally require the active workspace and explicit team grant. Authorization locks are released before private-storage I/O, and PDFs are rendered on demand from checksum-verified images, avoiding a second persistent artifact.
- Evidence inherits the owner-managed report-retention duration. The existing authenticated daily report-retention endpoint deletes expired or superseded objects, retries failures fairly, and cleans unassociated uploads after a one-hour recovery window.
- Focused source-only selections passed:
  - **457** audit-engine tests;
  - **120** screenshot lifecycle/API/agency tests;
  - **68** integrated customer lifecycle/race tests;
  - **87** agency authorization/workspace tests;
  - **28** authentication/email/contact/session tests;
  - **45** worker-service tests;
  - **52** scan queue/reconciliation tests;
  - **24** mocked Paddle/billing tests.
  - **33** customer/admin/agency portal source/session contracts.
  A valid generated JPEG was rendered into a real in-memory private PDF. Python compilation, PHP lint and the embedded portal JavaScript syntax check also passed. Tests used `--noconftest` and placeholder database URLs; no database, migration, storage bridge, external site or provider was contacted.
- The fresh Hostinger schema and MySQL-only incremental migration are authored but unapplied. Existing-schema preflight, migration approval, actual private-object round-trip/cleanup, deployed browser-worker capture and authenticated browser/PDF acceptance remain open. No project-wide completion is claimed.

## Current release and runtime gaps

- **Staging database acceptance:** verify the required Supabase PostgreSQL and existing Hostinger WordPress MySQL schemas independently. Confirm migrations against the actual schema history; do not create a second Hostinger database or blindly replay incremental migrations after a fresh baseline.
- **Private report/evidence storage:** deploy/test the PHP bridge only in an approved non-production environment first. Verify private-folder/config direct access denial, signed upload/download/delete, nonce replay rejection, report/logo/screenshot lifecycles, retention and cleanup retry behavior.
- **Cross-database lifecycle:** fault-test billing mirror, customer lifecycle and email-identity outboxes with partial commits, retries, duplicate events, worker restarts and ordered per-license delivery.
- **Paddle billing:** complete controlled sandbox lifecycle acceptance for checkout, subscription updates/cancellation, delayed payment failures, reconciliation, billing portal and webhook retry/idempotency. Do not repeat a payment merely to investigate an old notification response.
- **Email delivery:** verify account login/email-change, agency invitation, license delivery and opt-in report email with a controlled inbox. CI and mocked tests do not prove SMTP delivery.
- **Admin/customer authorization:** verify every admin action and customer/agency route against staging identities, including account-wide actions, exact-email confirmation, operator reason, role/workspace grants, session revocation and API-key ownership.
- **WordPress runtime:** install/upgrade/uninstall the customer plugin and separately verify standard and agency connect/disconnect, stale-credential behavior, status refresh and marketing contact flow on a non-production site.
- **Worker operations:** verify scheduled invocation, lease renewal/loss, retry/defer/cancel, multi-worker contention, network egress restrictions and recovery after database/provider outages.
- **Audit/report acceptance:** run controlled public test stores, inspect actual evidence and limitations, and review real generated PDFs. Automated checks remain bounded and do not establish full WCAG conformance, active penetration testing, Google indexing, analytics attribution or conversion impact.
- **Tenant and privacy controls:** complete staging verification of API, database, session, billing and report-download isolation; verify no credentials, signed URLs, query secrets or cross-tenant data appear in PDFs, logs or admin responses.

## Agency team portal source milestone — 2026-12-18

- `agency_portal.html` now shows assigned-workspace WordPress connection readiness, host, heartbeat health and last-seen time. Submission is disabled when there is no active connection; stale heartbeats are visible without blocking an otherwise active connection.
- `/api/v1/agency/team/workspaces` returns active-site health in one query scoped to the current authorized workspace page. Naive MySQL timestamps are normalized to UTC before serialization.
- Audit history refresh is labeled on demand; owner-managed team/member/workspace controls remain in the customer portal. Agency owner and team result views now expose evidence coverage/check outcomes and workspace-scoped private PDF downloads; source PDFs include the client workspace and entitled white-label identity. Non-production storage, authorization and browser/PDF acceptance remain open.
- Agency regression run: 104 passed with `--noconftest` and placeholder database URLs; no database fixtures/connections were used. Three existing deprecation warnings remain.
- Browser UX, real WordPress heartbeat behavior, PostgreSQL/MySQL concurrency and staging acceptance remain unverified. See `docs/agency-portal-requirement-matrix.md` for requirement-level status.

## Account lifecycle and billing session safety — 2026-12-18

- Customer profile-save and Paddle billing-portal actions now capture the account-session generation and ignore stale results, errors and button-state updates after disconnect/account switch. A stale billing-portal response cannot redirect the newly connected account.
- Paddle transaction creation explicitly enables hosted checkout (the provider default is `false`), and the customer UI serializes plan selections and snapshots the validated email. No-database route/UI regressions cover these behaviors.
- Focused account lifecycle/billing/Paddle selection: **133 passed** with `--noconftest`; an additional Paddle provider-helper selection passed **19 tests**. This includes raw-body webhook signature acceptance/rejection and delayed-failure idempotency contracts. Placeholder database URLs were used; no database fixtures/connections were used. One existing Pydantic deprecation warning remains.
- Paddle sandbox lifecycle, provider redirects, cross-database concurrency and browser acceptance remain unverified. Overall SaaS completion is still pending.

## Safe local verification boundary

- The shared pytest fixtures drop/recreate PostgreSQL and Hostinger schemas and clear operational rows. They now require explicit `ALLOW_DESTRUCTIVE_TEST_DATABASE_RESET=1` plus loopback database URLs ending in `_test`; CI opts in only for ephemeral service containers. This guard does not authorize local database access or resets.
- Earlier source-only verification used `--noconftest` and placeholder database URLs: migration/schema contract tests **42 passed**, readiness and test-safety tests **17 passed**, and mocked email/billing-outbox tests **27 passed**. The latest focused migration/schema/readiness/safety/doc-contract selection passed **63 tests** (see the 2026-12-18 checkpoint below). No database connection or migration was performed.
- The owner explicitly approved resets only for the disposable loopback PostgreSQL database `ecommerce_audit_test`. `tests/conftest.py` also drops/recreates and clears the Hostinger MySQL schema, so database-backed tests remain blocked until the approved PostgreSQL service is available and the MySQL fixture reset is separately authorized or the test fixture is safely isolated. PostgreSQL was not listening on `127.0.0.1:5432`; MySQL was listening, but no database connection was attempted. No migrations were authorized or run.
- Paddle sandbox lifecycle, controlled-inbox delivery, and customer/agency/admin browser acceptance remain pending separate approval/runtime requirements.

## Mocked lifecycle and signed-out portal smoke — 2026-12-18

- The mocked Paddle webhook lifecycle file now passes **6 tests** with `--noconftest`. It covers signed webhook handling, linked-account mapping, event idempotency/retry, cancellation stickiness against delayed resume, and failed license-email delivery followed by retry without duplicate license provisioning. The email transport is intercepted; no SMTP or Paddle call was made.
- Previously recorded source-only selections passed **87** auth/Paddle/email-related tests and **194** worker/storage/WordPress-related tests. These selections overlap and predate the latest webhook additions; do not sum them or treat them as one current full-suite result. The latest focused webhook result above is current.
- Signed-out local-file browser smoke checks found the customer sign-in/account-load controls enabled and API-key creation/bulk submission disabled; the plans request returned 403 without a running API. The agency invited-email/sign-in controls were visible with no workspace content. The admin connect control was available while privileged controls were disabled. These checks do not exercise authentication, APIs, authorization, accessibility, or complete customer/agency/admin journeys.
- Database-backed integration, authenticated browser acceptance, isolated WordPress runtime, Paddle sandbox, and controlled-inbox delivery remain unverified. No database access/reset/migration, provider call, real email, or deployment was performed.

## Synthetic authenticated portal browser smoke — 2026-12-18

- Added `scripts/portal_acceptance_mock_server.py`, a test-only API with a fixed route allowlist bound exclusively to `127.0.0.1`. It serves the three local portal files and deterministic synthetic customer, agency, and admin responses; it has no database, Paddle, SMTP, or other outbound integration.
- Playwright smoke flows passed against this mock: customer OTP sign-in and account panels load, disconnect clears the credential and disables audit actions, and the status changes to signed-in/signed-out accurately; agency OTP sign-in shows only a synthetic viewer workspace with audit submission disabled, then signs out; admin connects with the synthetic key, then disconnect clears it and disables refresh. Missing customer/agency/admin credentials returned 401; an incorrect admin key returned 403. No unexpected API failures occurred in successful flows.
- These are frontend-to-mock checks only. They do **not** verify the real API, OTP/email delivery, database ownership isolation, server authorization, real admin configuration, browser accessibility, or WordPress/backend behavior. Keep staging acceptance open.
- Run locally with `python scripts\portal_acceptance_mock_server.py --port 8779`, then browse `http://127.0.0.1:8779/customer_portal.html`, `/agency_portal.html`, or `/admin_portal.html`. Synthetic OTP is `123456`; synthetic admin key is `mock-admin-key`. Stop the local process after the smoke run.
- The historical Paddle Sandbox checkout/subscription and license-email delivery were user-confirmed; the separate notification HTTP 503 discrepancy remains unresolved. Do not repeat a payment. Reconcile the existing provider notification only after explicit approval.

## Customer profile, email-change, and API-key mock acceptance — 2026-12-18

- Extended the loopback mock to keep synthetic profile/email/API-key state across requests. Manual browser journey passed profile save, email-change request and verification (after waiting for the synthetic challenge response), API-key creation, one-time secret display/hide, listing without the secret, and revocation.
- Added HTTP-level contract tests for profile updates, API-key create/list/revoke secret handling, email challenge rejection/verification, and fail-closed admin-key checks. `python -m py_compile scripts\portal_acceptance_mock_server.py tests\test_portal_acceptance_mock_server.py` passed; `python -m pytest --noconftest tests\test_portal_acceptance_mock_server.py -q` passed (**3 passed**).
- This is synthetic frontend/mock-server evidence only. It does not prove real API authorization, database persistence, account isolation, email delivery, or API-key concurrency. No database or external service was contacted.
- The new test must use `urllib.parse.urlsplit`; `urlsplit` is not provided by `http.client`.
- A second synthetic browser run loaded the 0/100 quota, current-month usage empty state and zero-result report list; applying a domain filter showed the distinct filtered-empty state and `0 of 0` pagination. At a 375 CSS-pixel viewport the customer portal had no horizontal overflow. The first five keyboard focus stops reached the purchase email, checkout button, sign-in email/code and code-request button with browser-default focus outlines.
- These viewport and keyboard checks are a narrow smoke only; they do not establish responsive layout across breakpoints, screen-reader support, WCAG conformance, or complete keyboard traversal.

## Admin and agency authenticated mock browser coverage — 2026-12-18

- Admin synthetic sign-in loaded overview, retention, agency/package inventories, diagnostics, scan and synchronization queues, payment events, client/customer directories, and activity empty states. Disconnect cleared the key and rendered data, disabled refresh, and left no horizontal overflow at 375 CSS pixels. No admin mutation was exercised.
- A separate wrong-key browser attempt displayed the mock's 403 error and left refresh disabled with dashboard data cleared.
- Agency synthetic sign-in loaded the assigned viewer workspace, healthy synthetic site connection, and empty audit history. An invalid OTP remained on the login panel with a visible error and enabled retry; viewer audit submission remained disabled; sign-out cleared the workspace and confirmed server session revocation. No horizontal overflow was observed at 375 CSS pixels.
- Browser testing exposed stale agency login feedback after sign-out (the page still said “Verifying code…”). `showSignedOut()` now resets that status, and logout distinguishes confirmed server revocation from an HTTP/network failure while preserving local sign-out and guarding against a newer authentication attempt overwriting the result.
- Added synthetic agency workspace ID/history and invalid-OTP contract tests. Latest `python -m pytest --noconftest tests\test_agency_portal_session.py tests\test_portal_acceptance_mock_server.py -q` passes **19 tests** with one existing Pydantic deprecation warning; the frontend syntax check passes (**4 inline JS blocks**) and `git diff --check` passes. The browser checks are frontend-to-mock only; real admin authorization, tenant isolation, operator actions, database persistence, and staging remain unverified.

## Target-side dependency advisory checker regression — 2026-12-18

- `python -m pytest --noconftest tests\test_dependency_checks.py -q` passed **9 tests** with one existing Pydantic deprecation warning. The OSV client is monkeypatched in provider-path tests; no external request was made.
- Coverage includes conservative CDN/version extraction, no detectable version remaining `not_tested`, matched advisories remaining manual-review-only, service failure and malformed payloads remaining unverified, and incremental response reading stopping within the 1,000,000-byte cap plus one chunk.
- This verifies source-level bounded behavior only. Full CI on the current worktree, real provider availability, PDF presentation, and full lockfile/server-side dependency inventory are not established.

## Static accessibility checker regression — 2026-12-18

- `python -m pytest --noconftest tests\test_accessibility_checks.py -q` passed **38 tests** with one existing Pydantic deprecation warning.
- Coverage includes source-level names and labels, image alternatives, language/landmarks, ARIA and label references, hidden focusable elements, custom controls, iframes, and image maps. This does not test rendered accessibility trees, assistive technology, or WCAG conformance; those remain acceptance work.

## Accessibility browser-script warning cleanup — 2026-12-18

- The rendered accessibility checks embedded JavaScript regexes in ordinary Python triple-quoted strings, producing invalid-escape `SyntaxWarning`s. Converted those JavaScript snippets to raw Python strings so their regex backslashes are preserved and future Python warning-as-error builds remain clean.
- `python -W error::SyntaxWarning -m pytest --noconftest tests\test_browser_rendered_commerce_accessibility.py tests\test_accessibility_checks.py -q` passed **45 tests** without warnings. This exercises source/contract behavior, not an actual Playwright browser run or WCAG conformance.

## Comprehensive-audit API source-only regression — 2026-12-18

- `python -m pytest --noconftest tests\test_comprehensive_audit_endpoint.py -q` passed **5 tests**. The tests replace PostgreSQL/Hostinger dependencies with fakes and mock target checks, browser work, crawl, conversion checks, and PDF rendering; no database, network target, provider, storage service, or email was used.
- This confirms the mocked route contract, not the database-backed `/api/v1` journey. The separate `tests/test_api.py` workflow covers persisted report history, quota, cross-license reads, and consented email, but its shared fixtures reset PostgreSQL and Hostinger MySQL and remain blocked under the current approval boundary.

## Finding, coverage, PDF and retention regression — 2026-12-18

- `python -m pytest --noconftest tests\test_finding_contract.py tests\test_coverage_manifest.py tests\test_report_generator.py tests\test_report_retention_retry_fairness.py -q` passed **68 tests** with one existing Pydantic deprecation warning.
- PDF creation in this selection is in-memory and uses synthetic evidence. Retention coverage checks source ordering, retry markers and model metadata; it does not execute cleanup against storage or either database. Actual stored-PDF lifecycle, cleanup retry/recovery, and rendered browser/PDF acceptance remain open.

## Migration and schema source-contract regression — 2026-12-18

- `python -m pytest --noconftest tests\test_operational_migration_contract.py tests\test_operational_migration_cli_preflight.py tests\test_scan_batch_workspace_fk_migration.py tests\test_production_readiness_script.py tests\test_database_test_safety.py tests\test_wordpress_database_provisioning_docs.py -q` passed **63 tests**.
- This selection checks migration/schema model alignment, fail-closed preflight ordering, database-target safety guards, readiness contracts, and the shared Hostinger WordPress database documentation. Migration CLI paths are mocked or statically inspected; it does not establish that migrations apply cleanly to an actual database schema.

## Agency role/submission and admin mock-write browser checks — 2026-12-18

- Extended the loopback-only synthetic portal fixture with Viewer, Analyst and Admin roles, a host-scoped idempotent batch route, and in-memory admin retention/package write routes. The regression selection `python -m pytest --noconftest tests\test_portal_acceptance_mock_server.py tests\test_agency_portal_session.py -q` passed **24 tests** with one existing Pydantic deprecation warning. HTTP contracts verify Viewer denial, Analyst/Admin allowance, HTTPS connected-host matching, queued-history visibility, exact request replay without duplicate history, 409 rejection when an idempotency key is reused for different URLs, authenticated admin writes, invalid retention values and duplicate package rejection.
- Synthetic browser acceptance verified Viewer submit disabled; Analyst same-host submission queued and appeared in history; off-host input produced a visible error and the Analyst could retry successfully. Admin validation rejected out-of-range retention and an unsupported package tier; valid 30-day retention and package creation succeeded in mock-process memory and reloaded after disconnect/reconnect. Twenty-four admin keyboard stops reached labeled controls; at a 375 CSS-pixel viewport, body width was 360 pixels.
- Every served portal now displays an accessible synthetic-mode banner stating that API data is fake and writes are in-memory/discarded when the mock stops. These are local mock/browser UX checks only. The synthetic queue performs no real work, and admin state is discarded when the mock process stops; no SaaS database was changed. Real backend role authorization, tenant isolation, database persistence, scans, write failure/recovery, full keyboard traversal and assistive-technology acceptance remain unverified.

## Prepared acceptance command map

- Safe source-only billing/auth/email regression: `python -m pytest --noconftest tests\test_paddle_webhook_mocked_lifecycle.py tests\test_admin_license_email_retry_mocked.py tests\test_auth_mocked_integration.py tests\test_email_workflows_mocked.py tests\test_paddle_webhook_signature_unit.py -q` (**22 passed** in this milestone).
- Safe browser smoke: run `python scripts\portal_acceptance_mock_server.py --port 8779` and use the local portal URLs listed above. It uses only synthetic OTP/key values and must not be pointed at a real API.
- Database-backed selectors are `tests\test_api.py`, `tests\test_worker_reconciliation_cycle.py`, and `tests\test_wordpress_identity_api_acceptance.py`; do not run them with the current `tests/conftest.py` until PostgreSQL `ecommerce_audit_test` is available and the Hostinger MySQL reset is separately authorized or the fixture is isolated. The fixture drops/recreates schemas, so `--noconftest` is not a substitute for these DB acceptance tests.
- No live Paddle or controlled-inbox acceptance command was executed or made capable of contacting a provider in this milestone. Use existing mocked lifecycle/email tests first; the existing Sandbox notification must be reconciled without a new payment, and controlled-inbox delivery needs explicit authorization before SMTP or provider access.

## Known source-level limitations to retain

- Browser-worker source now supports atomic Redis REST replay claims with a 601-second TTL, covering the full ±300-second timestamp acceptance window. Browser-worker source requires `BROWSER_AUDIT_REPLAY_REDIS_URL` and `BROWSER_AUDIT_REPLAY_REDIS_TOKEN` when its environment is production; the Docker image explicitly enables `BROWSER_AUDIT_REQUIRE_DURABLE_REPLAY=true`. Direct local runs may use the process-local fallback only for a single worker/replica. Redis connectivity, duplicate rejection across replicas, and readiness behavior still require approved staging acceptance.
- Browser egress defense relies partly on deployment/network-level outbound restrictions to mitigate DNS rebinding and browser-process escape. Application-level DNS checks alone are not sufficient evidence.
- Bulk scan workflows span Hostinger MySQL operational records and Supabase PostgreSQL licensing/audit records. Exercise partial-commit and reconciliation paths against production-like staging databases.
- Customer authentication, agency roles, email-code throttling, cookie attributes, CSRF exposure and token rotation require route-by-route security acceptance; a passing unit test or one protected route does not prove every route.
- Comprehensive-audit PDFs and bulk-scan results now retain bounded screenshots only for findings whose sanitized affected URL exactly matches a rendered page. Bulk screenshots use private owner-scoped storage and authorized image/PDF routes; deployed browser-worker/PDF acceptance, schema migration and storage round-trip remain unverified.

## Historical verification notes

- The older 547-passed / 33-failed figure is a historical snapshot only. It is superseded as a repository test result by the 18 December 2026 CI run above and must not be quoted as current.
- A read-only Vercel environment inventory dated 2026-11-24 recorded missing Hostinger database/storage, account-auth, cron and public-contact configuration names. Treat that inventory as historical until rechecked; no secret values were read.
- A 2026-11-27 review recorded a Paddle notification HTTP 503 discrepancy despite a corresponding delivered event. Reconcile against the current provider event/notification record before release; do not repeat a payment.
- Earlier source reviews confirmed passwordless sessions, agency workspaces, worker lease handling, admin/customer lifecycle controls and billing outboxes exist in code. Remaining work is release/runtime fault and security acceptance, not treating those modules as absent.
