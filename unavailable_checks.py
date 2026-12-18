"""Explicitly record high-value audit checks that this deployment does not perform.

These records prevent a public HTML crawl from being mistaken for rendered-browser,
owner-authorized, or external-dataset verification. They are check outcomes, not findings.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from audit_checks import CheckOutcome


UNAVAILABLE_CHECKS: tuple[tuple[str, str, str], ...] = (
    (
        "broken_external_links.sampled_urls",
        "broken_external_links",
        "External destination health was not assessed because no eligible HTML page was available for the bounded external-link sample.",
    ),
    (
        "content.visible_text_volume",
        "content_quality",
        "Visible-text volume was not assessed because no bounded HTML page completed successfully.",
    ),
    (
        "content.exact_duplicate_copy",
        "content_quality",
        "Exact visible-text duplication was not assessed because no bounded HTML page completed successfully.",
    ),
    (
        "content.near_duplicate_copy",
        "content_quality",
        "Near-duplicate comparison was not performed because no eligible HTML page with the minimum visible-text sample was fetched.",
    ),
    (
        "content.subjective_writing_quality",
        "content_quality",
        "Editorial accuracy, usefulness, originality, expertise, tone, and search-intent fit require human review; no subjective writing-quality pass is inferred from automated text volume or duplication signals.",
    ),
    (
        "content.rendered_visible_text_volume",
        "content_quality",
        "Visible text after CSS visibility rules and JavaScript hydration was not measured as a content-quality denominator; source HTML text volume is not a substitute for rendered content.",
    ),
    (
        "crawl.javascript_rendered_dom",
        "crawlability",
        "A controlled browser did not complete a rendered DOM inspection for this run.",
    ),
    (
        "crawl.javascript_internal_pages",
        "crawlability",
        "A controlled browser did not discover and render a bounded sample of JavaScript-exposed same-site internal pages for this run.",
    ),
    (
        "seo.javascript_rendered_metadata",
        "technical_seo",
        "A controlled browser did not inspect hydrated title, description, canonical, robots, heading, and Product JSON-LD signals for this run.",
    ),
    (
        "mobile_ux.rendered_orientation",
        "mobile_ux",
        "A controlled browser did not compare rendered horizontal overflow in portrait and landscape viewports for this run.",
    ),
    (
        "mobile_ux.rendered_viewport_matrix",
        "mobile_ux",
        "A controlled browser did not complete the agreed rendered viewport matrix for this run.",
    ),
    (
        "performance.field_lcp_url",
        "performance",
        "No URL-level PageSpeed/Chrome UX Report LCP field outcome was available because the PageSpeed field-data response was unavailable or did not contain this metric.",
    ),
    (
        "performance.field_lcp_origin",
        "performance",
        "No origin-level PageSpeed/Chrome UX Report LCP field outcome was available because the PageSpeed field-data response was unavailable or did not contain this metric.",
    ),
    (
        "performance.field_cls_url",
        "performance",
        "No URL-level PageSpeed/Chrome UX Report CLS field outcome was available because the PageSpeed field-data response was unavailable or did not contain this metric.",
    ),
    (
        "performance.field_cls_origin",
        "performance",
        "No origin-level PageSpeed/Chrome UX Report CLS field outcome was available because the PageSpeed field-data response was unavailable or did not contain this metric.",
    ),
    (
        "performance.field_inp_url",
        "performance",
        "No URL-level PageSpeed/Chrome UX Report INP field outcome was available because the PageSpeed field-data response was unavailable or did not contain this metric.",
    ),
    (
        "performance.field_inp_origin",
        "performance",
        "No origin-level PageSpeed/Chrome UX Report INP field outcome was available because the PageSpeed field-data response was unavailable or did not contain this metric.",
    ),
    (
        "performance.browser_lab_vitals",
        "performance",
        "A controlled browser did not collect short-run LCP, CLS session-window, and Long Tasks observations for this run.",
    ),
    (
        "performance.browser_inp_interaction",
        "performance",
        "No synthetic or owner-authorized browser interactions were performed, so lab INP was not measured.",
    ),
    (
        "performance.browser_navigation_timing",
        "performance",
        "A controlled browser did not collect Navigation Timing and Resource Timing diagnostics for this run.",
    ),
    (
        "performance.browser_console_errors",
        "performance",
        "Browser console errors and uncaught page exceptions were not collected for this run.",
    ),
    (
        "performance.browser_network_failures",
        "performance",
        "Rendered-page network failures were not collected for this run.",
    ),
    (
        "accessibility.rendered_images_alt",
        "accessibility",
        "A controlled browser did not inspect image alt-attribute presence in the rendered DOM for this run.",
    ),
    (
        "accessibility.rendered_text_contrast",
        "accessibility",
        "A controlled browser did not measure conservative foreground/background contrast pairs for visible text in this run.",
    ),
    (
        "accessibility.rendered_controls_name",
        "accessibility",
        "A controlled browser did not inspect rendered interactive-control naming heuristics for this run.",
    ),
    (
        "accessibility.rendered_document_language",
        "accessibility",
        "A controlled browser did not inspect the hydrated document language attribute for this run.",
    ),
    (
        "accessibility.rendered_main_landmark",
        "accessibility",
        "A controlled browser did not inspect visible native main/role=main landmarks in the hydrated document for this run.",
    ),
    (
        "accessibility.rendered_duplicate_ids",
        "accessibility",
        "A controlled browser did not inspect duplicate IDs in the hydrated document for this run.",
    ),
    (
        "accessibility.rendered_aria_references",
        "accessibility",
        "A controlled browser did not inspect whether hydrated ARIA ID references resolve to unique elements for this run.",
    ),
    (
        "accessibility.rendered_aria_hidden_focusables",
        "accessibility",
        "A controlled browser did not inspect visible focusable elements inside aria-hidden content in the hydrated document for this run.",
    ),
    (
        "ecommerce.product_page_rendered_signals",
        "ecommerce",
        "A controlled browser did not inspect rendered product-page identity, price, and purchase-control signals for this run.",
    ),
    (
        "accessibility.keyboard_focus_order",
        "accessibility",
        "A controlled browser did not inspect rendered interactive-control tabindex patterns for this run.",
    ),
    (
        "accessibility.link_text_descriptive",
        "accessibility",
        "Generic link-text review was not performed because no eligible static HTML page was fetched in this run.",
    ),
    (
        "accessibility.manual_wcag_review",
        "accessibility",
        "Manual WCAG review is not performed by this public automated scan. Reviewer checklist: keyboard-only operation and visible focus; screen-reader names, roles, states and announcements; 200%/400% zoom and 320 CSS-pixel reflow; text/non-text contrast and non-color cues; target size and spacing; form labels, error identification and recovery; media captions/transcripts; and consistent navigation. Record the affected page, browser/assistive technology, and pass/issue/not-assessed result for each item. This is not a conformance statement.",
    ),
    (
        "structured_data.rich_results_validator",
        "structured_data",
        "JSON-LD parsing and source-level property checks do not replace an external Schema.org or Google Rich Results validation run; no third-party validator was queried. Manually cross-check representative product URLs with Google's Rich Results Test and the Schema.org validator, then review applicable warnings without treating them as guaranteed rich-result eligibility.",
    ),
    (
        "international_seo.hreflang_reciprocal",
        "international_seo",
        "Reciprocal hreflang links, locale targeting, and language suitability across every alternate destination were not verified across the full localized page set. Manually compare each alternate URL's language/region code and verify that every localized page links back to the same alternate set.",
    ),
    (
        "indexing.google_search_console",
        "indexing",
        "No owner-authorized Google Search Console connection or export is available in this audit request; public crawl signals do not establish exact Google index status. An owner can provide a dated Search Console Page indexing, sitemap, URL Inspection, and Performance export for a separate evidence-backed review.",
    ),
    (
        "backlink_competitor.external_dataset",
        "backlink_competitor",
        "No backlink or competitor dataset/API result is supplied to this run, so external link metrics and competitor rankings are not assessed. A separate review requires an owner-provided or authorized provider export with source, collection date, coverage, and plan limits recorded.",
    ),
    (
        "ecommerce.product_variant_interaction",
        "ecommerce",
        "Interactive size, color, and other product-variant selections were not changed; selected-variant price, availability, image, SKU, and URL updates require manual or owner-authorized browser review.",
    ),
    (
        "ecommerce.catalog_filter_pagination_interaction",
        "ecommerce",
        "Interactive category filters, pagination, and load-more behavior were not exercised; the public scan only inventories bounded source links and parameter patterns.",
    ),
    (
        "mobile_ux.rendered_touch_targets",
        "mobile_ux",
        "A controlled browser did not inspect rendered interactive-target dimensions against the 24 CSS-pixel heuristic for this run.",
    ),
    (
        "mobile_ux.manual_device_review",
        "mobile_ux",
        "Manual device review is not performed. Reviewer checklist: representative 320, 360, 375, 390, 414 CSS-pixel, tablet, and desktop widths; portrait and landscape; 200%/400% zoom and reflow; sticky header/footer obstruction; responsive navigation; readable text; visible focus; and touch-target dimensions/spacing, including the WCAG 2.2 24-by-24 CSS-pixel criterion and its exceptions. Record viewport, browser/device, affected URL, and outcome for each item.",
    ),
    (
        "conversion.homepage_static_signals",
        "conversion_paid_traffic",
        "Static homepage conversion-path signals were not assessed because the conversion checker did not return an eligible public HTML page.",
    ),
    (
        "conversion.campaign_attribution",
        "conversion_paid_traffic",
        "Campaign spend, clicks, CPC, CPA, ROAS, attributed orders, and live conversion-event delivery were not supplied or queried; no campaign-efficiency or revenue-loss conclusion is inferred.",
    ),
    (
        "conversion.checkout_authorized_test",
        "conversion_paid_traffic",
        "No owner-authorized checkout test environment is used; this audit does not submit orders, payments, emails, or customer data. In an approved sandbox, manually review product/variant selection, cart updates, shipping/tax totals, validation errors, payment-provider handoff, confirmation state, and analytics events without using real customer data or placing a live order.",
    ),
    (
        "pixel_analytics.vendor_tag_signatures",
        "pixel_analytics",
        "Known analytics and advertising vendor signatures were not inspected because the public homepage conversion checker did not return eligible HTML.",
    ),
    (
        "pixel_analytics.consent_event_verification",
        "pixel_analytics",
        "Detected tags do not prove event firing or attribution. Manual consent checklist: capture a clean first visit; inspect requests/storage before a choice; select reject-all, accept-all, and custom preferences separately; confirm optional tags and cookies follow the recorded choice; retest after reload and withdrawal. Authenticated event flows and jurisdiction-specific legal compliance are not verified by this public scan.",
    ),
    (
        "security_dependency.target_cdn_advisories",
        "security_dependency",
        "The bounded target-side versioned CDN dependency advisory check was not run because no eligible public homepage HTML response was available.",
    ),
    (
        "security_dependency.full_inventory",
        "security_dependency",
        "The advisory lookup is limited to explicitly versioned frontend CDN script URLs in the initial HTML. Server-side packages, package manifests/lockfiles, bundled or self-hosted assets, CSS imports, and runtime-loaded dependencies are not inventoried; a full software-composition analysis remains necessary.",
    ),
    (
        "security_dependency.subresource_integrity",
        "security_dependency",
        "Cross-origin script and stylesheet Subresource Integrity metadata was not inspected because the homepage HTML was unavailable.",
    ),
    (
        "security.sensitive_get_forms",
        "security_baseline",
        "Sensitive GET-form source inspection was not performed because no eligible static HTML page was fetched.",
    ),
    (
        "indexability.canonical",
        "indexability",
        "Canonical declaration and conflict checks were not performed because no eligible static HTML page was fetched.",
    ),
    (
        "document.basics_metadata_landmarks",
        "technical_seo",
        "Document metadata, language, encoding and semantic-landmark checks were not performed because no eligible static HTML page was fetched.",
    ),
    (
        "international_seo.hreflang",
        "international_seo",
        "Page-level hreflang declarations were not inspected because no eligible static HTML page was fetched.",
    ),
    (
        "technical_seo.meta_refresh",
        "technical_seo",
        "Meta-refresh redirect declarations were not inspected because no eligible static HTML page was fetched.",
    ),
    (
        "performance.static_resource_signals",
        "performance",
        "Static resource-loading and render-blocking patterns were not inspected because no eligible static HTML page was fetched.",
    ),
    (
        "accessibility.static_html_signals",
        "accessibility",
        "Static HTML accessibility signals were not inspected because no eligible HTML page was fetched.",
    ),
    (
        "aria.accessible_names_and_relationships",
        "aria",
        "Static accessible-name, label-reference, ID-uniqueness and ARIA relationship checks were not performed because no eligible HTML page was fetched.",
    ),
    (
        "trust.visible_signal_inventory",
        "trust",
        "Visible trust-signal inventory was not performed because no eligible static HTML page was fetched.",
    ),
    (
        "pixel_analytics.source_tag_and_consent_signals",
        "pixel_analytics",
        "Analytics/pixel tag and consent-interface source signals were not inspected because no eligible static HTML page was fetched.",
    ),
    (
        "security.headers_and_forms",
        "security",
        "Per-page HTTP security-header and sensitive GET-form source review was not performed because no eligible HTML page was fetched.",
    ),
    (
        "mobile_ux.viewport_declaration",
        "mobile_ux",
        "Per-page mobile viewport source review was not performed because no eligible HTML page was fetched.",
    ),
    (
        "performance.static_signals",
        "performance",
        "Per-page static performance signal review was not performed because no eligible HTML page was fetched.",
    ),
    (
        "accessibility.static_signals",
        "accessibility",
        "Per-page static accessibility signal review was not performed because no eligible HTML page was fetched.",
    ),
    (
        "mobile_ux.viewport",
        "mobile_ux",
        "Aggregate per-page mobile viewport review was not completed because no eligible HTML page was fetched.",
    ),
    (
        "ecommerce_catalog.navigation",
        "ecommerce_catalog",
        "Per-page product and catalog navigation source signals were not inspected because no eligible HTML page was fetched.",
    ),
    (
        "aria_alt_text.images",
        "aria_alt_text",
        "Per-page image alternative-text source review was not performed because no eligible HTML page was fetched.",
    ),
    (
        "trust.signals",
        "trust",
        "Per-page visible trust-signal review was not performed because no eligible HTML page was fetched.",
    ),
    (
        "pixel_analytics.consent_signals",
        "pixel_analytics",
        "Per-page tracking and consent source-signal review was not performed because no eligible HTML page was fetched.",
    ),
    (
        "html.document_language",
        "accessibility",
        "The root HTML language declaration was not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "html.title_present",
        "on_page_seo",
        "Homepage title presence was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.title_count",
        "on_page_seo",
        "Homepage title-element count was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.meta_description_present",
        "on_page_seo",
        "Homepage meta-description presence was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.meta_description_count",
        "on_page_seo",
        "Homepage meta-description element count was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.meta_description_content",
        "on_page_seo",
        "Homepage meta-description content was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.h1_present",
        "on_page_seo",
        "Homepage H1 presence was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.h1_count",
        "on_page_seo",
        "Homepage H1 count was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.viewport_present",
        "mobile_ux",
        "Homepage viewport presence was not assessed because no eligible HTML response was available.",
    ),
    (
        "mobile.viewport_configuration",
        "mobile_ux",
        "Homepage viewport width and initial-scale configuration was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.main_landmark_present",
        "accessibility",
        "Homepage main-landmark presence was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.charset_declared",
        "technical_seo",
        "Homepage HTTP and HTML character-encoding declarations were not assessed because no eligible HTML response was available.",
    ),
    (
        "html.images_alt_attribute",
        "aria_alt_text",
        "Homepage image alt-attribute presence was not assessed because no eligible HTML response was available.",
    ),
    (
        "html.images_empty_alt_attribute",
        "aria_alt_text",
        "Homepage empty image alt attributes were not assessed because no eligible HTML response was available.",
    ),
    (
        "html.canonical_declaration",
        "technical_seo",
        "Homepage canonical declaration was not assessed because no eligible HTML response was available.",
    ),
    (
        "international_seo.hreflang_links",
        "international_seo",
        "Homepage HTML hreflang links were not assessed because no eligible HTML response was available.",
    ),
    (
        "html.meta_robots_noindex",
        "indexing_signals",
        "Homepage meta robots and X-Robots-Tag noindex signals were not assessed because no eligible HTML response/header set was available.",
    ),
    (
        "structured_data.jsonld_parseability",
        "structured_data",
        "Homepage JSON-LD parseability was not assessed because no eligible HTML response was available.",
    ),
    (
        "structured_data.product_name",
        "structured_data",
        "Product name properties were not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "structured_data.product_description",
        "structured_data",
        "Product description properties were not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "structured_data.product_image",
        "structured_data",
        "Product image properties were not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "structured_data.product_identifiers",
        "structured_data",
        "Product identifiers were not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "structured_data.product_offers",
        "structured_data",
        "Product offer objects were not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "structured_data.offer_price",
        "structured_data",
        "Offer price properties were not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "structured_data.offer_currency",
        "structured_data",
        "Offer currency properties were not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "structured_data.offer_availability",
        "structured_data",
        "Offer availability properties were not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "structured_data.aggregate_offer_price_range",
        "structured_data",
        "AggregateOffer price-range consistency was not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "structured_data.product_group_variants",
        "structured_data",
        "ProductGroup variant relationships were not assessed because no eligible homepage HTML response was available.",
    ),
    (
        "crawl.bounded_crawl",
        "crawlability",
        "The bounded same-origin crawl did not complete because no eligible public homepage HTML response was available.",
    ),
    (
        "llms_txt.basic_format",
        "llms_txt",
        "The optional same-origin llms.txt availability and basic-format check was not completed because the public homepage fetch did not reach the discovery phase.",
    ),
    (
        "robots_txt.discovery_rules",
        "robots_txt",
        "The same-origin robots.txt retrieval and directive review was not completed because the public homepage fetch did not reach the discovery phase.",
    ),
    (
        "security.exposure_path_probes",
        "security_exposure",
        "Bounded public exposure-path probes were not performed because no eligible public homepage response was available.",
    ),
    (
        "security.api_documentation_exposure",
        "security_api_documentation",
        "Public API documentation and schema exposure probes were not performed because no eligible public homepage response was available.",
    ),
    (
        "security.transport_tls_and_mixed_content",
        "security_transport",
        "TLS, HTTP-to-HTTPS redirect, and static mixed-content checks were not completed because no eligible public homepage response was available.",
    ),
    (
        "sitemap.discovered_url_status",
        "indexing",
        "Discovered sitemap URL response statuses were not checked because no eligible sitemap URL set was available.",
    ),
    (
        "broken_internal_links.sampled_internal_urls",
        "broken_internal_links",
        "Sampled same-origin internal URL response checks were not completed because no eligible HTML page set was available.",
    ),
    (
        "content_quality.duplicate_metadata",
        "content_quality",
        "Cross-page duplicate title and meta-description comparisons were not completed because no eligible HTML page set was available.",
    ),
    (
        "ecommerce_catalog.parameterized_internal_urls",
        "ecommerce_catalog",
        "Parameterized ecommerce navigation URL patterns were not inspected because no eligible HTML page set was available.",
    ),
    (
        "on_page_seo.metadata",
        "on_page_seo",
        "Per-page title and meta-description review was not performed because no eligible HTML page was fetched.",
    ),
    (
        "structured_data.product",
        "structured_data",
        "Product structured-data source review was not performed because no eligible product page was fetched.",
    ),
    (
        "structured_data.visible_price_consistency",
        "structured_data",
        "Visible product price and Product/Offer JSON-LD consistency were not compared because no eligible product detail page was fetched.",
    ),
    (
        "structured_data.visible_currency_consistency",
        "structured_data",
        "Visible product currency and Product/Offer JSON-LD consistency were not compared because no eligible product detail page was fetched.",
    ),
    (
        "structured_data.visible_availability_consistency",
        "structured_data",
        "Visible product availability and Product/Offer JSON-LD consistency were not compared because no eligible product detail page was fetched.",
    ),
    (
        "structured_data.visible_name_consistency",
        "structured_data",
        "Visible product name and Product JSON-LD consistency were not compared because no eligible product detail page was fetched.",
    ),
    (
        "structured_data.visible_sku_consistency",
        "structured_data",
        "Visible SKU and Product JSON-LD consistency were not compared because no eligible product detail page was fetched.",
    ),
    (
        "structured_data.visible_gtin_consistency",
        "structured_data",
        "Visible GTIN and Product JSON-LD consistency were not compared because no eligible product detail page was fetched.",
    ),
    (
        "structured_data.visible_brand_consistency",
        "structured_data",
        "Visible brand and Product JSON-LD consistency were not compared because no eligible product detail page was fetched.",
    ),
    (
        "structured_data.visible_mpn_consistency",
        "structured_data",
        "Visible MPN and Product JSON-LD consistency were not compared because no eligible product detail page was fetched.",
    ),
    (
        "structured_data.visible_condition_consistency",
        "structured_data",
        "Visible product condition and Offer JSON-LD consistency were not compared because no eligible product detail page was fetched.",
    ),
    (
        "security_headers.standard_headers",
        "security_headers",
        "Baseline browser-security response headers were not inspected because no eligible static HTML response was available.",
    ),
    (
        "security_headers.header_quality",
        "security_headers",
        "CSP/HSTS and other response-header quality signals were not inspected because no eligible static HTML response was available.",
    ),
    (
        "security_headers.cors_policy",
        "security_headers",
        "Observed CORS response policy was not inspected because no eligible static HTML response was available.",
    ),
    (
        "security_cookies.cookie_attributes",
        "security_cookies",
        "Set-Cookie attributes were not inspected because no eligible static HTML response was available.",
    ),
    (
        "security.authenticated_active_testing",
        "security_baseline",
        "Authenticated or active penetration testing is outside this passive public scan and requires separate explicit authorization, agreed scope, and safe rate limits. OWASP Top 10:2025 may be used as a risk-awareness taxonomy, not as proof that every category was tested or as a compliance certificate.",
    ),
    (
        "trust.badge_authenticity_review",
        "trust",
        "Visible trust marks can be detected, but their authenticity, business legitimacy, and legal sufficiency are not established by presence checks. Manually follow each badge to its issuing organization or verification record and compare payment, guarantee, review, returns, and support claims with the actual provider terms.",
    ),
)


def append_unavailable_check_outcomes(result: Any, *, browser_audit_completed: bool = False) -> int:
    """Append one honest not-assessed outcome per unsupported verification method."""
    existing = {
        str(getattr(item, "check_id", "") or "")
        for item in getattr(result, "check_outcomes", [])
    }
    now = datetime.now(timezone.utc).isoformat()
    added = 0
    browser_checks = {"seo.javascript_rendered_metadata", "crawl.javascript_rendered_dom", "crawl.javascript_internal_pages", "mobile_ux.rendered_viewport_matrix", "mobile_ux.rendered_orientation", "performance.browser_console_errors", "performance.browser_network_failures", "performance.browser_navigation_timing", "performance.browser_lab_vitals", "performance.browser_inp_interaction", "accessibility.rendered_images_alt", "accessibility.rendered_text_contrast", "accessibility.rendered_controls_name", "accessibility.rendered_document_language", "accessibility.rendered_main_landmark", "accessibility.rendered_duplicate_ids", "accessibility.rendered_aria_references", "accessibility.rendered_aria_hidden_focusables", "mobile_ux.rendered_touch_targets", "accessibility.keyboard_focus_order", "ecommerce.product_page_rendered_signals"}
    for check_id, category, evidence in UNAVAILABLE_CHECKS:
        if check_id in existing:
            continue
        if browser_audit_completed and check_id in browser_checks:
            evidence = (
                "The browser audit returned without an explicit outcome for this check; "
                "no pass is inferred. " + evidence
            )
        result.check_outcomes.append(CheckOutcome(
            check_id=check_id,
            category=category,
            page_url=result.target_url,
            outcome="not_assessed",
            observed_at_utc=now,
            method="audit capability/authorization boundary",
            evidence=evidence,
            evidence_ref=check_id,
        ))
        added += 1
    if added:
        result.limitations.append(
            "Some verification methods remain explicitly not assessed in this run. See the per-check outcome register for exact check IDs, evidence, and boundaries; unavailable methods may include page/content checks, rendered-browser details, manual WCAG/device review, owner-authorized Search Console or backlink data, sandbox checkout/consent verification, and active security testing."
        )
    return added
