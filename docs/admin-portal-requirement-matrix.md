# Admin Portal Requirement Matrix

| Area | Requirement / source | Existing implementation | Status | Verification |
|---|---|---|---|---|
| Admin authentication | Operator key stays in memory; wrong/missing keys fail closed | `admin_portal.html` sends `X-Admin-Key`; API enforces configured key | Source present / not browser-verified | Auth API tests; secret configuration and browser acceptance pending |
| Client directory | Search, status/tier filters, pagination, verified checkout email | Bounded overview API and paginated portal table | Source present / not browser-verified | Directory race/scalability tests; browser acceptance pending |
| Client detail | License/account history, API keys, sessions, WordPress links, billing and internal notes | Detail panels with independent bounded pagination and controls | Source present / not browser-verified | Redaction/pagination tests; staging authorization pending |
| Lifecycle controls | Suspend/reactivate/revoke sessions with exact-email confirmation and operator reason | Account-level APIs, confirmations and action logging | Source present / staging acceptance pending | Lifecycle tests; multi-license staging verification pending |
| Packages | Create/update/deactivate plans and price mappings | Package editor and server-side validation | Source present / not browser-verified | Package/uniqueness tests; Paddle sandbox acceptance pending |
| Billing operations | Payment events, reconciliation, mirror queue diagnostics/retry | Billing operations APIs and paginated console | Source present / provider verification pending | Billing mirror tests; Paddle sandbox and staging acceptance pending |
| Scan operations | Queue metrics, paginated jobs, retry/cancel and failure visibility | Scan job and scan queue panels | Source present / not browser-verified | Scan API/session guard tests; controlled worker acceptance pending |
| Agency operations | Tenant search, workspace/team detail, suspend/reactivate | Agency directory and paginated detail panels | Source present / not browser-verified | Agency inventory/detail tests; tenant isolation acceptance pending |
| Runtime diagnostics | Readiness, outboxes, stale reservations, retention policy | Operational dashboard and retry controls | Source present / staging acceptance pending | Operations/sync tests; configured staging required |
| Session and privacy handling | Disconnect clears sensitive data and invalidates in-flight requests | Session generation guards and `clearAdminData()` | Partial; disconnect empty-state colspan corrected | Focused source test and browser verification pending |
| Accessible feedback | Loading/empty/error/success states, keyboard use and responsive layout | Status regions and labeled controls | Partial / browser verification pending | Manual/browser acceptance required |
