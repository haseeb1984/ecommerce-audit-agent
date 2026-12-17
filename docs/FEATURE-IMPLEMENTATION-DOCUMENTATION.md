# Ecommerce Audit Agent — Portfolio Product Overview & Feature Catalogue

> **Purpose: portfolio/product narrative, not implementation-status evidence.**  
> Product: **Ecommerce Audit Agent — AI-Assisted Ecommerce Website Audit & Agency SaaS Platform**  
> Repository: `haseeb1984/ecommerce-audit-agent` · Documentation review: 18 December 2026  
> This document describes the product's intended positioning, feature groups and expansion direction. It is not a guarantee that every listed capability is complete, enabled in a deployed environment, or accepted in production.

## Implementation status and verification boundary

Use the following repository documents for current engineering status rather than treating this portfolio catalogue as a source of implementation truth:

- `docs/FEATURES.md` — source-backed implemented feature register and explicit scope boundaries.
- `docs/GAPS.md` — known security, tenant-isolation, operational and release-verification gaps.
- `docs/ROADMAP.md` — release acceptance sequence and approval boundaries.
- `docs/saas-implementation-master-checklist.md` — detailed account, agency, billing, migration and staging acceptance tracker. Check its dated evidence against the current branch before relying on it; historical snapshots are not current verification.

**Latest repository CI evidence at this review:** PR #364 head `214de0ced81d7310943f2e284760b2e48ed1ae81` completed GitHub Actions run [#50132014208](https://github.com/haseeb1984/ecommerce-audit-agent/actions/runs/50132014208) successfully on 18 December 2026. The run passed dependency pin/hash verification, vulnerability audit, Python compilation, the configured automated test suite, PHP lint, embedded frontend JavaScript syntax checks, synthetic PDF generation and WordPress package builds. Real-public-website browser/PDF smoke-test steps were skipped and are not counted as passed.

**Not established by that CI run:** production database migrations, Hostinger storage deployment, live SMTP delivery, live Paddle lifecycle acceptance, production configuration/readiness, customer-site installation, real customer-site audits, or production release approval. PR #364 remains draft and unmerged. Do not treat planned capabilities in Section 19 as implemented features.

## 1. Product overview and positioning

Ecommerce Audit Agent is an AI-assisted ecommerce website audit and optimization platform that evaluates public storefronts and turns technical evidence into structured findings, practical recommendations and customer-ready reports.

The platform combines browser-driven website inspection, technical SEO and crawlability checks, accessibility signals, performance diagnostics, ecommerce product consistency, conversion and trust observations, security posture checks, customer account management, subscription licensing, usage quotas, WordPress connectivity, white-label reporting and agency client workspaces.

**Target users**
- Ecommerce store owners and operators.
- WooCommerce and WordPress merchants.
- Digital marketing and ecommerce agencies.
- SEO, accessibility and performance consultants.
- Website development and optimization teams.
- Business owners who need understandable audit findings and prioritized improvement plans.

**Core value proposition**
- Inspect ecommerce storefronts through a structured audit engine.
- Combine static HTML and rendered-browser evidence.
- Identify technical, SEO, accessibility, performance and conversion-related signals.
- Present findings with evidence, affected URLs and recommended next steps.
- Generate downloadable PDF reports.
- Manage audits, licenses and usage through a customer portal.
- Connect WordPress sites through an official plugin.
- Offer white-label and multi-client agency capabilities through package entitlements.

## 2. Platform architecture

- Python FastAPI application.
- Isolated browser audit worker using Playwright.
- Static HTML and public-resource inspection modules.
- PostgreSQL audit/licensing records.
- Hostinger MySQL operational SaaS data integration.
- Supabase-backed licensing and audit-engine persistence paths.
- Customer portal, agency portal and platform admin portal.
- PDF report generator using ReportLab.
- Official WordPress plugin for site registration and audit operations.
- Paddle subscription checkout and customer portal handoff.
- Queue/worker orchestration for audit jobs.
- Structured evidence, coverage manifest and audit report storage.

