# Hostinger Shared Hosting storage bridge

This package is uploaded manually to the same domain as the WordPress marketing
site. Copy the contents of `hostinger-storage/eaa-storage/` to:

```text
public_html/eaa-storage/
```

The Python API remains on its existing runtime. It calls
`https://YOUR-WORDPRESS-DOMAIN/eaa-storage/api/index.php` over HTTPS.

The PHP storage bridge requires **PHP 8.0 or later** (`match` expressions and
`str_contains()` are used by the endpoint). This is separate from the marketing
theme's PHP 7.4 compatibility declaration; the bridge and theme have different
runtime requirements.

## Folder layout

```text
public_html/eaa-storage/
├── .htaccess
├── config.php                 # create manually; never commit
├── config.example.php
├── api/
│   └── index.php
└── private/
    ├── .htaccess
    ├── reports/               # private PDF objects
    ├── logos/                 # private PNG/JPEG/WebP objects
    ├── scan-evidence/         # private, bounded bulk-scan JPEG evidence
    ├── nonce-cache.json       # replay protection state
    └── nonce-cache.lock
```

The `private/` directory is intentionally inside the deployed folder only
because the user selected that layout. Apache access is denied by both the
parent and child `.htaccess` files. The PHP endpoint also serves only
allow-listed opaque keys. Do not remove these rules.

## Hostinger setup

1. Upload the package to `public_html/eaa-storage/`.
2. Copy `config.example.php` to `config.php`.
3. Replace the placeholder with a cryptographically random secret of at least
   32 bytes. Use the exact same secret in the API environment variable.
4. Confirm the domain has a valid HTTPS certificate.
5. Configure the FastAPI runtime:

```env
HOSTINGER_STORAGE_BASE_URL=https://YOUR-WORDPRESS-DOMAIN/eaa-storage/api/index.php
HOSTINGER_STORAGE_HMAC_SECRET=THE_SAME_RANDOM_SECRET
REPORT_RETENTION_DAYS=7
```

Do not put the secret in WordPress settings, a public page, or a committed file.

## Security model

- Every bridge operation is a POST signed with HMAC-SHA256.
- The Python client refuses HTTP redirects so signed headers and upload bodies are never forwarded to a redirect target.
- Storage responses are read with operation-specific size limits, including when the server omits `Content-Length`.
- If an upload times out after the bridge may have stored the object, the client attempts an idempotent signed delete to avoid orphaned files.
- Timestamp validation and a locked nonce cache reject stale/replayed requests.
- Report and logo storage keys are random 256-bit identifiers. Bulk-scan
  evidence keys are deterministic hashes of the owning scan, attempt, sanitized
  page URL, and image checksum. All keys are constrained to fixed patterns and
  sent in signed headers rather than URL paths.
- Directory listing and direct access to `private/` are denied.
- Uploads are bounded and checked against their expected MIME type and file
  signature. SVG is deliberately not accepted.
- Download and delete operations require a fresh valid signature.
- Customer logo previews are streamed through the authenticated FastAPI account
  endpoint; storage keys and Hostinger file URLs are never sent to the browser.
- Bulk-scan JPEGs are uploaded only after an owner-scoped Hostinger MySQL
  evidence row is committed. Customer and agency clients retrieve them through
  authenticated, tenant/workspace-scoped FastAPI routes; the PHP bridge is not a
  browser-facing file URL. PDFs are generated on demand from the authorized
  result and its checksum-verified stored images, and are not persisted as
  duplicate bulk-scan artifacts.
- Evidence expires using the same owner-managed `report_retention_days` setting
  as private reports (environment fallback `REPORT_RETENTION_DAYS`, default
  seven days). The daily `/api/v1/internal/report-retention/cleanup` job removes
  expired objects, retries failed deletion, and removes unassociated uploads
  after a one-hour recovery window.
- The API never accepts a caller-supplied filesystem path.

URL encoding is not treated as an authorization control. No permanent public
file URL is generated.

## Verification before enabling

After upload, verify all of the following on the actual Hostinger plan:

- `/eaa-storage/private/reports/` returns 403 or 404.
- `/eaa-storage/private/logos/` returns 403 or 404.
- `/eaa-storage/private/scan-evidence/` returns 403 or 404.
- `/eaa-storage/config.php` returns 403 or 404.
- The API endpoint without signed headers returns 401.
- A signed upload, download, and delete round-trip returns the expected hash
  and byte count.
