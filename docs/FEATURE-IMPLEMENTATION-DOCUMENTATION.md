# Ecommerce Audit Agent — Feature & Implementation Documentation

> Source audited: `haseeb1984/ecommerce-audit-agent`, default branch `main`. This describes checked-in Python/FastAPI code, browser worker, migrations and documentation. It is not a fresh deployment or test run.

## 1. Product and architecture
A SaaS website-audit platform for authorized ecommerce sites. FastAPI orchestrates audits; a browser worker inspects pages; specialized checks normalize evidence into findings/recommendations; customer/agency/admin portals expose reports and account operations. Current architecture separates Hostinger MySQL operational records and private report files from Supabase PostgreSQL licensing/audit-engine responsibilities. Vercel is the execution/API layer.

## 2. Roles
- **Customer:** manage account, registered website, submit single/bulk audits, inspect history/reports, download permitted PDF reports, consume package quota.
- **Agency:** agency/workspace operations and customer/site workflows where enabled; bulk URLs remain constrained to one ecommerce website per account/license.
- **Administrator:** customer identity/lifecycle, packages/actions, license and operational oversight, admin scan controls, support and audit operations.
- **Worker/service identity:** claims queued URL jobs using protected worker authorization; not an interactive human role.

## 3. Main modules and workflows
### Audit submission and orchestration
1. User submits an authorized website URL or page batch.
2. Authentication/license/package entitlement and quota reservation are checked.
3. Request is persisted as an audit/scan batch with per-URL jobs.
4. URLs are grouped into batches of 10 or 11; worker capacity and package concurrency determine dispatch.
5. Worker claims jobs, crawls pages, records attempts and retries.
6. Check modules evaluate evidence across crawlability, technical SEO, accessibility, performance, content quality, conversion/UX, document basics, product consistency and dependencies.
7. Findings are normalized, prioritized and persisted.
8. Report is generated and stored in Hostinger private storage; user sees report/history and PDF export.
9. Quota is consumed once according to persisted reservation/idempotency state; retries must not double-charge.

### Browser audit engine
The browser worker performs page navigation/render inspection and supplies evidence to Python check modules. Crawl checks cover links, page discovery and technical response patterns; accessibility checks inspect semantic/interaction issues; performance and conversion checks generate diagnostics. Browser worker has separate requirements.

### Accounts, licensing and quotas
Account/session, customer/site, package, scan, usage and admin lifecycle records belong to Hostinger MySQL. License validation and minimum audit-engine state remain in Supabase. Cross-database foreign keys are not used; license key is the external stable reference.

### Reports and admin operations
PDF reports and customer files are private Hostinger files; MySQL stores opaque storage keys/metadata. Admin routes support customer lookup/lifecycle and operational scan controls. Credentials and sensitive payloads are redacted from logs.

## 4. Configuration
Configure application runtime, Hostinger MySQL, Supabase licensing DB, browser worker dependencies, Vercel execution, protected worker URL/token and GitHub scheduled worker secrets. `HOSTINGER_DATABASE_URL` is operational MySQL; `DATABASE_URL` is Supabase PostgreSQL; `SCAN_WORKER_TOKEN` and matching GitHub `CRON_SECRET` protect worker invocation. Package concurrency/quota comes from license entitlements. See deployment runbook and architecture source-of-truth docs.

## 5. Database and integrations
- Hostinger MySQL: accounts/profiles, customer websites, scan requests/batches/URL jobs, retries/claims, quota reservation/usage history, WordPress metadata, admin/customer operations, workspace/white-label settings.
- Hostinger private storage: PDF reports and customer files.
- Supabase PostgreSQL: license/API-key validation and audit-engine minimum state only.
- Browser worker: external target site inspection.
- Optional WordPress integration and customer site metadata workflows.
Never treat Supabase as general SaaS customer storage.

## 6. Automation, billing and quotas
GitHub Actions invokes the protected worker every five minutes; each run requests up to 10 jobs. Jobs persist claim ownership, retry timing and attempts. Temporary concurrency saturation should return work to queue without consuming a retry. Quota reservations and consumption must be idempotent. Starter/Pro/Business package allowances and concurrency are entitlement-controlled; exact current plan values should be read from active package configuration, not assumed from old docs.

## 7. Errors, security and edge cases
- Reject unauthorized targets and private/internal network destinations (SSRF protections).
- License, package or quota denial prevents execution.
- Browser navigation/timeouts and transient worker errors enter retry/queue handling.
- Worker token/configuration failure should fail visibly in scheduled workflow.
- Batch submission must remain one website per account/license; multiple URLs do not imply multiple websites.
- Do not double-consume quota after retries/restarts.
- Credentials and license secrets must not appear in logs.
- Cross-database migration ownership must remain separate; no startup DDL.

## 8. Implementation and verification status
**Implemented in source:** FastAPI audit orchestration, large category-specific check modules, browser audit worker, customer/admin workflows, report generation, quota/license controls, migrations and deployment documentation. The repository contains GitHub Actions tests and a substantial pytest suite. README cites a historical snapshot of 547 passed/33 failed; this is not current verification. A fresh test run, live DB migration rehearsal, worker/cron validation, report storage test and production security/load checks are required before claiming current production readiness.

