# WordPress and WooCommerce integration

## Plugin package

The installable plugin source is in `wordpress-plugin/ecommerce-audit-agent/`:

- `ecommerce-audit-agent.php` — admin dashboard, authenticated SaaS client, site registration, usage display, audit execution, and saved-report download.
- `readme.txt` — WordPress.org-style installation and security documentation.
- `uninstall.php` — attempts to disconnect the remote SaaS site identity, then removes plugin-local credentials and settings. If the WordPress host is offline during uninstall, the customer can disconnect the stale site from the SaaS customer portal.

The plugin requires WordPress 6.2+, PHP 7.4+, and outbound HTTPS. WooCommerce is optional; when active, its version is registered as site metadata.

## Database ownership — agreed architecture

The SaaS operational tables live inside the **same existing Hostinger MySQL database used by the WordPress installation**. Do not provision a separate Hostinger database. The backend's `HOSTINGER_DATABASE_URL` must point to that existing WordPress database. WordPress core tables and SaaS operational tables coexist in it.

- **Existing Hostinger WordPress MySQL database:** WordPress core tables plus SaaS operational tables for customer accounts/sessions, website inventory, scan queue/results, WordPress installation registry, billing mirrors, admin records, branding and report metadata.
- **Existing Supabase PostgreSQL database:** canonical licensing and audit-engine records. It remains a separate database and is not replaced or recreated.
- Hostinger private file storage holds private report/logo bytes; metadata remains in the existing Hostinger WordPress MySQL database.

The SaaS operational schema is defined by `migrations/hostinger_operational_schema.sql` and applicable Hostinger/MySQL forward migrations. These are SaaS backend schema migrations to the existing WordPress MySQL database; they are not plugin-activation migrations. Apply them only through the reviewed release procedure after backing up and inspecting that database. Do not create a second database, and do not import PostgreSQL migrations into MySQL.

The customer plugin uses WordPress APIs and its existing `$wpdb` connection for WordPress integration. It must not connect directly to SaaS operational tables or Supabase. Any plugin-owned tables are distinct from SaaS operational tables and require an explicitly defined plugin schema before implementation.

The current plugin does not own custom tables. No separate database is created for plugin data. No manual SQL migration is needed for the current plugin activation. If plugin-owned tables are introduced in a future release, define their schema explicitly and use WordPress's `dbDelta()` upgrade procedure; never use that mechanism to create or upgrade the SaaS operational schema. The backend migration `migrations/20261031_wordpress_sites.sql` creates the SaaS-side WordPress installation registry in Supabase PostgreSQL; it is not a migration for the customer's WordPress database.

## Customer setup

The SaaS deployment exposes a public customer-facing setup guide at `/wordpress-plugin-guide` and a WordPress-installable ZIP at `/wordpress-plugin.zip`. The ZIP has the expected `ecommerce-audit-agent/` root directory for the WordPress plugin uploader. The customer portal links directly to both resources.

1. Complete a SaaS checkout and receive the provisioned license key.
2. Download the plugin ZIP from `/wordpress-plugin.zip` or use the download link in the customer portal.
3. In WordPress, open Plugins → Add New → Upload Plugin, upload the ZIP, install it, and activate it.
4. Activate the plugin. Activation stores plugin settings through the WordPress Options API; the current plugin does not create custom database tables. SaaS operational tables are provisioned separately by the reviewed backend migration procedure described above, not by plugin activation.
5. Open **Ecommerce Audit** in the WordPress administrator menu.
6. Enter the license key and keep the API base URL on HTTPS. The hosted service URL is prefilled.
7. Save and connect. The plugin registers the WordPress installation against the authenticated license.
8. Use the dashboard to view plan/quota and billing state, run a comprehensive audit, and download saved reports. The customer portal also lists linked WordPress sites and lets the account owner disconnect an installation.

The plugin encrypts the saved license credential at rest with AES-256-GCM using a key derived from the WordPress authentication salt, and decrypts it only when making a server-side API request. The license key is sent server-to-server in the `X-License-Key` header. It is never rendered into the admin HTML, public page markup, browser JavaScript, shortcode output, or report URLs. Rotating WordPress salts requires the administrator to enter the license key again. A site connection is scoped to the exact license that authenticated the request. The SaaS backend derives the billing customer email from the verified Paddle provisioning event for that license; the plugin does not let a site submit an arbitrary customer identity.

