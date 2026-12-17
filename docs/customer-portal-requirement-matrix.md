# Customer Portal Requirement Matrix

| Area | Requirement / source | Existing implementation | Status | Verification |
|---|---|---|---|---|
| Credential connection | License/API-key authentication and passwordless sign-in | Key/OTP controls and race guards in `customer_portal.html`; account API routes | Source present / not browser-verified | Source and focused session-race tests |
| Account disconnect | Clear account data and credential state | Explicit disconnect and account-view reset | Source present / not browser-verified | Source regression coverage |
| Profile | Load and update account profile | Profile endpoints and portal controls | Source present / not browser-verified | Source review; runtime pending |
| Email change | Request and verify proposed-address code | Challenge UI/API flow | Source present / not browser-verified | Mocked API tests and browser pending |
| API keys | List/create/revoke, one-time secret handling | Portal controls and account-key APIs | Source present / not browser-verified | Focused source tests; database race acceptance pending |
| Usage/quota | Monthly allowance, reservations, remaining quota | Usage loader, meter and usage-history rendering | Source present / not browser-verified | Source assertions; database/runtime pending |
| Audit access entitlement | Disable audit/bulk controls when reports and usage access are unavailable | Usage loader returns the server response and audit/bulk controls follow its authoritative `entitlement_state`; access remains scoped across account clear and async submits | Implemented; browser verification pending | Source regressions in account-session and usage-history tests |
| Bulk scans | Validate up to 1,000 URLs, batch size and idempotency | Bulk submission/history/cancel/detail controls | Source present / not browser-verified | Source/pagination tests; local DB blocked |
| Saved reports | Paginated report history, evidence, coverage and download | Report loaders/actions are account-session scoped; filtered no-results state is distinct from an account with no reports | Source present / not browser-verified | Customer report empty-state and account-switch regressions; browser/storage acceptance pending |
| Billing | Plans, checkout, billing history and customer portal | Paddle client and portal/session routes | Source present / provider verification pending | Sandbox approval required |
| WordPress | Inventory, health, register/link, status and disconnect | Portal controls and WordPress APIs | Source present / not browser-verified | Plugin/runtime acceptance pending |
| Agency | Entitled usage, workspaces, client and team management | Portal panels and role/workspace APIs | Source present / not browser-verified | Source tests; staging role/isolation acceptance pending |
| White-label | Entitlement-gated brand/logo settings | Brand controls and branding APIs | Source present / not browser-verified | Source tests; private logo runtime pending |
| Device sessions | List, revoke other sessions and logout | Passwordless session controls | Source present / not browser-verified | API/source tests; browser acceptance pending |
| Loading/error/empty states | Loading, empty, validation, success, retry and stale-response protection | Existing status areas and session generation guards | Partial / browser verification pending | Node syntax check passed; browser suite unavailable |
| Responsive/accessibility | Mobile layout and keyboard/focus/labels | Static CSS/semantic controls | Source present / not browser-verified | Manual/browser test required |
