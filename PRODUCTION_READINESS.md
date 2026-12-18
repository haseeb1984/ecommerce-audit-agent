# Production readiness and release gates

## System architecture

- **Supabase PostgreSQL** is the canonical licensing, quota, audit-engine, package, and billing-event database.
- **Hostinger MySQL** is the SaaS operational database for customer accounts/sessions, websites, scan jobs, agencies/workspaces, operational events, and report/evidence metadata.
- **Hostinger private storage** stores PDFs, uploaded logos, and scan screenshots through the signed PHP bridge.
- **Vercel** hosts the API, portals, and scheduled retention endpoint.
- **Isolated Playwright browser service** performs bounded, authenticated-by-HMAC rendered-page inspection. The browser worker blocks state-changing HTTP methods, automatic HTML form submissions, WebSockets and service workers, and avoids following sensitive account/transaction routes.
- **GitHub Actions scheduler** invokes the scan-worker endpoint using a strong bearer secret.

Do not add cross-database foreign keys or joins. Do not place SaaS operational tables in Supabase or Supabase credentials in the WordPress plugin. Application startup must not apply DDL automatically.

## Required deployment configuration

Configure secrets in the relevant platform secret managers. Never commit real values or print secret values in diagnostics.

| Area | Required settings | Notes |
|---|---|---|
| Supabase | `DATABASE_URL`, `DATABASE_SSL=true` | TLS-enabled PostgreSQL connection. |
| Hostinger MySQL | `HOSTINGER_DATABASE_URL`, `HOSTINGER_DB_SSL=true` | Separate operational database. |
| AI and performance | `GROQ_API_KEY`, `PAGE_SPEED_API_KEY` | Provider credentials for audit execution. |
| Private storage | `HOSTINGER_STORAGE_BASE_URL`, `HOSTINGER_STORAGE_HMAC_SECRET` | HTTPS bridge URL; HMAC secret at least 32 random bytes and identical to the bridge configuration. |
| Browser worker | `BROWSER_AUDIT_SERVICE_URL`, `BROWSER_AUDIT_SHARED_SECRET` | HTTPS origin and shared secret of at least 32 random bytes; values must match the isolated service. |
| Account/admin security | `ACCOUNT_AUTH_SECRET`, `ADMIN_API_KEY` | Each must contain at least 32 random bytes. |
| Retention/worker scheduling | `CRON_SECRET`, `SCAN_WORKER_URL` | Cron/worker bearer secret at least 32 random bytes. Optional `SCAN_WORKER_TOKEN` must also be at least 32 bytes. |
| Paddle | `PADDLE_ENVIRONMENT`, `PADDLE_API_KEY`, `PADDLE_CLIENT_TOKEN`, `PADDLE_WEBHOOK_SECRET` | Use sandbox until the billing acceptance gate is approved. `PADDLE_CHECKOUT_URL` is an optional hosted-checkout override. |
| Email | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_TLS_MODE` | Required for passwordless sign-in and transactional delivery. |
| Public app/contact | `PUBLIC_APP_URL`, `EAA_CONTACT_FORM_SECRET`, `EAA_CONTACT_TO_EMAIL` | Contact-form HMAC secret must contain at least 32 random bytes. |

The admin operations panel reports configuration readiness for the critical integrations without returning secret values. A valid configuration indicator is not proof that an external service is reachable or that a full workflow has passed acceptance.

## Database migration gate

Migrations are explicit release operations. They are not run automatically at application startup and must not be applied to production without approval.

1. Review the Supabase PostgreSQL migration set and the Hostinger MySQL migration set separately.
2. Take verified backups and identify the exact target environment before applying any migration.
3. Apply migrations in their documented dependency order.
4. Confirm the schema using `GET /health-check`; both database engines must report connected and schema-ready.
5. Preserve migration logs and rollback/recovery instructions.

The Hostinger scan-evidence migration (`migrations/20261218_hostinger_scan_evidence.mysql.sql`), private-storage bridge deployment, and related report/branding/evidence metadata migrations remain external release gates until applied and accepted in a non-production environment.

## External integration acceptance gates

These actions require a user-approved non-production environment and credentials. Source implementation alone does not close them.

- [ ] **Hostinger database:** apply the approved operational schema migrations; confirm required tables, columns, and indexes.
- [ ] **Private storage:** deploy the signed Hostinger PHP bridge; verify authenticated PDF/logo/screenshot upload, download, checksum validation, delete, and retryable cleanup.
- [ ] **Browser service:** deploy the isolated Playwright worker; confirm HMAC request/response handling, public-egress restrictions, bounded navigation, blocked state-changing requests/form submissions, and screenshot retrieval.
- [ ] **Paddle sandbox:** configure products/prices and complete hosted checkout, webhook signature handling, subscription changes, cancellation, failed-payment and reconciliation workflows.
- [ ] **Transactional email:** verify passwordless sign-in, account email change, invitation, billing and lifecycle messages through controlled SMTP.
- [ ] **WordPress runtime:** install the plugin on a non-production store; verify license/site linking, audit enqueueing, status/results, disconnect/revoke, and tenant boundaries.
- [ ] **Customer/agency browser acceptance:** exercise customer and agency portals against a controlled test store; verify saved findings, evidence, workspace/team permissions, private PDF downloads, branding, and session revocation.
- [ ] **Retention and worker scheduling:** confirm Vercel retention cron and GitHub Actions scan-worker scheduler use the same configured strong bearer secret and process due work safely.
- [ ] **Operational sign-off:** review admin readiness indicators, queues, failures, retention behavior, and recovery procedures.

## Test execution policy

Automated tests, test scaffolding, and repeated verification runs are deliberately deferred until the complete product implementation is finished, as instructed by the project owner. Do not run tests or create test-only milestones before that gate is released.

When implementation is declared complete and the owner explicitly authorizes the verification phase, use isolated non-production databases only. Never point test fixtures at production; existing fixtures may drop and recreate their configured test schema.

## Production deployment gate

- [ ] All source requirements are implemented and reviewed.
- [ ] All non-production migrations and external integration acceptance gates are complete.
- [ ] The owner has approved the production change window, migrations, provider operations, email delivery, DNS changes, and deployment.
- [ ] Production environment variables are independently reviewed without exposing their values.
- [ ] Backups, rollback steps, monitoring, and incident ownership are confirmed.

Do not merge to the default branch, apply production migrations, change DNS, send live provider messages, run live payments/audits, or deploy production without explicit approval.
