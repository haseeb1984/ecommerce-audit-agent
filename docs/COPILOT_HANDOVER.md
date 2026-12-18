# GitHub Copilot Handover — Ecommerce Audit Agent

**Handover date:** 2026-12-18  
**Repository:** `haseeb1984/ecommerce-audit-agent`  
**Default branch:** `main`  
**Baseline merge:** PR [#364](https://github.com/haseeb1984/ecommerce-audit-agent/pull/364), squash-merged as `a8e9d2d5b2cedb396f38dbfda21aa55d904e2aa2`  
**Source branch at merge:** `feat/hostinger-private-report-storage`  
**Source head:** `e6129b809e15deec72008b05f00bfb960a41b159`

This is the current implementation handover for the next coding agent. Treat `main` at the merge commit above as the starting point. Do not assume that a source-code feature is production-ready merely because it exists or its unit tests pass.

---

## 1. Mission and immediate priority

Continue the Ecommerce Audit Agent roadmap and finish the product, with **frontend implementation and end-to-end customer/admin/agency workflows as the immediate priority**.

The backend was substantially implemented before this handover. Do not rebuild it, replace its architecture, or perform broad backend refactors. Make a backend change only when a specific, reproducible frontend integration blocker is demonstrated; keep that change minimal and add a focused regression check.

The user expects actual implementation, not another round of planning, generic audits, test-count inflation, or repeated questions. Inspect the current source, map it to the requirements, implement missing frontend behavior, and verify the result. Do not ask the user to repeat requirements already documented in this repository.

### Work order

1. Inspect the current `main` branch and the source-of-truth documents listed below.
2. Create/maintain a requirement-by-requirement implementation matrix for the three portals.
3. Work on the customer portal first, then admin portal, then agency team portal.
4. Fix real missing or broken user journeys in the frontend. Preserve existing API contracts and backend behavior.
5. Run browser-level tests against a safe preview/test environment when available. A JS syntax check is not a browser test.
6. Complete staging/runtime acceptance gates only in an explicitly authorized non-production environment.
7. Leave final PDF visual refinement/audit until the last product phase, after the underlying audit and report behavior is accepted.

Do not spend time adding tests that do not protect a concrete implementation or regression. Tests are necessary evidence, not the product itself.

---

## 2. What was merged

PR #364, **“Add private Hostinger storage for reports and customer logos,”** was merged into `main` using squash merge.

- PR state after merge: merged.
- Merge commit: `a8e9d2d5b2cedb396f38dbfda21aa55d904e2aa2`.
- PR source head: `e6129b809e15deec72008b05f00bfb960a41b159`.
- PR diff at merge: 146 changed files, 10,779 additions, 1,818 deletions.
- The branch was 789 commits ahead of main and 0 behind at comparison time; squash merge intentionally brought the complete branch content into main as one merge commit.
- Do not delete the source branch. The repository owner manages branch deletion.

### CI evidence — interpret carefully

- GitHub Actions run [#50146346705](https://github.com/haseeb1984/ecommerce-audit-agent/actions/runs/50146346705) completed successfully for PR head `e6129b809e15deec72008b05f00bfb960a41b159`.
- The latest full test result recorded in [GAPS.md](GAPS.md) and the checklist is run [#50143767278](https://github.com/haseeb1984/ecommerce-audit-agent/actions/runs/50143767278) on code commit `de7a2b89b48d8deb0f58a3cec218dddbaa2c0388`: **1,645 passed, 216 warnings**.
- The PR-head run #50146346705 is successful, but the handover does not claim that the squash merge commit itself has completed a fresh workflow. Check Actions for a run on the merge commit before describing main as CI-verified.
- Passing workflow steps included dependency pin/hash verification, dependency audit, Python compilation, PHP lint, embedded frontend JavaScript syntax checks, synthetic PDF generation/upload, and WordPress theme/customer-plugin package builds/uploads.
- Real public-website browser/PDF smoke tests were skipped by workflow conditions. They are **not passed**.
- CI does not prove database readiness, real SMTP delivery, live Paddle lifecycle, WordPress runtime, Hostinger storage runtime, browser UX, or production readiness.

Do not quote test count as product completion percentage.

---

## 3. Current product/source inventory

The three static HTML/CSS/JavaScript portals already contain substantial functionality. The figures below are source inventory from the review before merge, not proof that every control works in a browser.

| Portal | Element IDs | Buttons | Event-listener matches | Last portal-file code commit observed |
|---|---:|---:|---:|---|
| Customer | 134 | 43 | 78 | 2026-12-09 |
| Admin | 97 | 39 | 82 | 2026-12-10 |
| Agency team | 13 | 3 | 9 | 2026-11-08 |
| **Total** | **244** | **85** | **169** | |

These counts are rough static-source measures. Do not present them as working controls or feature-completion metrics.

### Customer portal — source features present

The customer portal source contains UI/API paths for:
- Login and session/account flows.
- Profile and account details.
- API-key listing, creation and revocation.
- Usage/quota information.
- Audit submission and website inventory.
- WordPress connection/status flows.
- Billing, subscription and payment history.
- Report history, report detail and evidence.
- Agency workspaces, team/client management and branding surfaces.

### Admin portal — source features present

The admin portal source contains UI/API paths for:
- Customer/license search and management.
- Packages/entitlements.
- Payment events and billing reconciliation.
- Scan queue and operational controls.
- Agency inventory and activity history.
- Customer lifecycle and administrative actions.

### Agency team portal — source features present

The agency portal source contains UI/API paths for:
- Team login.
- Workspace listing.
- Audit submission.
- Audit history and evidence views.

### Frontend/backend route mapping

- Static review found **71 unique frontend `/api/v1/...` path references** across the three portals.
- The reviewed backend route modules contained **143 route definitions**.
- Dynamic route prefixes such as `/api/v1/admin/clients/`, `/api/v1/admin/reports/`, and `/api/v1/scan-jobs/` map to parameterized routes; do not label these as missing endpoints based on a naive exact-string comparison.
- The source review did not identify a confirmed route mismatch after accounting for dynamic route parameters.
- This is source mapping only. It does not prove that requests, auth, loading/error states, or complete workflows work at runtime.

### Required frontend review method

For every requirement and each portal:
1. Identify the requirement in the master checklist.
2. Identify the exact HTML section, controls, and JavaScript handler(s).
3. Identify the API endpoint and request/response contract.
4. Check loading, empty, validation, success, error, retry, disabled, and permission states.
5. Check stale-request/race behavior and safe handling of session expiry.
6. Verify keyboard/focus/accessibility basics and responsive behavior.
7. Browser-test the complete user journey where a safe preview/test environment is available.

Use honest status labels:
- **Missing** — no implementation found.
- **Partial** — only part of the required journey exists.
- **Source present / not browser-verified** — code exists but runtime behavior has not been proven.
- **Browser verified** — the named journey passed in a browser, with environment and evidence recorded.
- **Staging accepted** — staging integration acceptance passed.
- **Production accepted** — only after an authorized production release and acceptance.

Never label a workflow “working” based only on an element ID, button, event listener, API path string, or unit test.

---

## 4. Architecture — do not change these boundaries

Read [architecture-source-of-truth.md](architecture-source-of-truth.md) before any persistence or integration work.

- **Hostinger MySQL:** SaaS operational database. It is the **same existing physical MySQL database used by the WordPress installation**. `HOSTINGER_DATABASE_URL` must point to that database. Do not create a second Hostinger database.
- **Supabase PostgreSQL:** canonical licensing, audit-engine and required billing/webhook state. It is the separate database.
- **Hostinger private storage:** generated PDF reports, customer logos and private customer files. Store opaque storage keys and metadata; do not expose public file paths.
- **Vercel:** application/API hosting and execution layer.
- **WordPress customer plugin:** WordPress integration only. It may use `$wpdb` for WordPress-owned integration work; it must not directly connect to or manipulate SaaS operational tables.
- SaaS operational schema rollout is a separate operator-controlled database migration, not plugin activation.
- Keep migrations separated by database engine. Do not add cross-database foreign keys or cross-database SQL joins.
- Do not run migrations automatically at application startup.

### Migration caution

A fresh Hostinger baseline at `migrations/hostinger_operational_schema.sql` already includes certain later columns/tables. Do not blindly replay incremental migrations after applying that baseline. Inspect the actual schema and migration history first. Follow [database-integrations-rollout.md](database-integrations-rollout.md).

---

## 5. Existing backend capabilities — do not rebuild without evidence

The source/feature register describes substantial existing backend implementation, including:
- FastAPI audit orchestration and licensing/quota enforcement.
- Customer account/passwordless session flows and email-change verification.
- Customer profile, website inventory and WordPress identity/link workflows.
- Agency workspaces, members, invitations, roles and client websites.
- Persistent scan batches/jobs, worker claims, lease heartbeat, retries, cancellation and quota reservations.
- Admin customer/license/package/agency operations and privileged action logging.
- Paddle checkout/webhook processing, event deduplication and billing reconciliation.
- Billing mirror and customer lifecycle outboxes for Hostinger projections.
- PDF generation, report history/evidence and private storage integration.
- Hostinger PHP storage bridge with signed requests, timestamp validation, nonce replay protection, bounded payloads, upload signature checks, private-folder access rules, partial-write rejection and cleanup behavior.
- Configurable report retention (default seven days), separate logo lifecycle and cleanup retry behavior.
- WordPress customer plugin and public marketing theme source/package workflows.
- HMAC-protected marketing contact endpoint and SMTP integration.

Treat these as **source-backed capabilities**, not automatic evidence of staging/production acceptance. Use [FEATURES.md](FEATURES.md), [GAPS.md](GAPS.md), and the master checklist for the exact source status and limitations.

---

## 6. Product requirements and release gates still outstanding

The release roadmap has seven ordered stages. At handover time, repository CI has passing evidence on the PR head, but the merge commit needs its own CI check. The other runtime acceptance stages remain outstanding.

| Stage | Requirement | Handover status |
|---|---|---|
| 1 | Repository CI | Deferred by project-owner instruction until the complete product implementation is finished; do not trigger tests/CI as an interim milestone |
| 2 | Supabase + existing Hostinger WordPress MySQL staging schema/data-boundary acceptance | Pending |
| 3 | Hostinger private report storage runtime/lifecycle acceptance | Pending |
| 4 | Customer/agency tenant isolation, lifecycle and worker fault acceptance | Pending |
| 5 | WordPress plugin/theme runtime and controlled email delivery | Pending |
| 6 | Controlled public test-store audits, evidence accuracy and real PDF acceptance | Pending |
| 7 | Production release | Blocked until operator approval |

### Specific outstanding acceptance work

**Databases and storage**
- Verify Supabase PostgreSQL and the existing Hostinger WordPress MySQL schemas independently in staging.
- Check schema/migration history and reconcile expected tables, columns, indexes and ownership.
- Back up before any approved schema operation.
- Install the PHP bridge only in an approved non-production Hostinger environment first.
- Verify direct HTTP access to private folders/config is denied.
- Exercise signed upload/download/delete, nonce replay rejection, PDF authorization, logo upload/preview/removal, expiry and cleanup/retry.
- Verify legacy PDF migration dry-run/verification and counts before any approved apply operation.

**Customer, agency and admin**
- Verify route-by-route authorization, session ownership, API-key ownership, tenant isolation and report-download isolation.
- Verify agency roles, workspace grants, invitation lifecycle and client-site ownership.
- Verify privileged admin actions, exact-email confirmation, operator reason, session revocation and action history.
- Test empty/error/loading/retry/expired-session states in all three portals.

**Billing and email**
- Use Paddle sandbox for checkout, subscription updates/cancellation, delayed failures, webhook retries/deduplication and reconciliation.
- Fault-test billing and customer lifecycle outboxes across partial commits, retries, duplicate events and worker restarts.
- Use a controlled inbox to verify passwordless login/email change, agency invitation, license delivery, and explicitly opted-in report email.
- Do not perform live charges or send real customer emails during development without explicit authorization.

**Worker operations**
- Verify scheduler configuration and invocation.
- Verify worker leases, heartbeat, lease loss, retries, deferral, cancellation, multi-worker contention and outage recovery.
- Verify deployment-level outbound network restrictions as well as application SSRF checks.
- Browser-worker replay protection now supports an atomic Redis REST ledger (`BROWSER_AUDIT_REPLAY_REDIS_URL` / `BROWSER_AUDIT_REPLAY_REDIS_TOKEN`) with a 601-second `SET NX EX` claim, covering the full ±300-second signed-timestamp acceptance window. Browser-worker source requires durable replay when `ENVIRONMENT`, `APP_ENV` or `NODE_ENV` is set to production, and the Docker image explicitly sets `BROWSER_AUDIT_REQUIRE_DURABLE_REPLAY=true`; missing Redis configuration then fails closed and the worker health endpoint returns 503. Direct local runs may use the process-local compatibility fallback only for deliberate single-instance, single-worker development; staging must confirm the deployed Redis configuration and outage behavior.

**Real audit/report acceptance**
- Run only approved public test stores.
- Inspect evidence quality, crawl bounds, unavailable-check semantics, performance data, accessibility limitations, security findings and recommendations.
- Verify PDF output, screenshot embedding, private report retrieval and report expiry behavior.
- Full WCAG conformance, active penetration testing, universal field INP/Core Web Vitals, Google indexing, analytics attribution and conversion impact are not established by the current automated checks. Keep claims honest.
- Source-level PDF refinement now includes workspace identity, plan-gated white-label cover/header/footer/metadata and private-logo embedding. Deployed storage, visual PDF and tenant-authorization acceptance remain pending.

---

## 7. Frontend acceptance checklist — deferred until implementation completion

These are end-to-end acceptance requirements, not permission to run tests now. Per the project-owner instruction, do not execute tests or browser acceptance until all source implementation requirements are complete and the owner releases that gate.

### A. Customer portal
- Walk every customer-facing checklist row and map it to the relevant screen, handler and API contract.
- Test login/session restore/logout/revocation and expired-session recovery.
- Test profile updates and email-change verification.
- Test API-key create/list/revoke and ownership.
- Test usage/quota display and audit submission validation/progress/results.
- Test website inventory and WordPress connect/status/disconnect/reconnect flows.
- Test billing plans, subscription state, payment history and billing portal entry.
- Test report history, report detail, evidence, authorized download and expired PDF behavior.
- Test agency workspace/team/client/branding surfaces only for entitled accounts.
- Fix broken, missing or misleading UI states; do not merely add more buttons.

### B. Admin portal
- Verify admin authentication and session handling.
- Test customer/license search, detail and pagination.
- Test package/entitlement display and admin actions.
- Test payment event visibility, reconciliation and mirror/outbox diagnostics.
- Test scan queue, job detail, retry/cancel and operational error states.
- Test agency/workspace/member/client inventory and suspension/reactivation.
- Ensure destructive or privileged actions have clear confirmation, reason capture, and visible audit result.

### C. Agency team portal
- Test team login and workspace access.
- Test role-based visibility and workspace/client isolation.
- Test audit submission, progress, history, evidence and report retrieval.
- Keep source controls aligned with the full agency requirement matrix; do not treat a minimal route/ID inventory as proof of a complete agency experience. Any remaining source gaps must be implemented before the test gate is released.

### D. Cross-portal quality
- Responsive mobile/tablet/desktop layouts.
- Consistent loading, empty, error, success and disabled states.
- Form validation and actionable error messages.
- Keyboard navigation, focus management and semantic labels.
- Avoid duplicate submissions and stale asynchronous responses.
- Never expose API keys, HMAC secrets, signed URLs or other credentials in UI/logs.
- Browser-test real end-to-end journeys; record exact browser, preview URL, commit SHA and outcome.

---

## 8. Source-of-truth documents

Read and keep these current:
- [Release roadmap](ROADMAP.md)
- [Current gaps and runtime limitations](GAPS.md)
- [SaaS implementation master checklist](saas-implementation-master-checklist.md)
- [Feature/source register](FEATURES.md)
- [Architecture source of truth](architecture-source-of-truth.md)
- [Database integration rollout](database-integrations-rollout.md)
- [Production readiness runbook](production-readiness.md)

**Important stale-history note:** Some paragraphs in the existing `GAPS.md` and `saas-implementation-master-checklist.md` still describe PR #364 as open/draft and `main` as unchanged. Those statements were accurate before this handover merge but are now historical. Update the current-status header/snapshot to record the merge commit and distinguish it from older dated snapshots. Do not erase historical verification records; label them as historical where needed.

---

## 9. Safety, approval and repository rules

- Work on a new feature branch from current `main`; do not rewrite or force-push `main`.
- Do not delete the merged source branch; repository owner handles branch cleanup.
- Do not deploy to production, change DNS, apply production migrations, alter production data, run legacy-PDF apply, enable real billing, send real customer emails, run customer-site audits, or close/delete unrelated PRs without explicit operator approval.
- Do not request or print secrets. Do not commit `.env`, storage `config.php`, private files, customer reports or credentials.
- Keep backend changes minimal and evidence-driven. The user’s immediate request is to complete the frontend/product workflows, not to restart backend development.
- Keep PRs reviewable and scoped. Do not bundle unrelated dependency churn or broad refactors with frontend fixes.
- Update the checklist and `GAPS.md` with exact evidence as work progresses. A status update must cite a commit/run/browser test or staging record.
- Never convert “source present” into “working” without the appropriate verification.
- Never use a single overall percentage unless it is calculated from a clearly defined, agreed set of acceptance requirements. Prefer completed/total counts by requirement group and show unverified items separately.

---

## 10. Definition of done

The product is not complete until:
1. Every agreed customer, admin and agency requirement has an implementation status and source mapping.
2. All required frontend journeys work in browser testing, including permissions, errors and edge states.
3. Frontend/backend API contracts are verified in the running application.
4. Staging database boundaries, migrations, private storage and tenant isolation pass acceptance.
5. WordPress plugin/theme installation and lifecycle work in a non-production WordPress environment.
6. Paddle sandbox, controlled email inbox and worker scheduling/fault tests pass.
7. Controlled public-store audits produce accurate, honestly qualified evidence and retrievable reports.
8. Final PDF review is completed.
9. Production readiness is reviewed and the operator explicitly approves release.

**Start now with the customer portal requirement matrix and implementation. Do not return another roadmap-only response.**