### Main audit lifecycle
1. Customer, agency member or authorized API client submits a website audit.
2. Backend authenticates the account/license and checks package entitlements and quota.
3. Audit job is reserved and queued.
4. Browser worker inspects bounded public website pages.
5. Static and rendered-page checks gather evidence across audit categories.
6. Findings are normalized with status, severity, evidence and recommendations.
7. Audit coverage and execution limitations are recorded.
8. Results are persisted and assembled into a structured report.
9. Customer/agency views the report and can download supported PDF deliverables.

## 3. Audit engine and website inspection

### Audit orchestration
- Audit submission API.
- Customer/license authorization.
- Package feature entitlement checks.
- Monthly audit quota reservation.
- Concurrent audit limit enforcement.
- Audit job lifecycle and status.
- Scan queue and worker processing.
- Audit lead and report records.
- Scan batch sequencing and cancellation support.
- Idempotent audit/lead submission workflows.

### Browser-driven inspection

- Mobile and desktop viewport captures for customer-facing report evidence.
- Browser-rendered product-page inspection, visible product/offer evidence and screenshot-to-finding association.
- Per-page browser diagnostics returned through the isolated worker API.
- Worker health endpoint and signed service-to-service request verification.
- Isolated Playwright browser worker.
- Authenticated worker requests.
- Public website navigation.
- Bounded page rendering.
- Page metadata extraction.
- Rendered DOM inspection.
- Navigation timing diagnostics.
- Resource and network request summaries.
- Viewport and responsive-layout inspection.
- Rendered ecommerce accessibility signals.
- Browser worker request/page limits.
- Safe evidence URL normalization.

### Bounded crawl and discovery

- Sitemap and homepage discovery are combined with bounded same-origin crawling.
- Crawl analysis includes ecommerce catalogue navigation, product/category page patterns, parameterized URL variants and canonical target comparisons.
- Privacy/tracking signals and sensitive GET-form observations are included in public-page review.
- Hreflang and regional/language relationship inspection.
- Meta-refresh and anchor-name observations that help explain navigation and crawl behavior.
- Same-origin page crawling.
- Homepage link discovery.
- Sitemap URL discovery.
- Robots.txt inspection.
- Crawl depth/page caps.
- Link response checks.
- Internal link analysis.
- URL normalization and deduplication.
- Page-level audit evidence.
- Crawl coverage reporting.

## 4. Technical SEO and indexability

### On-page and technical SEO
- Page title inspection.
- Meta description inspection.
- Heading structure signals.
- Canonical URL checks.
- Duplicate/ambiguous metadata signals.
- Page-level HTML document basics.
- Crawl and discovery diagnostics.
- Internal-link response checks.
- Redirect and HTTP response observations.
- Technical SEO recommendations.

### Robots and sitemap
- robots.txt availability and parsing.
- Applicable crawler directives.
- Allow/disallow path evaluation.
- Sitemap reference discovery.
- XML sitemap parsing.
- Sitemap URL status observations.
- Child sitemap discovery.
- Sitemap/canonical consistency signals.

### Indexability and search visibility
- Public indexability signals.
- Robots meta directives.
- Canonical/indexability observations.
- Google indexing evidence category.
- LLMs.txt convention checks.
- Structured data and schema inspection.
- International SEO and hreflang checks.

### SEO evidence principles
- Record the tested URL and observed time.
- Distinguish public signals from verified Google Search Console indexing data.
- Report source and confidence.
- Do not infer exact index status from a public crawl alone.
- Keep each check's outcome distinct from category-level coverage.

## 5. Accessibility, ARIA and document quality

### Accessibility signals
- HTML language declaration.
- Main and landmark structure.
- Heading and document structure signals.
- Form control labels.
- Accessible names.
- ARIA attribute and reference checks.
- Duplicate ID and label-reference checks.
- Keyboard-focus related source signals.
- Hidden/focusable element signals.
- Image alternative-text source checks.
- Embedded frame and interactive-control signals.

