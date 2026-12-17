# Production readiness and release verification

This runbook is intentionally read-only by default. Do not run SQL migrations against the production database until the operator has reviewed and approved them.

## Verify the deployed service

1. Open `https://ecommerce-audit-agent.vercel.app/health-check`. Expect HTTP 200 and `db_connected: true`.
2. Open `https://ecommerce-audit-agent.vercel.app/app`. The customer portal should load.
3. Open `https://ecommerce-audit-agent.vercel.app/api/v1/billing/plans`. Confirm that the intended active plans are listed.
4. Open `https://ecommerce-audit-agent.vercel.app/admin`. The console is only useful after an operator-only `ADMIN_API_KEY` is configured in Vercel Production Environment Variables. Do not disable authentication to make the console work.
5. In the operator console, verify database health, package configuration, pending payment emails, stale quota reservations, and recent operation failures.

For the exact operator steps to configure the missing admin secret without exposing it, follow [`docs/admin-access-setup.md`](admin-access-setup.md). The secret must be generated and entered directly by an authorized operator in Vercel; never commit it or send it through chat.

## Verify database schema without changing it

Run from the repository root in a controlled environment configured with the production-equivalent `DATABASE_URL`, `DATABASE_SSL`, `HOSTINGER_DATABASE_URL`, `HOSTINGER_DB_SSL`, and required integration settings:

```bash
python scripts/check_production_readiness.py
```

The script checks the Supabase PostgreSQL licensing/audit schema and the SaaS operational tables in the existing Hostinger WordPress MySQL database, including mapped columns, indexes, and operational foreign-key relationships. `HOSTINGER_DATABASE_URL` must point to the same physical MySQL database configured by the WordPress installation; do not provision a separate Hostinger database. It also requires verified TLS for both databases and validates the Hostinger private storage bridge HTTPS URL and 32-byte HMAC secret, plus worker, billing, email, and audit-provider configuration groups. This is configuration validation only; it does not call the bridge or prove that private upload/download/delete works. The scheduled GitHub Actions worker specifically requires `SCAN_WORKER_URL` to target `/internal/scan-worker/run` over HTTPS and the `CRON_SECRET` repository secret; `SCAN_WORKER_TOKEN` is only a supported direct-invocation credential and does not satisfy the scheduled workflow. It reports only configuration-presence booleans and schema identifiers; it does not print secret values or apply changes. A non-zero exit code means one or both schemas or a required configuration group needs attention.

The key report-history and billing migration is `migrations/2026-10-22-audit-reports.sql`; the admin package/operations migration is `migrations/20261023_admin_packages_and_actions.sql`. Review each SQL file and confirm its prerequisites before applying it. Keep a backup and record the migration result. The admin migration expects `payment_webhook_events` to exist, so apply the audit-reports migration first on a database where it is not already present.

The public marketing contact endpoint also requires `migrations/20261202_public_contact_replay_protection.sql` on Supabase PostgreSQL before enabling the signed WordPress contact form. It creates the expiring nonce table used to reject replayed HMAC requests; do not run it automatically as part of deployment. The read-only readiness checker includes this table through the ORM model and will report it missing until the migration is applied. The endpoint also requires `EAA_CONTACT_FORM_SECRET` and a valid `EAA_CONTACT_TO_EMAIL`; the readiness checker validates both settings as well as the existing SMTP sender configuration.

The additive Phase 5 schema alignment is `migrations/20261101_saas_database_integrations.sql`. It provisions quota reservations, passwordless login challenges and sessions, email-change challenges, WordPress site links, support notes, and the billing-period end field/indexes expected by the current ORM models. Follow the complete ordered migration and environment setup in [Database and external integration rollout](database-integrations-rollout.md).

## Backend CI trigger behavior

`.github/workflows/tests.yml` runs on pushes to `main`, pull requests targeting `main`, and manual `workflow_dispatch`. A push to a feature/fix branch by itself does not trigger this backend test workflow; open or update a pull request targeting `main`, or use the workflow's manual dispatch. Do not assume a feature-branch push has been tested unless a matching Actions run exists for that commit.

## Acceptance checks before calling the SaaS ready

- [ ] Production schema and configuration check passes; report-history, webhook, Hostinger private storage URL, and HMAC secret are present and valid.
- [ ] Hostinger private storage bridge is installed; direct HTTP access to its private directory and config file is denied; authenticated upload/download/delete smoke tests pass.
- [ ] New report generation and customer report download pass on a staging site using Hostinger storage; a legacy report is also verified through the compatibility fallback.
- [ ] Historical PDF backfill plan, counts/checksums, rollback procedure, and legacy-byte retirement approval are recorded before any legacy data is moved or deleted.
- [ ] `ADMIN_API_KEY` exists in Vercel Production Environment Variables; admin console authenticates and displays health.
- [ ] A valid licensed audit returns a PDF and `X-Audit-Report-ID`.
- [ ] The same license can list and download that report; another license cannot access it.
- [ ] Quota usage increments once and the reservation is released after success or failure.
- [ ] Report email is sent only after explicit recipient confirmation.
- [ ] Paddle sandbox/production environment, server API key, webhook signing secret, price IDs, client token, and SMTP delivery are tested together using a controlled transaction.
- [ ] Duplicate webhook delivery does not issue a second license; failed license-email delivery is visible and safely retryable.
- [ ] The isolated browser worker is deployed as exactly one instance until replay protection is shared; container/network egress blocks private, loopback, link-local and metadata destinations; a controlled burst test verifies the two-slot concurrency limit, HTTP 429 behavior, and honest `not_assessed` coverage when saturated.
- [ ] No customer website is modified by Product A. Remediation belongs to Product B.

A passing unit suite and a successful deployment are necessary but do not replace these production acceptance checks.
