# Ecommerce Audit Agent — Implemented Feature Register

> Reconciled against the FastAPI application, audit engine, browser worker, portals, migrations, package contract and existing implementation documentation. This lists source-backed capabilities and clearly separates bounded checks from methods the product does not claim to perform.

## Public product and API
- Public marketing/home and pricing pages.
- Health/readiness endpoint.
- FastAPI API with OpenAPI schema customization.
- Lead audit endpoint and comprehensive audit PDF endpoint.
- License validation and optional WordPress-site association.
- Standardized audit finding/check-outcome data models with stable finding IDs, categories, statuses, severity and evidence semantics.

## Audit orchestration and diagnostics
- FastAPI audit lifecycle and modular audit checks.
- Bounded same-origin crawling with page/link/response-size/time limits.
- Safe HTTP target normalization, public-host DNS resolution and SSRF-aware fetching.
- Technical SEO and crawlability signals.
- Page titles, meta descriptions, headings, canonical/redirect/HTTP response and link diagnostics; same-origin crawling avoids sensitive account/state-changing routes, while external HTTP(S) destinations are checked only in a bounded public sample and query-bearing URLs, sensitive paths, and opaque long identifiers remain not assessed.
- Robots.txt and XML sitemap discovery/inspection.
- LLMs.txt availability/basic-format inspection.
- Structured-data and ecommerce product/catalog signals, including visible-vs-JSON-LD price/currency/availability consistency and AggregateOffer range consistency.
- Hreflang/international SEO declarations.
- Image/alt and accessibility/ARIA signals.
- Selected WCAG-oriented automated checks and manual-review flags.
- Mobile viewport/responsive signals where measurable.
- Performance diagnostics including PageSpeed/Lighthouse-derived metrics where configured, with separate URL-level and origin-level LCP, CLS and INP field outcomes when Chrome UX Report data is returned; absent field data remains not assessed.
- SSL/TLS, negotiated protocol/cipher, HTTPS redirect and mixed-content observations; missing HSTS on HTTPS storefronts is included in baseline hardening review.
- Security-header, cookie-attribute, CORS, HSTS, privacy-risky Referrer-Policy, exposed-path, public-configuration and cross-origin subresource-integrity metadata checks.
- Analytics/pixel tag detection and visible consent-interface signals.
- Conversion/checkout and trust-signal observations limited to publicly observable evidence.
- Content visible-text volume, exact duplicate-copy fingerprints, and bounded five-word-shingle near-duplicate comparisons within the fetched sample; similarity results remain editorial review signals, not search-engine duplicate-content verdicts.
- Cross-page duplicate title/meta-description comparisons within the bounded crawl sample.
- Explicit per-check outcomes: pass, issue, warning, not_assessed or error; missing findings are not silently treated as passes.
- Evidence, affected URLs, test method, confidence/limitations and remediation guidance in the audit result model.

## Rendered browser inspection
- Separate Playwright browser-worker service.
- Signed/isolated browser-service integration with bounded rendered-page inspection.
- Configurable viewport-width checks.
- Hydrated-DOM accessibility/mobile heuristics for image alternatives, interactive-control names, document language, visible main landmarks, duplicate IDs, ARIA ID-reference resolution, focusable content inside `aria-hidden`, visible-text contrast, and small rendered touch targets.
- Browser findings/outcomes merged with static audit coverage when the worker is configured and succeeds.
- If the browser service is unavailable or navigation fails, rendered checks remain unavailable/not assessed rather than being represented as passes.

## Reports and customer experience
- PDF audit report generation and report download/email request workflow.
- Customer portal and account login by email verification code.
- Account profile and email-change verification flows.
- Customer device-session listing and revocation, including logout/revoke-other-sessions.
- Customer WordPress site registration, status, disconnect and plugin guide/download.
- Customer billing history/portal and account-facing site/license surfaces.
- Operational customer, website, scan and queue data in Hostinger MySQL; canonical licensing/audit/billing state in Supabase PostgreSQL; private PDF/logo files in Hostinger storage.