### WCAG review support
- WCAG 2.2 Level A/AA reference framework.
- Automated accessibility checks.
- Manual review checklist.
- Keyboard-only navigation review guidance.
- Visible focus review.
- Contrast and non-text contrast review.
- Zoom and reflow review.
- Screen-reader task review.
- Dynamic update and error-message review.

### Document basics
- HTML language.
- Character encoding.
- Title element.
- Meta description.
- Document landmarks.
- Basic semantic document structure.

### Accessibility reporting
- Verified source-level findings.
- Manual-review-required findings.
- Not-tested and insufficient-data states.
- Evidence and verification steps.
- Standards references where applicable.

## 6. Performance and Core Web Vitals diagnostics

### Static performance signals
- Image count and dimensions.
- Lazy-loading observations.
- First-image loading/fetch-priority signals.
- External script count.
- Stylesheet count.
- Inline script/style size.
- Resource-loading recommendations.

### Browser performance observations
- Navigation timing.
- Rendered page resource summaries.
- Largest Contentful Paint support/measurement where available.
- Cumulative Layout Shift support/measurement where available.
- Long-task observation where browser support is available.
- Page-level performance evidence.

### PageSpeed and field data

- Google PageSpeed Insights/Lighthouse mobile performance run.
- Lab observations include performance score, Speed Index, LCP, CLS, Total Blocking Time and server response/TTFB where returned.
- URL-level and origin-level Chrome UX Report field data can include LCP, CLS, INP, FCP and TTFB percentiles, category labels and distribution bands.
- Field-data context identifies its provider, rolling 28-day collection window, URL/origin scope and available device context.
- Lighthouse version, fetch time, final URL and form factor are retained as run context where supplied.
- PageSpeed/performance diagnostic category.
- Lab versus field data distinction.
- Run context and page-level evidence.
- Performance recommendations and retest guidance.

## 7. Ecommerce product and catalogue consistency

### Product page inspection
- Product and product-detail page discovery.
- Product/category/collection page signals.
- Visible product name.
- Visible price.
- Currency evidence.
- Stock/availability wording.
- SKU and GTIN signals.
- Product page structured data.
- Product schema count and source evidence.
- Visible offer versus Product JSON-LD consistency checks.

### Catalogue and shopping signals
- Product/category discovery.
- Product detail page path patterns.
- Product availability observations.
- Product data completeness signals.
- Structured product data.
- Variant and collection-related page observations where visible.

### Ecommerce consistency reporting
- Source-visible values.
- Schema values.
- Currency ambiguity handling.
- Availability normalization.
- Evidence-linked findings and recommendations.

## 8. Security, trust and technical diagnostics

### Transport and SSL/TLS
- HTTPS availability.
- Certificate validity and expiry signals.
- Hostname/chain observations where measurable.
- HTTP-to-HTTPS behavior.
- Mixed-content observations.
- TLS transport configuration signals.

### Security headers and cookies
- Standard security header inspection.
- Header quality signals.
- Cookie security attributes.
- Public security baseline observations.

### Public exposure checks
- Passive public exposure probes.
- Directory and sensitive-file exposure signals.
- Public API/documentation exposure checks.
- Exposed configuration and repository metadata signatures.
- Dependency advisory category.
- Target-side dependency version signals.

### Trust Inspector
- Visible trust-signal checks.
- Payment/security mark observations.
- Guarantee and trust badge signals where checked.
- Trust-related evidence and review context.

### Security reporting
- Passive and non-destructive public checks.
- Evidence and confidence.
- Scope and limitation context.
- Clear distinction between detected signals and a full security assessment.

## 9. Conversion, mobile UX and analytics diagnostics

### Conversion and user experience
- Conversion journey observations.
- Ecommerce page usability signals.
- Checkout and conversion-related page checks where publicly observable.
- Conversion Dossier for Pro and Business packages.
- Actionable conversion recommendations.
- Paid-traffic waste and conversion diagnostic category.