- Replaying the same signed request returns 401.
- A wrong signature, expired timestamp, path traversal key, unsupported MIME,
  and oversized file are rejected.

This repository package does not deploy itself. Do not enable the application
storage integration until the bridge is uploaded and these checks pass.

## PostgreSQL report migration and retention

The FastAPI code uses the Hostinger bridge for new report PDFs when both
`HOSTINGER_STORAGE_BASE_URL` and `HOSTINGER_STORAGE_HMAC_SECRET` are set.
Until those variables are configured, it retains the legacy PostgreSQL binary
path for backwards-compatible development. Do not consider storage migration
complete while that fallback is active in production.

Before migrating existing reports:

1. Back up Supabase PostgreSQL.
2. Upload the PHP bridge and complete the direct-access, HMAC, replay, and
   upload/download/delete checks above.
3. Apply `migrations/20261121_hostinger_report_storage.sql` to Supabase PostgreSQL.
4. Check the Hostinger MySQL schema before applying the optional branding upgrade:
   - If the database was created from `migrations/hostinger_operational_schema.sql`,
     **skip** `migrations/20261121_hostinger_branding_storage.mysql.sql`. The
     fresh baseline already includes all four logo-storage columns, and this
     incremental migration uses an unguarded `ALTER TABLE ... ADD COLUMN`.
   - If this is an older operational database, back it up and inspect
     `information_schema.columns` for `customer_branding.logo_storage_key`,
     `logo_sha256`, `logo_mime_type`, and `logo_byte_size`. Apply the
     incremental migration only when all four columns are absent and its
     prerequisites match. If the schema is partially upgraded, reconcile it
     manually rather than replaying the full migration.
5. Set `HOSTINGER_STORAGE_BASE_URL`, `HOSTINGER_STORAGE_HMAC_SECRET`,
   `REPORT_RETENTION_DAYS=7`, and a strong `CRON_SECRET` in the FastAPI
   runtime.
6. Run the verified migration from the repository root:

```bash
# Read-only eligibility preview; this is the default.
python scripts/migrate_report_pdfs_to_hostinger.py --batch-size 10

# Only after reviewing the preview and approving the migration:
python scripts/migrate_report_pdfs_to_hostinger.py --batch-size 10 --apply
```

Both preview and apply require `HOSTINGER_DATABASE_URL` plus the PostgreSQL
connection so the authoritative `report_retention_days` value can be read from
Hostinger MySQL (falling back to `REPORT_RETENTION_DAYS`, default 7, only when
no owner-managed setting exists). The read-only preview does not require storage
credentials; the `--apply` pass also requires the Hostinger storage bridge URL
and HMAC secret.
It downloads each uploaded object and verifies its SHA-256 and exact bytes
before setting the PostgreSQL `pdf_bytes` field to NULL. On a failed
batch it rolls back the database transaction and attempts to remove uploaded
objects. Review the final database counts and Hostinger storage before enabling
scheduled cleanup.

The daily Vercel Cron calls
`/api/v1/internal/report-retention/cleanup` at 02:15 UTC. Configure
`CRON_SECRET` in the deployment environment; the endpoint rejects requests
without the matching Bearer token. If the FastAPI runtime is not Vercel, set up
an equivalent daily HTTPS scheduler with the same Authorization header.

The report cleanup job deletes expired PDFs from either Hostinger storage
or the legacy PostgreSQL binary column, and also expires private bulk-scan
screenshots and detached-logo objects. The migration script only uploads
unexpired legacy PDFs and verifies each remote object before clearing its
PostgreSQL binary; already-expired PDFs are left for the retention cleanup job.

Customer logos use the separate `logos/` storage folder and are not subject to
report retention. The customer portal uploads PNG, JPEG, or WebP files through
the authenticated API; logo reads are proxied through the same customer
authorization check. Replacing or removing a logo deletes its prior private
object where possible.

The configured retention period is assigned to each newly generated
report or bulk-scan screenshot when its `expires_at` value is created. Changing the owner-managed
retention setting affects new reports only; existing reports keep their
previously assigned expiry dates. Once a PDF has actually been deleted,
increasing retention cannot restore it. The dashboard retains report history
and shows each report's stored expiry date and remaining days.