## SaaS licensing, packages and billing
- License validation and quota/usage controls.
- Audit quota reservation/release behavior.
- Canonical Starter, Pro and Business package IDs.
- Package feature/entitlement mapping and operator-managed package pricing/Paddle price IDs.
- Paddle checkout/customer portal integration foundations and billing event/mirror/outbox processing.
- Subscription and billing lifecycle records, event fingerprints and operational reconciliation paths.
- Paid feature/entitlement enforcement paths; production payment acceptance remains dependent on configured provider credentials and lifecycle verification.

## Agency and multi-client workflows
- Agency portal and business-agency workspace foundations.
- Agency team authentication by verification code.
- Team invitations, membership roles, workspace access and session controls.
- Agency client workspaces and client inventory.
- Agency usage and audit-result views, including owner/team-scoped private client PDF downloads with workspace identity and entitled white-label branding.
- Agency website connection token, WordPress registration/status/disconnect paths.
- Agency branding settings and customer-facing branding entitlement for eligible plans; authenticated agency team sessions can retrieve the private logo without exposing storage keys.
- Agency team activity and access controls.
- Multiple-client management is package-gated by the Business plan contract.

## Administration and operations
- Admin portal and admin scan API.
- Admin package/price management and package actions.
- Admin customer lifecycle/session controls and customer identity search.
- Admin agency inventory/status and team operations.
- Admin audit/activity logs and billing/operational diagnostics, including safe configuration-readiness indicators for Paddle, SMTP, account auth, browser audit service, private storage, scheduled cleanup and public contact delivery (secret values are never returned).
- Database migrations for core SaaS, billing, customer identity/session, WordPress, agency, scan jobs and outbox operations.
- Operational runbooks, backup/restore and launch preflight documentation.
- Backend automated test suite and browser-worker tests are present in the repository.

## Explicit scope boundaries
- Audits are bounded public, unauthenticated HTTP(S) checks unless a separately authorized integration is configured.
- Google Search Console index/performance status requires owner-authorized data; public crawling does not prove index status.
- Backlink/competitor datasets require a suitable provider/API or user-provided export.
- The browser worker does not claim full cross-browser/device coverage, field INP/Core Web Vitals in all cases, manual WCAG conformance, authenticated checkout completion or active penetration testing.
- Detected analytics tags do not prove events or attribution work.
- Security-header checks do not constitute a complete OWASP assessment or compliance certification.
- Reports do not guarantee rankings, revenue, conversions, security or legal compliance.


## Durable customer scan operations (source-verified)
- Customer scan submission accepts up to 1,000 URLs, normalizes and validates every URL, requires all submitted URLs to belong to one host, and enqueues persistent 10/11-URL batches in the Hostinger operational database.
- Optional Business-plan agency workspace assignment requires an active agency, active workspace, connected active WordPress client site, and exact submitted-host match.
- Agency WordPress plugin/site integration authenticates with a hashed site token and checks the active agency/workspace/site relationship before queuing scans.
- Customer APIs list paginated batches and scan history, retrieve batch/job results, cancel queued jobs, retry eligible failed jobs, and update/archive customer websites. Ownership is scoped to the authenticated license key in the inspected scan API paths.
- Worker claims durable jobs, renews leases on a heartbeat, stops billable audit work if lease ownership cannot be confirmed, reserves quota, persists one audit lead per source job, and releases reservations on interrupted work.
- Worker audit orchestration records module-level completion/unavailable/error states for homepage checks, PageSpeed, bounded crawl, conversion/paid-traffic checks, and rendered browser diagnostics; it does not infer passes for unavailable modules.

## Account and agency lifecycle (source-verified)
- Passwordless customer login uses emailed verification codes, hashed session tokens, expiring/revocable sessions, device-session listing, individual revocation, logout and revoke-other-sessions.
- Customer email changes use a separate verification challenge and update/synchronization paths.
- Customer profile, WordPress site status/disconnect, plugin guide/download, account billing and usage surfaces are implemented in the API/portal paths.
- Business agency workflows include agency creation/lookup, team login, team invitations and roles (admin/analyst/viewer), workspace-scoped access, client websites, usage, and agency WordPress connection/audit flows.
- White-label branding is represented as an entitlement-gated customer-facing branding capability; this is distinct from claiming every plan includes it.