### Mobile UX
- Viewport declaration inspection.
- Responsive viewport source signals.
- Narrow-width review guidance.
- Text readability and overflow review context.
- Touch target and layout review where browser evidence supports it.
- Manual device testing recommendations.

### Pixel and analytics diagnostics
- Detectable analytics tags/pixels.
- Pixel and analytics diagnostic category.
- Script presence versus verified event behavior distinction.
- Consent and authenticated-flow limitations.
- Conversion event verification guidance.

## 10. Evidence-first findings and coverage manifest

### Finding model
Each finding can include:
- Stable finding ID.
- Audit category.
- Title.
- Status.
- Severity.
- Evidence.
- Explanation.
- Recommendation.
- Verification steps.
- Source URL.
- Observed timestamp.
- Test method.
- Evidence confidence.
- Standard references.
- Estimated effort and basis.
- Dependencies.
- Potential benefit and risk context where evidence supports it.

### Finding statuses
- Verified.
- Manual review required.
- Not tested.
- Insufficient data.

### Severity and prioritization
- Critical.
- High.
- Medium.
- Low.
- Informational.

### Coverage manifest

- Dedicated coverage identifiers also include duplicate content, international SEO, privacy/tracking signals, ecommerce catalogue navigation, product schema, mobile UX, paid-traffic observations and dependency advisories.
- Every check outcome is recorded separately from the category summary, so the report can explain the evidence denominator and test state for each sampled page.
The audit engine maintains separate categories for:
- Technical SEO.
- Crawlability.
- Broken internal links.
- robots.txt.
- XML sitemap.
- llms.txt.
- Indexability.
- Google indexing.
- SSL/TLS and transport.
- Security headers.
- Public security exposure.
- Cookie security.
- API/documentation exposure.
- General security baseline.
- Performance.
- Accessibility.
- ARIA.
- Image alt text.
- Trust signals.
- Pixel and analytics.
- Mobile UX.
- Ecommerce.
- Structured data.
- International SEO.
- Backlink and competitor datasets.
- Content quality.
- Conversion and paid traffic.
- Dependency advisories.

The coverage manifest reports the categories and checks represented by the current run, including tested pages and explicit limitations.

## 11. Reports and PDF deliverables

### Structured audit report
- Executive summary.
- Audit scope and coverage.
- Category-level findings.
- Finding severity and status.
- Affected page URLs.
- Evidence and observations.
- Technical explanation.
- Recommended remediation.
- Verification/retest steps.
- Coverage manifest.
- Explicit limitations and not-assessed context.

### PDF report generation

- Editorial cover and executive overview with audit date, target, inspected-page count and consolidated finding totals.
- Vector phase illustrations, severity-mix and outcome visualizations, phase scorecards and a generated table of contents with PDF bookmarks.
- Desktop and mobile browser screenshots are included only when actual captures are supplied; the mobile capture is labeled with its 390 CSS-pixel viewport.
- Affected-page evidence can include a screenshot captured from that exact URL; homepage screenshots are not substituted for another affected page.
- Per-finding optional implementation-support suggestions are mapped to verified, non-informational findings and relevant service categories.
- Dedicated conversion/paid-traffic evidence table distinguishes public landing-page and tag signals from ad-account spend, attribution, CPA, ROAS and event-delivery data.
- ReportLab PDF generation.
- Branded report presentation.
- Structured sections and tables.
- Table of contents support.
- Page-level evidence.
- Outcome summaries with explicit denominators.
- Sanitized public evidence links.
- Credential and URL secret redaction.
- Report persistence and retrieval.
- Customer-facing PDF export.
- Conversion Dossier deliverable for eligible plans.

### Report integrity
- Findings are based on recorded check results.
- No pass percentage is inferred from absent checks.
- Coverage summaries use explicit denominators.
- Measured values are separated from qualitative recommendations.
- AI may explain and organize evidence but does not invent audit measurements.

## 12. Customer SaaS portal and account management

### Customer account
- Customer registration and login.
- Passwordless authentication flows.
- Customer identity and verified email.
- Email change and verification workflows.
- Customer session/device management.
- Session revocation.
- Account recovery and email-change controls.
- Customer billing history.
- Customer account profile and preferences.