## 9. Source map
`main.py`, `browser_audit_service.py`, `browser_audit_client.py`, `audit_checks.py`, `crawl_checks.py`, `accessibility_checks.py`, `performance_checks.py`, `conversion_checks.py`, `models.py`, `database.py`, `quota.py`, `migrations/`, `docs/architecture-source-of-truth.md`, `docs/DEPLOYMENT_OPERATIONS_RUNBOOK.md`.


---

## 10. Repository re-audit — 2026-12-06

**Audited source snapshot:** `main` at `9c5b636b415584b1fc1ee74f8f65cb75c87ca2f5`. The tree contains 145 Python files, 103 pytest files and 32 SQL migration files. This was a source/configuration review; no production database, live WordPress site, browser-worker deployment or external provider was accessed.

### Confirmed implementation details

- The durable scan queue uses per-license sequence locking, request IDs and URL-level idempotency keys. Jobs carry attempt limits, retry timestamps, worker ownership and lease timestamps.
- Queue mutations check both worker identity and a still-live lease. The worker renews its lease periodically, releases quota holds on handled failures, persists a successful audit record with a unique `source_job_id`, and then marks the operational job complete.
- Browser diagnostics are isolated behind an HMAC-authenticated service. It checks DNS-resolved addresses, re-checks browser requests, caps requests/pages and blocks off-site top-level navigation. The service documentation correctly says network-layer egress restrictions are still required to mitigate DNS rebinding and browser-process escape.
- The repository has 103 pytest files covering API, queue, worker, browser, licensing, agency, WordPress, billing and operational flows. This count is a source-tree count, not a passing-test count.

### Additional findings and gaps

| Priority | Finding | Evidence and impact | Recommended resolution |
|---|---|---|---|
| **P1** | Batch sequence uniqueness constraint does not enforce the intended uniqueness | `ScanBatch` and migration `20261107_scan_batch_sequence_constraint.sql` define `uq_scan_batches_sequence` on `(license_key, batch_number, created_at)`. The migration's preflight query groups by the same three columns. Two rows for one license can therefore reuse a `batch_number` if their `created_at` values differ; the index is not a database-level guard for per-license sequence uniqueness as its comments claim. | Preflight duplicates grouped by `(license_key, batch_number)`; reconcile any collisions; replace the constraint/index with a unique key on those two columns, keeping the per-license sequence allocator and concurrency tests. |
| **P1 — verification blocker** | Latest backend CI run is red but its failure cannot be diagnosed from the available run evidence | Run [47655666265](https://github.com/haseeb1984/ecommerce-audit-agent/actions/runs/47655666265), on the audited source commit, concluded `failure`. Its only job (ID `146101362953`) reports no steps; the steps endpoint returned an empty list and the job-log download returned 404. This does **not** establish that pytest or application code failed; the failure stage/reason is currently unknown. | Re-run the workflow and capture job steps/logs. Do not mark the test suite failed or passed until a run actually reaches the test step and reports its result. |
| **P2** | Browser-worker concurrency is lower than the queue's dispatch concurrency | The scheduled worker can process up to 10 jobs concurrently (`scan_worker_api.py` and `.github/workflows/scan-worker.yml`), while `browser_audit_service.py` has a semaphore of 2 and waits only 2 seconds for a slot before returning HTTP 429. The main audit path records browser diagnostics as unavailable rather than failing the entire audit. Under bursts, reports can complete with rendered-browser coverage missing. | Add a bounded browser-service queue or align worker concurrency with browser capacity; expose browser saturation/429 metrics and add a burst test that asserts expected coverage behavior. |
| **P2** | Worker execution endpoint mutates state through GET | `GET /internal/scan-worker/run` claims and processes queued work. The GitHub Actions workflow invokes it with GET and a bearer secret. Authentication is present, but GET is conventionally safe/read-only and can be triggered by unintended prefetching or intermediary behavior. | Move the scheduler action to POST, retain bearer authentication, and return explicit `Cache-Control: no-store`; update the workflow and HTTP contract tests together. |
| **P2 — documentation mismatch** | Production-readiness guide describes a branch trigger that CI does not have | `PRODUCTION_READINESS.md` says Actions tests run on pushes to `main/fix` branches; `.github/workflows/tests.yml` currently triggers push and pull-request events only for `main`, plus manual dispatch. A fix branch push alone will not run this workflow. | Either add the intended fix-branch pattern to the workflow or correct the runbook to describe the actual trigger. |
| **P2 — deployment evidence needed** | Browser-worker network isolation is a documented production requirement, not verified deployment evidence | The browser worker source explicitly relies on outbound network egress restrictions in addition to DNS checks. Repository source cannot prove that the deployed container/network actually enforces those restrictions. | Verify the deployed worker's egress policy against private, loopback, link-local, metadata-service and DNS-rebinding test targets; retain the results as release evidence. |

### CI and release status

- Latest inspected backend workflow: **failed**, but no job steps/logs were available to identify the cause.
- The source tree contains a broad automated test suite; current pass count is **unverified**.
- Production readiness remains conditional on resolving the batch-sequence constraint, obtaining a diagnosable green CI run, validating migrations against the live Hostinger schema, and verifying browser-worker network isolation and load behavior.
- Existing architecture and implementation sections above remain applicable; this appendix records newly verified findings without replacing earlier documentation.