## Operational and report details
- /health-check independently checks PostgreSQL licensing tables and Hostinger MySQL operational tables, including expected columns and indexes, and returns structured not-ready details when schema requirements are unmet.
- Browser worker authenticates requests with timestamped HMAC-SHA256 signatures, rejects stale signatures, limits request body size, validates public HTTP(S) targets, and caps rendered pages, browser requests and same-site navigation. Replay IDs use atomic Redis REST `SET NX EX` claims when configured; `BROWSER_AUDIT_REQUIRE_DURABLE_REPLAY=true` fails closed if the shared store is absent. Process-local replay protection remains a single-instance compatibility mode only.
- PDF reports consolidate findings, outcomes, evidence, limitations and prioritized remediation/business-impact content; report output includes designed scorecards and infographics. Security assessment is a structured heuristic summary, not a compliance certification.

## Private report and branding storage (source-verified)

- Generated PDF reports and customer branding logos are stored through the Hostinger private-storage bridge; the API keeps opaque storage keys and report/logo metadata rather than exposing public file paths.
- Bridge requests use HMAC-SHA256 signatures, timestamp validation, nonce replay protection, allow-listed operation/key formats, bounded request/response bodies and no automatic HTTP redirect following.
- PDF downloads verify the stored object's SHA-256 when a digest is available. Upload receipts are validated; ambiguous or invalid upload outcomes trigger best-effort idempotent cleanup.
- The PHP bridge validates upload type/signature, rejects partial disk writes and removes incomplete temporary uploads. Private folders and configuration files have direct-access denial rules.
- Report retention is configurable (default seven days); report history/summary metadata remains after PDF expiry. Customer logos have an independent lifecycle.
- Cleanup uses persisted retry state and bounded claims; failed report/logo cleanup attempts are rotated fairly rather than repeatedly starving older objects.
- Bulk-scan screenshots use private Hostinger objects with durable license/job/result ownership, exact finding/page association, checksum validation, report-retention expiry and retryable cleanup.
- Agency PDF cover and document metadata identify the client workspace; owner branding is loaded from private storage only when the current plan grants white-label branding, and a missing logo does not block report generation. Customer and agency retrieval is authenticated and workspace-scoped where applicable; private scan PDFs are rendered on demand without creating duplicate saved reports. Source tests pass; the new Hostinger schema migration and deployed storage/browser acceptance remain unverified.
- The legacy PDF migration CLI is dry-run by default, requires explicit `--apply`, honors owner-managed Hostinger retention settings, and verifies uploaded bytes/digests before source binary cleanup. This is code/test coverage, not evidence that the migration has been run against production data.

## Admin customer and billing lifecycle (source-verified)

- Admin APIs provide paginated customer identity search and account-wide detail across linked licenses, sessions, WordPress links, support notes and billing history.
- Privileged account actions require the admin key, exact customer-email confirmation and an operator reason; customer session revocation, WordPress-link management and API-key lifecycle controls are exposed through scoped endpoints.
- Admin customer/license views include expiry-aware effective access, usage/report counts, payment history and sanitized action history. Agency administration includes paginated tenant, workspace, member and website views plus suspension/reactivation.
- Package administration supports create, update and soft-deactivate operations; package validation and entitlement/quota handling remain backend-enforced.
- Paddle checkout and signed webhook handlers support subscription/payment lifecycle processing, event deduplication, provider-event ordering, billing-period reconciliation and delayed-failure idempotency.
- Customer billing history and Paddle billing-portal sessions are scoped to the authenticated account and remain available for billing self-service when audit access has expired or been deactivated.
- PostgreSQL billing events are mirrored to Hostinger through a durable, ordered per-license outbox with bounded retries and recovery/backfill markers. Admin diagnostics expose billing attention and mirror queues, and controlled reconciliation/retry endpoints are present.
- Admin and customer billing functionality is implemented in repository code/tests; live Paddle sandbox/production lifecycle acceptance and staging-database reconciliation remain separate release gates.

## Public marketing contact (source-verified)

- The WordPress marketing theme submits contact requests to the FastAPI public-contact endpoint using a shared HMAC secret.
- The endpoint validates signatures/timestamps, applies replay protection and sends through configured platform SMTP to an explicitly configured recipient. SMTP delivery and provider acceptance require environment configuration and a controlled inbox test.