### License and API key
- Software license records.
- API key management.
- License validation.
- License-to-customer identity binding.
- Site-bound WordPress connection.
- Usage quota and audit allowance visibility.
- Entitlement and plan information.
- License attention and billing status.
- Secure account recovery and session controls.

### Customer audit workspace

- Paginated audit/report history and saved report retrieval.
- Report coverage and evidence endpoints for reviewing category outcomes and URL-linked observations.
- Customer activity and usage history, package allowance and current usage visibility.
- Email delivery of eligible saved PDF reports to an explicitly supplied recipient.
- Submit website audits.
- View audit history.
- Inspect audit status.
- View structured findings and evidence.
- Download saved PDF reports.
- Manage connected WordPress website.
- Review usage and package entitlements.

## 13. WordPress and WooCommerce integration

### Official WordPress plugin

- Twice-daily entitlement heartbeat for the connected site.
- Customer billing history and subscription-period visibility with secure Paddle customer-portal handoff.
- One-time WordPress administrator identity linking code with a ten-minute expiry and single-use claim.
- Agency connection uses a separate one-time token and per-site credential rather than sharing the agency owner's license key with a client site.
- Plugin package can be downloaded from the SaaS deployment and installed through the standard WordPress plugin upload flow.
- WordPress plugin installation and activation.
- Customer license connection.
- Site registration.
- WordPress identity linking through one-time code.
- Site-bound audit/report authorization.
- Plan and quota information.
- WordPress and WooCommerce version metadata.
- Run comprehensive audit from WordPress admin.
- Stream PDF report to administrator browser.
- List saved reports.
- Secure authenticated report download.
- Remote site disconnect.
- Connection and identity management.

### Agency client connection
- One-time agency connection token.
- Client site registration to a Business agency workspace.
- Dedicated per-site credentials.
- Site credential revocation.
- Client-scoped audit submission.
- Agency quota/concurrency accounting.
- Agency dashboard visibility of audit progress and structured findings.

### WooCommerce support
- Automatic WooCommerce detection.
- WooCommerce version metadata.
- Ecommerce-specific audit signals.
- WordPress plugin remains usable for core audit functions without requiring WooCommerce.

## 14. Agency portal and multi-client management

### Business agency package
- Agency account.
- Multiple client workspaces.
- Client website inventory.
- Client-level audit history.
- Client-level usage and settings.
- Shared Business audit allowance and concurrency.
- Agency dashboard and client inventory.

### Team collaboration

- Passwordless team sign-in through emailed one-time verification codes.
- Team session inventory and revocation.
- Role-scoped workspace access is checked on agency team audit, client, and branding operations.
- Team member invitations.
- Email invitation delivery.
- Invitation acceptance and revocation.
- Agency role selection: admin, analyst, viewer.
- Workspace-scoped client access grants.
- Revocable team sessions.
- Team member access management.
- Client audit attribution.

### Agency administration
- Agency team branding.
- Agency usage visibility.
- Client inventory pagination.
- Client website connection management.
- Agency suspension/reactivation controls.
- Team-session revocation.
- Agency operational workflows.

### White-label branding
- Customer-configurable brand name.
- Logo.
- Primary color.
- Branding applied to eligible SaaS surfaces and customer deliverables.
- Workspace-scoped branding settings.

## 15. Platform administration and operations

### Admin portal
- Customer directory.
- Customer identity search.
- Customer lifecycle management.
- Customer session controls.
- Customer billing and subscription visibility.
- License and API-key operations.
- Package and plan administration.
- Agency inventory and detail views.
- WordPress site inventory.
- Audit scan operations.
- Scan job controls and cancellation.
- Operational queue/session guards.
- Billing mirror diagnostics.
- Platform activity filters.
- Admin action audit logs.

### Admin customer lifecycle
- Customer account identity lookup.
- Customer access/session management.
- Email identity change workflows.
- Account recovery controls.
- Customer lifecycle synchronization.
- License and subscription attention views.

