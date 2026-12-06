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