## SaaS API

All integration endpoints require the existing license or API-key authentication:

- `POST /api/v1/integrations/wordpress/sites/register` — creates or refreshes the site identity. Payload includes the HTTPS site URL, WordPress administrator email, WordPress/WooCommerce versions, and plugin version.
- `GET /api/v1/integrations/wordpress/sites/status?site_id=...` — returns the registered site's connection and current license entitlement metadata. It supports expired entitlements for status visibility while keeping audit access blocked by the regular audit authentication dependency.
- `POST /api/v1/integrations/wordpress/sites/disconnect` — disconnects the site without deleting the license, billing history, reports, or customer account.
- `GET /api/v1/account/usage` — returns the license-scoped monthly quota.
- `GET /api/v1/account/wordpress-sites` and `POST /api/v1/account/wordpress-sites/{site_id}/disconnect` — let signed-in customers inspect and revoke connected WordPress installations from the customer portal.
- `POST /api/v1/comprehensive-audit?domain=...` — executes the existing licensed audit and returns a PDF.
- `GET /api/v1/reports` and `GET /api/v1/reports/{id}/pdf` — list and download reports scoped to the authenticated license.
- `GET /api/v1/account/billing-history` and `POST /api/v1/account/billing-portal` — show license-scoped billing lifecycle information and open the Paddle customer portal.

WordPress identity-link challenges expire after 10 minutes, are single-use, and their expiry is rechecked after the canonical license and challenge locks are acquired (so lock waits cannot extend token validity); they are retained only through a seven-day post-expiry safety window; older expired challenge hashes are pruned when a customer requests a new link code. The API allows one active WordPress installation per customer license. Disconnect the existing site before connecting a replacement website. Re-registering the same hostname refreshes the existing connection. WordPress sends its registered site ID with audit and report requests; disconnected or mismatched site IDs are rejected, while normal customer-portal/API-key workflows continue to use their existing license-scoped authentication. Registration is serialized per license, and a unique license/hostname index prevents duplicate records. Reconnecting the same hostname reactivates its existing site record.

## Identity and subscription synchronization

Each WordPress site is associated with the authenticated SaaS `software_licenses.id`. The site record stores the verified checkout email derived from Paddle's payment provisioning event, plus the site administrator email as operational metadata. A verified customer email change updates the linked WordPress site identity in the same database transaction as the checkout identity change. License tier, active state, expiry and billing-period end remain SaaS-owned. Paddle webhook reconciliation updates the underlying license, and the WordPress status endpoint reflects the current entitlement on its next refresh.

Disconnecting a WordPress site does not cancel a Paddle subscription or delete the license. Subscription cancellation and billing changes remain provider-owned and are managed through the SaaS billing workflows.

## WordPress administrator experience

The plugin dashboard includes:

- Connection status and site identifier.
- License entitlement and plan/quota display.
- Subscription period, recent billing-attention indicators, and a secure Paddle customer-portal handoff.
- Store URL audit submission; the returned PDF is streamed directly to the authenticated administrator.
- Recent saved reports with authenticated proxy downloads.
- HTTPS API endpoint configuration for self-hosted SaaS deployments.
- Local admin display name and accent-color settings.
- Nonce-protected save, connect, disconnect, audit, and download actions restricted to `manage_options`.
- Twice-daily WordPress scheduled entitlement/status heartbeat, with status visible in the dashboard.

The WooCommerce version is detected automatically. The plugin does not modify WooCommerce checkout, customer orders, payment methods, or storefront output.

## Security and operational notes

- The plugin makes outbound requests only to a validated HTTPS API base URL, with TLS certificate verification and redirects disabled. The saved license credential is authenticated-encrypted at rest with AES-256-GCM.
- The backend authenticates every registration, status, disconnect, audit, usage, and report request. Plugin audit and report calls also carry `X-WordPress-Site-ID`; the backend checks that the site belongs to the authenticated license and remains active before permitting audit or report access.
- Customer report downloads are proxied through the authenticated WordPress administrator action. PDFs are not written to public WordPress uploads.
- Site registration and disconnect operations do not reveal license secrets or customer billing-provider credentials.
- No production migration, customer installation, provider transaction, merge, or deployment is performed by a source change alone.