### Operational tooling

- Durable scan-job lease renewal, bounded retries, deferred execution, cancellation and failed-job retry.
- Worker-cycle reporting for claimed slots, completed jobs, slot errors and deferred synchronization work.
- Durable reconciliation queues for customer lifecycle actions, verified customer email identity changes and Paddle billing-history mirrors.
- Bounded cleanup of expired authentication challenges and stale/revoked sessions.
- Customer and agency scan-batch history, progress and per-job result retrieval.
- Scan worker API.
- Scan queue.
- Outbox retry and reconciliation.
- Billing mirror synchronization.
- Paddle webhook handling.
- Operational database migration tools.
- Production readiness checks.
- Deployment operations runbook.
- Audit worker monitoring.

## 16. Packages, billing and entitlements

### Canonical packages

| Capability | Starter | Pro | Business |
|---|---:|---:|---:|
| Standard ecommerce audits | Included | Included | Included |
| Monthly audit allowance | 100 | 500 | 2,000 |
| Concurrent audits | 1 | 3 | 10 |
| Conversion Dossier | — | Included | Included |
| White-label branding | — | Included | Included |
| Agency / multiple-client management | — | — | Included |
| Direct API access | — | — | Included |

### Billing and subscription
- Operator-managed package catalogue.
- Paddle checkout.
- Paddle customer portal handoff.
- Subscription billing period visibility.
- Billing history.
- Customer billing management.
- Webhook-driven subscription updates.
- Billing mirror and synchronization outbox.
- Package price and entitlement consistency.
- Plan-based quota and concurrency.
- Package feature enforcement through backend APIs.

### Account/package model
- Individual customer account tied to one verified email and one license.
- One active WordPress site per individual license.
- Site replacement through explicit disconnect/reconnect.
- Business agency client workspaces as a separately entitled capability.
- Business team members access only explicitly granted client workspaces.

## 17. Integrations and data architecture

### External integrations

- Google PageSpeed Insights API and Lighthouse/Chrome UX Report signals.
- Groq chat completion API for structured AI pitch generation and compatible-model discovery/recovery.
- SMTP delivery for account login codes, email-change verification, agency invitations and audit-report delivery.
- GitHub Actions scheduled scan-worker invocation.
- WordPress REST API.
- Official Ecommerce Audit Agent WordPress plugin.
- WooCommerce metadata.
- Paddle billing.
- Supabase PostgreSQL licensing/audit records.
- Hostinger MySQL operational SaaS data.
- Isolated Playwright browser worker.
- Public website resources and sitemap sources.
- Optional PageSpeed metrics integration.

### Data domains
- Customer accounts and identities.
- Licenses and API keys.
- Package catalogues and entitlements.
- Audit quota reservations.
- Audit leads and scan jobs.
- Audit reports and findings.
- WordPress sites and site credentials.
- Agency accounts and client workspaces.
- Agency team members and access grants.
- Agency usage events.
- Billing events and subscription records.
- Operational outbox and audit logs.

## 18. End-to-end product journeys

### Ecommerce audit journey
Customer connects a website, selects an audit, the platform validates entitlement and quota, browser worker inspects pages, audit modules produce evidence-backed findings, and the customer receives a structured report.

### WordPress-connected store journey
Customer installs the official plugin, connects a license, registers the WordPress site, launches an audit from WordPress admin and downloads the saved report through authenticated plugin actions.

### Agency client journey
Business agency creates a client workspace, connects the client's WordPress site through a one-time token, grants team access, submits client audits under shared Business entitlements and reviews client-specific results.

### White-label consultancy journey
Pro or Business customer configures brand name, logo and primary color, then presents eligible customer-facing portal and report experiences under its own branding.

### Platform operations journey
Platform administrator manages packages, customers, licenses, agencies, audit jobs, billing state, WordPress connections and operational queues through the admin portal.

## 19. Product expansion roadmap

These capabilities represent the broader product direction and should be included as planned product scope alongside the current audit and SaaS capabilities.

### Audit intelligence
- Deeper competitor and backlink data connectors.
- Expanded authenticated checkout and customer journey testing.
- More advanced structured data validation.
- Expanded Core Web Vitals and field-data integration.
- More detailed ecommerce product variant and category analysis.
- Broader analytics and conversion event verification.

### AI audit intelligence
- AI-assisted executive summaries.
- Evidence-linked finding explanations.
- Context-aware remediation plans.
- Cross-category issue prioritization.
- Industry and ecommerce-platform benchmarks.
- Multi-language report generation.

### Agency and white-label expansion
- Advanced report branding and PDF templates.
- Client-specific report customization.
- Agency-level performance dashboards.
- Team workflow approvals.
- Expanded agency billing and client package management.

### Platform integrations
- Additional CMS and ecommerce connectors.
- More analytics and Search Console data connections.
- Additional performance data sources.
- Developer API and webhook ecosystem.
- Expanded data export and reporting integrations.

### Optimization workflow
- Remediation task tracking.
- Retest scheduling.
- Before/after audit comparison.
- Issue resolution history.
- Continuous monitoring and recurring audits.
- Client-facing optimization progress reports.

## 20. Portfolio-ready product description

**Short description**

Ecommerce Audit Agent is an AI-assisted ecommerce website audit SaaS that evaluates SEO, crawlability, accessibility, performance, security, trust, product consistency and conversion signals, then delivers structured findings and PDF reports through customer, WordPress and agency portals.

**Long description**

Ecommerce Audit Agent helps ecommerce businesses and agencies understand how their storefronts perform across technical and customer-experience dimensions. Its FastAPI audit engine combines bounded website crawling, static HTML checks and isolated Playwright browser inspection to evaluate technical SEO, robots and sitemap behavior, accessibility and ARIA signals, performance diagnostics, security headers and public exposure, trust indicators, analytics tags, mobile UX, product data consistency, structured data and conversion-related observations. Evidence is normalized into structured findings with status, severity, affected URLs, explanations, recommendations and verification steps, then assembled into downloadable PDF reports. The SaaS platform adds customer accounts, license and quota management, Paddle billing, an official WordPress plugin, white-label customer experiences and Business-plan agency workspaces with client websites, team invitations and role-scoped access.

**Portfolio feature groups**
1. Comprehensive Ecommerce Website Audits
2. Browser-Driven Storefront Inspection
3. Technical SEO & Crawlability
4. Accessibility, ARIA & WCAG Review Signals
5. Performance & Core Web Vitals Diagnostics
6. Security, SSL/TLS & Trust Inspector
7. Product, Catalogue & Structured Data Checks
8. Conversion, Mobile UX & Analytics Diagnostics
9. Evidence-First Findings & Coverage Manifest
10. PDF Audit Reports & Conversion Dossier
11. Customer SaaS Portal & Licensing
12. Official WordPress/WooCommerce Plugin
13. Pro White-Label Branding
14. Business Agency Client & Team Management
15. Paddle Billing, Quotas & Direct API Access

## 21. Documentation conventions

- Treat the evidence-based audit engine, AI-assisted lead dossier, customer SaaS, WordPress plugin and agency workspace as one integrated Ecommerce Audit Agent product.
- Describe PageSpeed lab measurements separately from Chrome UX Report field data.
- Describe public marketing-tag detection separately from verified pixel/event delivery and ad-account attribution.
- Explain bulk scans as sequential URL jobs grouped into batches, with quota reservation and durable worker processing.
- Present the PDF as a visual, evidence-linked deliverable with actual browser captures where available; explanatory vector artwork is not website evidence.

- Present Ecommerce Audit Agent as an integrated audit engine and SaaS platform, not only a website scanner.
- Include audit categories, report deliverables, customer workflows, WordPress integration, agency features and package entitlements.
- Explain that automated findings and manual-review requirements are distinct.
- Keep measured evidence separate from recommendations and inferred business impact.
- Do not claim full WCAG conformance, guaranteed Google indexing, guaranteed rich results, guaranteed security or guaranteed conversion uplift from automated checks alone.
- Do not invent package prices; use the operator-managed catalogue.
- Use positive, capability-focused descriptions across the portfolio feature catalogue.
- Publish performance, customer and business-result metrics only when supported by measured evidence.

## 22. AI-assisted prospect audit and lead dossier

### Prospect performance assessment
- Accept a public ecommerce domain or page URL and normalize it to a safe canonical HTTPS target.
- Request a mobile Google PageSpeed Insights/Lighthouse performance run.
- Capture mobile performance score and Speed Index, with LCP, CLS, Total Blocking Time and TTFB/server-response observations where returned.
- Preserve available URL-level and origin-level field-data metrics and context separately from lab measurements.
- Retain final URL, fetch timestamp, Lighthouse version and form-factor context where supplied.
- Provide a validated public website target boundary that rejects private/local destinations and strips query strings/fragments before forwarding provider requests.

### AI-generated outreach dossier
- Combine the store URL, structured PageSpeed metrics and contact email into a lead dossier.
- Use Groq with configurable model selection for structured pitch generation.
- Discover compatible models and recover from model retirement or response-format incompatibility.
- Generate a personalized email subject, email body and evidence-based revenue-leak hypothesis.
- Apply a deterministic fallback pitch when model output makes unsupported business claims or when a safe evidence-led fallback is required.
- Keep measured PageSpeed results distinct from unmeasured ad spend, conversion rate, revenue and ROI; avoid invented financial values or guaranteed outcomes.

## 23. Bulk audit submission and durable scan orchestration

### Bulk submission
- Submit up to 1,000 public page URLs in a single bulk request.
- Normalize and validate every URL before queue creation.
- Keep all URLs in one submission within the same ecommerce website.
- Support 10-URL or 11-URL batch grouping.
- Persist each URL as an independently tracked scan job inside its sequential batch.
- Use request IDs, request hashes and per-license batch sequence allocation to make repeated submissions idempotent.
- Return batch IDs, job IDs, submitted URL counts, new-job counts and replay metadata.

### Queue and worker lifecycle
- Persist job identity, lease owner, attempt count, retry timing, claim state, quota reservation and quota-consumption state.
- Claim jobs through bounded worker leases, renew active leases and recover stale claims.
- Complete, defer, cancel or retry jobs through explicit queue transitions.
- Support failed-job retry and customer-visible batch/job history.
- Run a scheduled GitHub Actions worker invocation every five minutes, with up to ten jobs requested per cycle.
- Enforce plan-level monthly quota and maximum concurrency through the licensing database.
- Reconcile customer lifecycle, verified-email identity and Paddle billing mirror outboxes as part of worker operations.
- Clean up expired login/email challenges and stale/revoked sessions in bounded batches.
- Report processed, deferred and worker-slot outcomes to the scheduler.

## 24. Visual audit reporting and evidence-linked recommendations

### Report composition
- Branded editorial cover with site identity, audit timestamp, pages inspected, total findings and priority finding counts.
- Executive overview, report-reading guidance and phase-by-phase visual summary.
- Table of contents and navigable PDF bookmarks.
- Severity mix, outcome breakdowns and phase scorecards based on recorded outcomes.
- Security baseline assessment based on explicitly observable controls.
- Dedicated conversion and paid-traffic coverage section with transparent account-data boundaries.
- Evidence-linked finding pages with affected URLs, explanation, recommended solution, verification guidance and impact context.
- Prioritized actions selected from verified or manual-review-required critical, high and medium findings.

### Visual evidence and advisory layer
- Real desktop/mobile browser captures supplied by the audit run.
- Issue-specific screenshots tied to the exact affected URL.
- Optional implementation-support suggestions for relevant verified findings, including performance, technical SEO, accessibility, security, trust, analytics and conversion review.
- Optional support suggestions are presented as service discussions, not as proof of required work or guaranteed business outcomes.
- Report text and evidence URLs are sanitized to remove credential-like values, URL query secrets and unsupported links.
