"""PDF rendering for structured audit findings."""
from __future__ import annotations

from io import BytesIO
import base64
import re
from xml.sax.saxutils import escape
from urllib.parse import urlsplit, urlunsplit

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    HRFlowable,
    Flowable,
    KeepTogether,
    PageBreak,
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from reportlab.platypus.paragraph import Paragraph as ReportLabParagraph
from reportlab.platypus.tableofcontents import TableOfContents

from audit_checks import (
    AuditCheckResult, AuditFinding, MAX_RESPONSE_BYTES, MAX_REDIRECTS,
    REQUEST_TIMEOUT_SECONDS, USER_AGENT,
)
from crawl_checks import MAX_CRAWL_PAGES, MAX_LINKS_FROM_HOME, MAX_URLS_FROM_SITEMAP


def _format_check_outcome_summary(recorded_outcomes: list[object]) -> str:
    """Summarize only explicit per-page outcomes from ORM or serialized records."""
    normalized = []
    for item in recorded_outcomes:
        if isinstance(item, dict):
            normalized.append(item)
        else:
            normalized.append({
                "outcome": getattr(item, "outcome", None),
                "check_id": getattr(item, "check_id", None),
                "page_url": getattr(item, "page_url", None),
            })
    counts = {
        key: sum(1 for item in normalized if item.get("outcome") == key)
        for key in ("pass", "issue", "warning", "not_assessed", "error")
    }
    denominator = len(normalized)
    if not denominator:
        return "Unavailable for this specific check. No pass percentage is inferred without explicit outcome records."
    states = ", ".join(
        f"{key.replace('_', ' ')} {counts[key]} ({counts[key] / denominator * 100:.1f}%)"
        for key in ("pass", "issue", "warning", "not_assessed", "error")
    )
    return (
        f"Explicit tested-page denominator {denominator}; {states}. "
        "These sampled outcomes do not imply full-site coverage."
    )


def _format_check_outcome_summary_from_dicts(recorded_outcomes: list[dict[str, object]]) -> str:
    """Summarize serialized, URL-linked outcomes without inferring unrecorded checks."""
    counts = {
        key: sum(1 for outcome in recorded_outcomes if outcome.get("outcome") == key)
        for key in ("pass", "issue", "warning", "not_assessed", "error")
    }
    denominator = len(recorded_outcomes)
    if not denominator:
        return "Unavailable — no matching explicit outcome records."
    states = ", ".join(
        f"{key.replace('_', ' ')} {counts[key]} ({counts[key] / denominator * 100:.1f}%)"
        for key in ("pass", "issue", "warning", "not_assessed", "error")
    )
    return (
        f"Related explicit outcome records: denominator {denominator}; {states}. "
        "The denominator includes only linked records, not every page on the site."
    )


def _outcome_breakdown_table(recorded_outcomes: list[object], small_style: ParagraphStyle) -> Table | None:
    """Render a compact, denominator-explicit breakdown from real outcome records only."""
    states = ("pass", "issue", "warning", "not_assessed", "error")
    counts = {
        state: sum(
            1 for item in recorded_outcomes
            if (
                item.get("outcome") if isinstance(item, dict)
                else getattr(item, "outcome", None)
            ) == state
        )
        for state in states
    }
    denominator = sum(counts.values())
    if not denominator:
        return None
    header = ["Recorded outcome", "Count", "Share"]
    rows = [[_p(value, small_style) for value in header]]
    for state in states:
        count = counts[state]
        rows.append([
            _p(state.replace("_", " ").title(), small_style),
            _p(str(count), small_style),
            _p(f"{count / denominator * 100:.1f}%", small_style),
        ])
    table = Table(rows, colWidths=[76 * mm, 22 * mm, 28 * mm], repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF0F6")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D5DFEA")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    return table


def _p(value: object, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(value or "Not available")), style)


def _safe_public_url(url: str) -> str | None:
    """Normalize public HTTP(S) evidence URLs and omit credentials, queries and fragments."""
    try:
        parts = urlsplit(str(url or "").strip())
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port  # Access validates malformed and out-of-range ports.
        if scheme not in {"http", "https"} or not host or parts.username is not None or parts.password is not None:
            return None
        display_host = f"[{host.lower()}]" if ":" in host else host.lower()
        default_port = 443 if scheme == "https" else 80
        if port is not None and port != default_port:
            display_host = f"{display_host}:{port}"
        return urlunsplit((scheme, display_host, parts.path or "/", "", ""))
    except (ValueError, UnicodeError):
        return None


def _sanitize_report_text(value: object, limit: int = 4000) -> str:
    """Escape-safe, bounded report text with credential-like values and URL secrets removed."""
    text_value = str(value or "")[:limit]
    text_value = re.sub(
        r"(?i)(authorization|cookie|set-cookie|api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret)(\s*[:=]\s*)([^\s,;]+)",
        r"\1\2[REDACTED]",
        text_value,
    )
    text_value = re.sub(
        r"https?://[^\s\"'<>]+",
        lambda match: _safe_public_url(match.group(0).rstrip(".,;")) or "[URL OMITTED]",
        text_value,
        flags=re.IGNORECASE,
    )
    return text_value


def _link(url: str, style: ParagraphStyle) -> Paragraph:
    """Render a validated public HTTP(S) link without URL credentials or secret query data."""
    clean_url = _safe_public_url(url)
    if clean_url is None:
        return _p("Link omitted (unsupported, unsafe or malformed URL)", style)
    safe_href = escape(clean_url, {'"': "&quot;"})
    label = escape(clean_url)
    return Paragraph(f'<link href="{safe_href}" color="#1759a8">{label}</link>', style)


SECURITY_HEADER_LABELS = {
    "HSTS header",
    "Content Security Policy",
    "X-Content-Type-Options",
    "Referrer-Policy",
    "X-Frame-Options",
    "Permissions-Policy",
}


def calculate_security_assessment(findings: list[AuditFinding], limitations: list[str]) -> dict[str, object]:
    """Score only explicit, observable baseline controls; never label a site hack-proof."""
    passed = 0
    issues = 0
    unverified = 0
    header_findings = {
        finding.title: finding
        for finding in findings
        if finding.category == "security_headers" and finding.title in SECURITY_HEADER_LABELS
    }
    for label in SECURITY_HEADER_LABELS:
        finding = header_findings.get(label)
        if finding is None:
            unverified += 1
        elif finding.status == "verified" and "Response did not include" not in finding.evidence:
            passed += 1
        else:
            issues += 1

    probe_limit = next(
        (item for item in limitations if "Passive exposure probes checked only" in item),
        None,
    )
    exposure_findings = [
        finding for finding in findings if finding.category == "security_exposure"
    ]
    if probe_limit:
        import re
        match = re.search(r"checked only (\d+) common paths", probe_limit)
        checked_paths = int(match.group(1)) if match else 0
        issues += min(len(exposure_findings), checked_paths)
        unverified_match = next(
            (re.search(r"(\d+) of \d+ exposure probes could not be verified", item)
             for item in limitations
             if "exposure probes could not be verified" in item),
            None,
        )
        unverified_probes = int(unverified_match.group(1)) if unverified_match else 0
        inconclusive_match = next(
            (re.search(r"(\d+) of \d+ exposure probes returned successful responses without a recognizable sensitive-content signature", item)
             for item in limitations
             if "returned successful responses without a recognizable sensitive-content signature" in item),
            None,
        )
        inconclusive_probes = int(inconclusive_match.group(1)) if inconclusive_match else 0
        unverified_probes = min(
            unverified_probes + inconclusive_probes,
            max(0, checked_paths - len(exposure_findings)),
        )
        unverified += unverified_probes
        passed += max(0, checked_paths - len(exposure_findings) - unverified_probes)
    else:
        checked_paths = 0
        unverified += 14

    transport_titles = {
        "TLS certificate validity and expiry",
        "TLS certificate validation failed",
        "HTTP redirects to HTTPS",
        "HTTP does not redirect to HTTPS",
        "HTTP resources referenced by HTTPS page",
        "No static HTTP mixed-content references detected",
    }
    transport_findings = [
        finding for finding in findings
        if finding.category == "security_transport" and finding.title in transport_titles
    ]
    expected_transport_checks = 3
    seen_transport_titles = set()
    for finding in transport_findings:
        if finding.title in seen_transport_titles:
            continue
        seen_transport_titles.add(finding.title)
        if finding.status in {"manual_review_required", "not_tested", "insufficient_data"}:
            # A non-verified observation must never improve the score merely
            # because its severity field happens to be "info".
            unverified += 1
        elif finding.status == "verified" and finding.severity == "info":
            passed += 1
        else:
            issues += 1
    unverified += max(0, expected_transport_checks - len(seen_transport_titles))

    assessed = passed + issues + unverified
    # Unknown controls never count as passes; this is a conservative coverage score.
    # Do not display 0% when every check is unverified: that would confuse
    # "no evidence collected" with "all assessed controls failed".
    score = round(100 * passed / assessed) if (passed + issues) else None
    return {
        "score": score,
        "passed": passed,
        "issues": issues,
        "unverified": unverified,
        "assessed": assessed,
        "checked_exposure_paths": checked_paths,
    }


def _consolidate_findings(
    findings: list[AuditFinding],
    check_outcomes: list[object] | None = None,
) -> list[dict[str, object]]:
    """Merge repeated instances of the same actionable issue across inspected pages."""
    groups: dict[tuple[str, str, str, str, str, str, str, str], dict[str, object]] = {}
    for finding in findings:
        key = (
            finding.category, finding.title, finding.status, finding.severity,
            finding.explanation, finding.recommendation,
            finding.potential_benefit or "", finding.risk_if_unresolved or "",
        )
        if key not in groups:
            groups[key] = {
                "category": finding.category,
                "title": finding.title,
                "status": finding.status,
                "severity": finding.severity,
                "severity_rationale": finding.severity_rationale,
                "explanation": _sanitize_report_text(finding.explanation, limit=3000),
                "recommendation": _sanitize_report_text(finding.recommendation, limit=3000),
                "potential_benefit": (_sanitize_report_text(finding.potential_benefit, limit=1200) or None),
                "risk_if_unresolved": (_sanitize_report_text(finding.risk_if_unresolved, limit=1200) or None),
                "evidence": [],
                "affected_pages": [],
                "verification_steps": [],
                "source_urls": [],
                "instances": 0,
                "finding_ids": [],
                "observed_at_utc": [],
                "test_methods": [],
                "evidence_confidences": [],
                "standard_references": [],
                "estimated_effort": finding.estimated_effort,
                "effort_basis": finding.effort_basis,
                "dependencies": [],
            }
        item = groups[key]
        item["instances"] = int(item["instances"]) + 1
        finding_id = str(getattr(finding, "finding_id", "") or "").strip()
        if finding_id and finding_id not in item["finding_ids"]:
            item["finding_ids"].append(finding_id)
        evidence = _sanitize_report_text(finding.evidence, limit=4000).strip()
        if evidence and evidence not in item["evidence"]:
            item["evidence"].append(evidence)
        if finding.source_url:
            affected_url = _safe_public_url(finding.source_url)
            category_aliases = {
                "technical_seo": {"technical_seo", "on_page_seo"},
                "crawlability": {"crawl", "crawlability"},
                "crawl": {"crawl", "crawlability"},
                "ecommerce": {"ecommerce", "ecommerce_category", "ecommerce_catalog"},
                "trust": {"trust", "trust_inspector"},
                "security": {"security", "security_baseline", "security_headers", "security_cookies", "security_transport", "security_exposure", "security_api_documentation", "security_dependency"},
                "security_baseline": {"security", "security_baseline", "security_headers", "security_cookies", "security_transport", "security_exposure", "security_api_documentation", "security_dependency"},
                "content_quality": {"content_quality", "duplicate_content"},
            }
            accepted_categories = category_aliases.get(finding.category, {finding.category})
            matched_outcomes = []
            for outcome_record in check_outcomes or []:
                outcome_url = _safe_public_url(str(getattr(outcome_record, "page_url", "") or ""))
                if outcome_url != affected_url or getattr(outcome_record, "category", None) not in accepted_categories:
                    continue
                matched_outcomes.append({
                    "check_id": str(getattr(outcome_record, "check_id", "") or ""),
                    "outcome": str(getattr(outcome_record, "outcome", "not_assessed")),
                    "evidence": _sanitize_report_text(getattr(outcome_record, "evidence", ""), limit=500),
                })
            affected_record = {
                "url": affected_url,
                "observed_value": evidence[:600],
                "outcome": finding.status,
                "severity": finding.severity,
                "check_outcomes": matched_outcomes,
            }
            if affected_url and affected_record not in item["affected_pages"]:
                item["affected_pages"].append(affected_record)
        observed_at = str(getattr(finding, "observed_at_utc", "") or "").strip()
        if observed_at and observed_at not in item["observed_at_utc"]:
            item["observed_at_utc"].append(observed_at)
        test_method = str(getattr(finding, "test_method", "") or "").strip()
        if test_method and test_method not in item["test_methods"]:
            item["test_methods"].append(test_method)
        confidence = str(getattr(finding, "evidence_confidence", "") or "").strip()
        if confidence and confidence not in item["evidence_confidences"]:
            item["evidence_confidences"].append(confidence)
        for reference in getattr(finding, "standard_references", []) or []:
            if reference not in item["standard_references"] and _safe_public_url(reference):
                item["standard_references"].append(reference)
        for dependency in getattr(finding, "dependencies", []) or []:
            safe_dependency = _sanitize_report_text(dependency, limit=500)
            if safe_dependency and safe_dependency not in item["dependencies"]:
                item["dependencies"].append(safe_dependency)
        for step in finding.verification_steps:
            safe_step = _sanitize_report_text(step, limit=1000)
            if safe_step not in item["verification_steps"]:
                item["verification_steps"].append(safe_step)
        if finding.source_url:
            # Never place URL credentials, query tokens, email addresses or fragments in a PDF.
            safe_source_url = _safe_public_url(finding.source_url)
            if safe_source_url and safe_source_url not in item["source_urls"]:
                item["source_urls"].append(safe_source_url)
    return list(groups.values())



def _service_offer_for_finding(finding: dict[str, object]) -> str | None:
    """Offer relevant help only for evidence-backed observations; never imply guaranteed outcomes."""
    if str(finding.get("status", "")).lower() != "verified":
        return None
    if str(finding.get("severity", "")).lower() == "info":
        return None
    category = str(finding.get("category", "")).strip().lower()
    service_by_category = {
        "performance": "PageSpeed diagnostics and performance optimization planning",
        "technical_seo": "Technical SEO and on-page remediation review",
        "on_page_seo": "Technical SEO and on-page remediation review",
        "broken_internal_links": "Internal-link and crawl-path remediation",
        "broken_external_links": "External-link and destination remediation",
        "accessibility": "Accessibility remediation and manual WCAG review",
        "aria": "Accessible-name and ARIA remediation review",
        "aria_alt_text": "Image alternative-text and accessibility review",
        "security_transport": "SSL/TLS and transport-configuration remediation",
        "security_headers": "Security-header configuration review",
        "security_exposure": "Safe public-exposure verification and remediation planning",
        "security_cookies": "Cookie security-attribute review",
        "trust": "Trust-signal and policy-information implementation review",
        "trust_inspector": "Trust-signal and policy-information implementation review",
        "pixel_analytics": "Analytics tag and event instrumentation troubleshooting",
        "mobile_ux": "Responsive and mobile usability remediation",
        "ecommerce": "Product/category technical SEO and catalog UX review",
        "ecommerce_category": "Product/category technical SEO and catalog UX review",
        "structured_data": "Structured-data validation and implementation review",
        "international_seo": "Hreflang and international SEO remediation review",
        "conversion_paid_traffic": "Conversion journey and analytics instrumentation review",
        "content_quality": "Duplicate-content and content-structure remediation review",
        "duplicate_content": "Duplicate-content and content-structure remediation review",
    }
    service = service_by_category.get(category)
    if not service:
        return None
    return (
        "Optional JunctionTools support: " + service
        + ". This is an optional service discussion, not a claim that work is required or that any ranking, conversion, security, or compliance outcome is guaranteed."
    )


def _business_impact_context(finding: dict[str, object]) -> tuple[str, str]:
    """Supply cautious category-level impact context when a check has no custom wording.

    These statements describe plausible outcomes, not measured revenue or guaranteed gains.
    Evidence-backed finding-specific text always takes precedence.
    """
    category = str(finding.get("category", "")).lower()
    status = str(finding.get("status", "")).lower()
    severity = str(finding.get("severity", "")).lower()
    if category in {"security_dependency", "dependency_advisory"}:
        benefit = "Confirming the deployed package and addressing an applicable advisory can reduce exposure to known vulnerable versions; a detected version string alone does not prove exploitability."
        risk = "If the affected version is actually served and remains exposed, a known weakness may remain available to attackers. This scan does not establish that exploitation or compromise occurred."
    elif category in {"security", "security_headers", "security_exposure", "security_transport", "security_cookies", "security_api_documentation", "security_baseline"}:
        benefit = "Addressing a confirmed security weakness can reduce the specific exposure described; it cannot guarantee that the website is secure or prevent every attack."
        risk = "If the signal is confirmed in context and left unresolved, the website may remain exposed to the weakness described. This audit does not establish that a compromise has occurred."
    elif category in {"accessibility", "aria", "aria_alt_text"}:
        benefit = "Addressing the observed accessibility signal can make the affected control or content easier to identify and use; a complete outcome requires contextual and assistive-technology testing."
        risk = "If the issue is confirmed and left unresolved, some visitors may have difficulty understanding, navigating, or operating the affected content."
    elif category in {"trust", "trust_inspector"}:
        benefit = "Making accurate payment, returns, review, and support information easy to verify can help shoppers understand purchase conditions; detected cues do not verify authenticity or legal adequacy."
        risk = "If relevant information is difficult to find or conflicts with actual service, shoppers may hesitate or need extra support. This scan does not prove a badge or review is invalid."
    elif category in {"ecommerce", "ecommerce_category"}:
        benefit = "Correct, consistent product and category signals can help shoppers understand the offer and help crawlers interpret important catalog pages."
        risk = "If product details, availability, canonical targets, or category navigation are inconsistent, shoppers and crawlers may encounter confusing or duplicate versions of catalog content."
    elif category in {"broken_internal_links", "broken_external_links"}:
        benefit = "Repairing a confirmed broken link can help visitors reach the intended destination and keep useful navigation or reference paths working."
        risk = "If the destination is genuinely broken and remains so, visitors may hit an error, lose access to a useful reference, or need to search for an alternative."
    elif category in {"content_quality", "duplicate_content"}:
        benefit = "Reviewing overlapping or thin content can help make each page more useful and distinguishable; content quality still needs human context."
        risk = "If substantial duplication or missing information is confirmed, visitors may have trouble finding the most useful page and search systems may have less clear page signals."
    elif category in {"international_seo"}:
        benefit = "Correct language and regional annotations can help search engines associate localized pages with their intended audiences."
        risk = "If localization annotations are inconsistent, search systems may have difficulty interpreting the intended language or regional version."
    elif category in {"seo", "technical_seo", "structured_data", "indexing", "crawlability", "indexability", "robots_txt", "sitemap_xml", "llms_txt"}:
        benefit = "Addressing the observed discovery or technical signal can help crawlers interpret or discover the affected content; ranking or indexing improvements are not guaranteed."
        risk = "If the issue is confirmed and left unresolved, crawlers may have difficulty discovering, interpreting, or presenting the affected content as intended."
    elif category in {"conversion_paid_traffic", "pixel_analytics", "conversion", "paid_traffic"}:
        benefit = "Clarifying the observed journey or validating tag behavior may reduce avoidable user uncertainty; conversion rate, CPC, revenue, and attribution impact were not measured."
        risk = "If the signal reflects a real journey or tracking problem and remains unresolved, visitors may face friction or campaign reporting may remain unreliable. Lost sales and ad spend were not quantified."
    elif category in {"performance", "static_performance", "mobile_ux"}:
        benefit = "Addressing the observed usability or performance signal can reduce friction on affected devices; actual user experience should be confirmed with browser and field measurements."
        risk = "If confirmed and left unresolved, the affected experience may remain slower or harder to use for some visitors. This static signal does not quantify business loss."
    else:
        qualifier = "This item requires human review." if status == "manual_review_required" else "The impact has not been measured."
        benefit = f"Validating this observation can help determine whether a targeted change is worthwhile. {qualifier}"
        risk = f"If the observation reflects a real issue and remains unresolved, its specific effect may persist. {qualifier}"
    if severity == "info" or status in {"not_tested", "insufficient_data"}:
        risk = "No adverse outcome is established by this result. Verify the observation in context before deciding whether action is needed."
    return (
        str(finding.get("potential_benefit") or benefit),
        str(finding.get("risk_if_unresolved") or risk),
    )


def _prioritized_actions(findings: list[dict[str, object]]) -> list[dict[str, object]]:
    """Return evidence-backed high/critical actions in a stable, conservative order."""
    rank = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    eligible = [
        item for item in findings
        if str(item.get("severity", "")).lower() in {"critical", "high", "medium"}
        and str(item.get("status", "")) in {"verified", "manual_review_required"}
    ]
    return sorted(
        eligible,
        key=lambda item: (
            rank.get(str(item.get("severity", "")).lower(), 9),
            str(item.get("title", "")).casefold(),
        ),
    )


class PremiumCoverHero(Flowable):
    """Premium editorial cover panel with evidence-based audit metrics."""
    def __init__(self, target_url: str, generated_at: str, pages: int, findings: int, priority: int,
                 brand_name: str | None = None, brand_color: str | None = None,
                 brand_logo_bytes: bytes | None = None, client_name: str | None = None):
        super().__init__()
        self.target_url = target_url
        self.generated_at = generated_at
        self.pages = pages
        self.findings = findings
        self.priority = priority
        self.brand_name = re.sub(r"[\x00-\x1f\x7f]+", " ", brand_name or "").strip()[:100].encode("cp1252", errors="replace").decode("cp1252")
        self.brand_color = brand_color if isinstance(brand_color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", brand_color) else "#49D3C4"
        self.brand_logo_bytes = brand_logo_bytes if isinstance(brand_logo_bytes, bytes) and len(brand_logo_bytes) <= 5 * 1024 * 1024 else None
        self.client_name = re.sub(r"[\x00-\x1f\x7f]+", " ", client_name or "").strip()[:80].encode("cp1252", errors="replace").decode("cp1252")
        self.width = 174 * mm
        self.height = 65 * mm

    def draw(self):
        c = self.canv
        c.saveState()
        navy = colors.HexColor("#10243A")
        blue = colors.HexColor("#1C4164")
        teal = colors.HexColor(self.brand_color)
        muted = colors.HexColor("#D5E2EF")
        c.setFillColor(navy)
        c.roundRect(0, 0, self.width, self.height, 5 * mm, fill=1, stroke=0)
        c.setFillColor(teal)
        c.roundRect(0, 0, 3 * mm, self.height, 1.5 * mm, fill=1, stroke=0)
        c.setFillColor(teal)
        c.setFont("Helvetica-Bold", 7.5)
        c.drawString(9 * mm, self.height - 9 * mm, (self.brand_name or "ECOMMERCE AUDIT AGENT")[:48].upper() + "  /  CLIENT REPORT")
        if self.brand_logo_bytes:
            try:
                c.drawImage(ImageReader(BytesIO(self.brand_logo_bytes)), self.width - 34 * mm, self.height - 23 * mm,
                            width=24 * mm, height=16 * mm, preserveAspectRatio=True, anchor="c", mask="auto")
            except Exception:
                pass
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 22)
        c.drawString(9 * mm, self.height - 21 * mm, "Ecommerce website")
        c.drawString(9 * mm, self.height - 29 * mm, "audit")
        c.setFillColor(muted)
        c.setFont("Helvetica", 8)
        c.drawString(9 * mm, self.height - 36 * mm, "Evidence-led findings • prioritized actions • verification guidance")
        try:
            parts = urlsplit(self.target_url)
            host = (parts.hostname or self.target_url).lower()
            target = host + (parts.path.rstrip("/") if parts.path and parts.path != "/" else "")
        except (ValueError, UnicodeError):
            target = self.target_url
        if len(target) > 62:
            target = target[:59] + "..."
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(9 * mm, self.height - 44 * mm, target)
        c.setFillColor(muted)
        c.setFont("Helvetica", 7)
        c.drawString(9 * mm, self.height - 49 * mm, "GENERATED (UTC)  " + str(self.generated_at)[:25])
        if self.client_name:
            c.setFillColor(muted)
            c.setFont("Helvetica-Bold", 7)
            c.drawRightString(self.width - 9 * mm, self.height - 49 * mm, "CLIENT  " + self.client_name[:60])
        metrics = [
            ("PAGES INSPECTED", str(self.pages)),
            ("RECORDED FINDINGS", str(self.findings)),
            ("HIGH / CRITICAL", str(self.priority)),
        ]
        gap = 2 * mm
        left = 9 * mm
        usable = self.width - 18 * mm
        card_w = (usable - gap * 2) / 3
        y = 3.5 * mm
        for i, (label, value) in enumerate(metrics):
            x = left + i * (card_w + gap)
            c.setFillColor(blue)
            c.roundRect(x, y, card_w, 10 * mm, 2 * mm, fill=1, stroke=0)
            c.setFillColor(colors.white)
            c.setFont("Helvetica-Bold", 12)
            c.drawString(x + 3 * mm, y + 4.8 * mm, value)
            c.setFillColor(muted)
            c.setFont("Helvetica-Bold", 5.7)
            c.drawRightString(x + card_w - 2.5 * mm, y + 5.2 * mm, label)
        c.restoreState()


class PhaseVisual(Flowable):
    """Small vector illustration for the report's audit-phase overview.

    These are explanatory graphics, not screenshots or evidence of a finding.
    """
    def __init__(self, title: str, subtitle: str, kind: str):
        super().__init__()
        self.title = title
        self.subtitle = subtitle
        self.kind = kind
        self.width = 78 * mm
        self.height = 29 * mm

    def draw(self):
        c = self.canv
        c.saveState()
        c.setFillColor(colors.HexColor("#F2F6FB"))
        c.setStrokeColor(colors.HexColor("#D5DFEA"))
        c.roundRect(0, 0, self.width, self.height, 5, fill=1, stroke=1)
        accent = colors.HexColor("#245B8F")
        c.setFillColor(accent)
        c.roundRect(5 * mm, 7 * mm, 16 * mm, 16 * mm, 3, fill=1, stroke=0)
        c.setStrokeColor(colors.white)
        c.setFillColor(colors.white)
        if self.kind == "performance":
            c.line(8 * mm, 11 * mm, 10 * mm, 15 * mm)
            c.line(10 * mm, 15 * mm, 13 * mm, 13 * mm)
            c.line(13 * mm, 13 * mm, 17 * mm, 19 * mm)
            c.circle(17 * mm, 19 * mm, 1, fill=1, stroke=0)
        elif self.kind == "accessibility":
            c.circle(13 * mm, 18 * mm, 2, fill=0, stroke=1)
            c.line(13 * mm, 16 * mm, 13 * mm, 11 * mm)
            c.line(9 * mm, 15 * mm, 17 * mm, 15 * mm)
            c.line(13 * mm, 11 * mm, 10 * mm, 8 * mm)
            c.line(13 * mm, 11 * mm, 16 * mm, 8 * mm)
        elif self.kind == "security":
            p = c.beginPath()
            p.moveTo(13 * mm, 20 * mm)
            p.lineTo(18 * mm, 18 * mm)
            p.lineTo(17 * mm, 12 * mm)
            p.lineTo(13 * mm, 9 * mm)
            p.lineTo(9 * mm, 12 * mm)
            p.lineTo(8 * mm, 18 * mm)
            p.close()
            c.drawPath(p, fill=0, stroke=1)
            c.line(10 * mm, 14 * mm, 12 * mm, 12 * mm)
            c.line(12 * mm, 12 * mm, 16 * mm, 16 * mm)
        elif self.kind == "conversion":
            # A simple basket/cart glyph; this is an area label, not a finding.
            c.line(8 * mm, 18 * mm, 10 * mm, 18 * mm)
            c.line(10 * mm, 18 * mm, 12 * mm, 11 * mm)
            c.line(12 * mm, 11 * mm, 18 * mm, 11 * mm)
            c.line(18 * mm, 11 * mm, 20 * mm, 16 * mm)
            c.line(11 * mm, 16 * mm, 19 * mm, 16 * mm)
            c.circle(13 * mm, 8.5 * mm, 1.2 * mm, fill=0, stroke=1)
            c.circle(18 * mm, 8.5 * mm, 1.2 * mm, fill=0, stroke=1)
        else:
            c.rect(9 * mm, 10 * mm, 8 * mm, 9 * mm, fill=0, stroke=1)
            c.line(11 * mm, 16 * mm, 15 * mm, 16 * mm)
            c.line(11 * mm, 13 * mm, 15 * mm, 13 * mm)
        c.setFillColor(colors.HexColor("#17365D"))
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(25 * mm, 17 * mm, self.title[:30])
        c.setFillColor(colors.HexColor("#46576A"))
        c.setFont("Helvetica", 7)
        # Keep this label deliberately descriptive, not a claim that the phase is complete.
        c.drawString(25 * mm, 11 * mm, self.subtitle[:42])
        c.restoreState()



class FindingInsightInfographic(Flowable):
    """Per-finding infographic with a category-specific glyph and evidence-derived labels."""
    CATEGORY_LABELS = {
        "performance": "PERFORMANCE / SPEED",
        "static_performance": "PERFORMANCE / SPEED",
        "mobile_ux": "MOBILE EXPERIENCE",
        "accessibility": "ACCESSIBILITY / WCAG",
        "aria": "ACCESSIBILITY / ARIA",
        "aria_alt_text": "ACCESSIBLE CONTENT",
        "security": "SECURITY CONTROL",
        "security_headers": "SECURITY HEADERS",
        "security_exposure": "SECURITY EXPOSURE",
        "security_transport": "TLS / TRANSPORT",
        "security_cookies": "COOKIE SECURITY",
        "security_dependency": "DEPENDENCY RISK",
        "dependency_advisory": "DEPENDENCY ADVISORY",
        "seo": "SEARCH OPTIMIZATION",
        "on_page_seo": "ON-PAGE SEO",
        "technical_seo": "TECHNICAL SEO",
        "structured_data": "STRUCTURED DATA",
        "indexing": "INDEXING",
        "crawlability": "CRAWLABILITY",
        "indexability": "INDEXABILITY",
        "robots_txt": "ROBOTS.TXT",
        "sitemap_xml": "XML SITEMAP",
        "llms_txt": "LLMS.TXT",
        "conversion_paid_traffic": "CONVERSION / PAID TRAFFIC",
        "pixel_analytics": "PIXEL / ANALYTICS",
        "conversion": "CONVERSION JOURNEY",
        "paid_traffic": "PAID-TRAFFIC SIGNAL",
        "trust": "SHOPPER TRUST",
        "trust_inspector": "TRUST SIGNALS",
        "ecommerce": "ECOMMERCE EXPERIENCE",
        "ecommerce_category": "CATALOG / CATEGORY",
        "broken_internal_links": "INTERNAL LINKS",
        "broken_external_links": "EXTERNAL LINKS",
        "content_quality": "CONTENT QUALITY",
        "duplicate_content": "DUPLICATE CONTENT",
        "international_seo": "INTERNATIONAL SEO",
        "robots": "CRAWL DIRECTIVES",
        "crawl": "SITE AVAILABILITY",
    }

    def __init__(self, finding: dict[str, object]):
        super().__init__()
        self.width = 174 * mm
        self.height = 27 * mm
        self.finding = finding
        self.status = str(finding.get("status", "")).lower()
        self.severity = str(finding.get("severity", "info")).lower()
        self.category = str(finding.get("category", "")).lower()
        self.title = str(finding.get("title", "Audit check"))
        self.evidence_count = len(finding.get("evidence", []) or [])
        self.instances = int(finding.get("instances", 1) or 1)
        self.positive = self.severity == "info" and self.status == "verified"
        self.review = self.status in {"manual_review_required", "not_tested", "insufficient_data"}
        self.label = "POSITIVE SIGNAL — QUALITY NOT FULLY SCORED" if self.positive else ("VALIDATE BEFORE ACTION" if self.review else f"{self.severity.upper()} PRIORITY")
        self.color = "#23734D" if self.positive else ("#9A6700" if self.review else {"critical":"#8E2430","high":"#D3543C","medium":"#B87912","low":"#2E83A6"}.get(self.severity,"#6D7C91"))
        self.action = "Keep the signal; validate quality separately." if self.positive else ("Collect the missing evidence before concluding." if self.review else "Review evidence and prioritize an appropriate corrective action.")
        self.category_label = self.CATEGORY_LABELS.get(self.category, self.category.replace("_", " ").upper()[:34] or "AUDIT CHECK")
        self.glyph = (
            "speed" if self.category in {"performance", "static_performance", "mobile_ux"} else
            "accessibility" if self.category in {"accessibility", "aria", "aria_alt_text"} else
            "security" if self.category.startswith("security") or self.category in {"dependency_advisory", "security_dependency"} else
            "seo" if any(term in self.category for term in ("seo", "index", "crawl", "robots", "sitemap", "llms", "structured_data", "content_quality", "duplicate_content", "broken_internal_links", "broken_external_links")) else
            "conversion" if any(term in self.category for term in ("conversion", "paid_traffic", "pixel", "ecommerce", "trust")) else
            "check"
        )
        # Each check gets a title-specific visual motif in addition to its own
        # finding card. Motifs identify the inspected control; they are not scores.
        title_key = self.title.lower()
        check_motifs = (
            (("title tag", "page title", "title element"), "title"),
            (("meta description", "description tag"), "description"),
            (("canonical",), "canonical"),
            (("heading", "h1"), "heading"),
            (("image", "alt text", "alt attribute"), "image"),
            (("internal link", "broken link", "link target"), "link"),
            (("robots.txt", "robots txt"), "robots"),
            (("sitemap",), "sitemap"),
            (("structured data", "schema.org", "json-ld"), "structured"),
            (("viewport", "mobile layout", "responsive"), "viewport"),
            (("touch target", "tap target", "button size"), "touch"),
            (("cookie",), "cookie"),
            (("tls", "https", "transport security", "certificate"), "transport"),
            (("security header", "content-security-policy", "strict-transport-security"), "header"),
            (("dependency", "vulnerable package", "known vulnerability"), "dependency"),
            (("pixel", "analytics", "tag manager", "tracking"), "analytics"),
            (("checkout form", "form", "email field", "search field"), "form"),
            (("checkout", "cart", "add to cart", "purchase"), "cart"),
            (("payment", "trust badge", "refund policy"), "trust"),
            (("contrast", "accessible name", "aria", "keyboard", "label"), "accessibility"),
            (("script", "stylesheet", "render-blocking", "core web vital", "largest contentful", "cumulative layout", "interaction to next"), "performance"),
        )
        self.check_glyph = next(
            (glyph for phrases, glyph in check_motifs if any(phrase in title_key for phrase in phrases)),
            self.glyph,
        )

    def draw(self):
        c = self.canv
        c.saveState()
        ink = colors.HexColor("#17365D")
        muted = colors.HexColor("#536579")
        accent = colors.HexColor(self.color)
        c.setFillColor(colors.HexColor("#F7F9FC"))
        c.setStrokeColor(colors.HexColor("#D8E1EC"))
        c.roundRect(0, 0, self.width, self.height, 5, fill=1, stroke=1)
        c.setFillColor(accent)
        c.roundRect(0, 0, 4 * mm, self.height, 2, fill=1, stroke=0)

        # Category-specific vector icon: this identifies the kind of check, not a score.
        ix, iy = 12 * mm, 14 * mm
        c.setFillColor(colors.HexColor("#E5EDF6"))
        c.circle(ix, iy, 6 * mm, fill=1, stroke=0)
        c.setStrokeColor(accent)
        c.setFillColor(accent)
        c.setLineWidth(1.25)
        motif = self.check_glyph
        if motif == "title":
            c.rect(ix - 3 * mm, iy - 3.5 * mm, 6 * mm, 7 * mm, fill=0, stroke=1)
            c.line(ix - 2 * mm, iy + 1.5 * mm, ix + 2 * mm, iy + 1.5 * mm)
            c.line(ix - 2 * mm, iy, ix + 1 * mm, iy)
            c.line(ix - 2 * mm, iy - 1.5 * mm, ix + 2 * mm, iy - 1.5 * mm)
        elif motif == "description":
            c.rect(ix - 3.5 * mm, iy - 3 * mm, 7 * mm, 6 * mm, fill=0, stroke=1)
            for offset, length in [(1.4, 4.5), (0, 6), (-1.4, 3.5)]:
                c.line(ix - length / 2 * mm, iy + offset * mm, ix + length / 2 * mm, iy + offset * mm)
        elif motif == "canonical":
            c.ellipse(ix - 3.5 * mm, iy - 2.5 * mm, ix + 3.5 * mm, iy + 2.5 * mm, fill=0, stroke=1)
            c.line(ix - 2 * mm, iy, ix + 2 * mm, iy)
            c.line(ix + .5 * mm, iy + 1.5 * mm, ix + 2 * mm, iy)
            c.line(ix + .5 * mm, iy - 1.5 * mm, ix + 2 * mm, iy)
        elif motif == "heading":
            c.setFont("Helvetica-Bold", 8)
            c.drawCentredString(ix, iy - 2.5 * mm, "H1")
            c.line(ix - 3 * mm, iy + 2 * mm, ix + 3 * mm, iy + 2 * mm)
        elif motif == "image":
            c.rect(ix - 3.5 * mm, iy - 2.5 * mm, 7 * mm, 5 * mm, fill=0, stroke=1)
            c.circle(ix + 1.8 * mm, iy + 1 * mm, .7 * mm, fill=0, stroke=1)
            p = c.beginPath()
            p.moveTo(ix - 2.5 * mm, iy - 1.5 * mm)
            p.lineTo(ix - .5 * mm, iy + .7 * mm)
            p.lineTo(ix + .7 * mm, iy - .5 * mm)
            p.lineTo(ix + 2.5 * mm, iy + 1 * mm)
            c.drawPath(p, fill=0, stroke=1)
        elif motif == "link":
            c.ellipse(ix - 4 * mm, iy - 1.5 * mm, ix + .5 * mm, iy + 2 * mm, fill=0, stroke=1)
            c.ellipse(ix - .5 * mm, iy - 2 * mm, ix + 4 * mm, iy + 1.5 * mm, fill=0, stroke=1)
        elif motif == "robots":
            c.setFont("Helvetica-Bold", 6)
            c.drawCentredString(ix, iy - 1.5 * mm, "ROBOTS")
            c.line(ix - 3 * mm, iy + 2 * mm, ix + 3 * mm, iy + 2 * mm)
        elif motif == "sitemap":
            for x, y in [(0, 2.5), (-2.5, -2), (2.5, -2)]:
                c.rect(ix + x * mm - .8 * mm, iy + y * mm - .8 * mm, 1.6 * mm, 1.6 * mm, fill=0, stroke=1)
            c.line(ix, iy + 1.7 * mm, ix, iy - .5 * mm)
            c.line(ix - 2.5 * mm, iy - .5 * mm, ix + 2.5 * mm, iy - .5 * mm)
        elif motif == "structured":
            c.rect(ix - 3 * mm, iy - 3 * mm, 6 * mm, 6 * mm, fill=0, stroke=1)
            c.line(ix - 1.5 * mm, iy + 1.5 * mm, ix + 1.5 * mm, iy + 1.5 * mm)
            c.line(ix - 1.5 * mm, iy, ix + 1.5 * mm, iy)
            c.line(ix - 1.5 * mm, iy - 1.5 * mm, ix + .5 * mm, iy - 1.5 * mm)
        elif motif == "viewport":
            c.roundRect(ix - 2.7 * mm, iy - 4 * mm, 5.4 * mm, 8 * mm, 1, fill=0, stroke=1)
            c.line(ix - 1.7 * mm, iy + 2 * mm, ix + 1.7 * mm, iy + 2 * mm)
            c.circle(ix, iy - 2.8 * mm, .35 * mm, fill=1, stroke=0)
        elif motif == "touch":
            c.circle(ix, iy, 3 * mm, fill=0, stroke=1)
            c.circle(ix, iy, 1 * mm, fill=0, stroke=1)
        elif motif == "cookie":
            c.circle(ix, iy, 3.5 * mm, fill=0, stroke=1)
            for x, y in [(-1.5, 1.2), (1.4, .8), (-.8, -1.5), (1.7, -1.7)]:
                c.circle(ix + x * mm, iy + y * mm, .45 * mm, fill=1, stroke=0)
        elif motif in {"transport", "header", "dependency"}:
            if motif == "transport":
                c.arc(ix - 3.5 * mm, iy - 2.5 * mm, ix + 3.5 * mm, iy + 4 * mm, 0, 180)
                c.rect(ix - 3.5 * mm, iy - 3 * mm, 7 * mm, 4.5 * mm, fill=0, stroke=1)
            elif motif == "header":
                c.rect(ix - 3.5 * mm, iy - 3 * mm, 7 * mm, 6 * mm, fill=0, stroke=1)
                c.line(ix - 2 * mm, iy + 1 * mm, ix + 2 * mm, iy + 1 * mm)
                c.line(ix - 2 * mm, iy - 1 * mm, ix + 2 * mm, iy - 1 * mm)
            else:
                c.circle(ix, iy + 2 * mm, 1.2 * mm, fill=0, stroke=1)
                c.line(ix, iy + .8 * mm, ix, iy - 3.5 * mm)
                c.line(ix - 2.5 * mm, iy - 1 * mm, ix + 2.5 * mm, iy - 1 * mm)
        elif motif == "analytics":
            for j, h in enumerate([2, 4, 6]):
                c.rect(ix - 3 * mm + j * 2.3 * mm, iy - 3.5 * mm, 1.4 * mm, h * mm, fill=0, stroke=1)
        elif motif == "cart":
            c.line(ix - 3.5 * mm, iy + 2.5 * mm, ix - 2.2 * mm, iy + 2.5 * mm)
            c.line(ix - 2.2 * mm, iy + 2.5 * mm, ix - 1 * mm, iy - 1.5 * mm)
            c.line(ix - 1 * mm, iy - 1.5 * mm, ix + 3 * mm, iy - 1.5 * mm)
            c.line(ix + 3 * mm, iy - 1.5 * mm, ix + 3.8 * mm, iy + 1.2 * mm)
            c.line(ix - 1.5 * mm, iy + 1.2 * mm, ix + 3.8 * mm, iy + 1.2 * mm)
            c.circle(ix, iy - 2.8 * mm, .7 * mm, fill=0, stroke=1)
            c.circle(ix + 2.8 * mm, iy - 2.8 * mm, .7 * mm, fill=0, stroke=1)
        elif motif == "form":
            c.rect(ix - 3 * mm, iy - 3.5 * mm, 6 * mm, 7 * mm, fill=0, stroke=1)
            c.line(ix - 2 * mm, iy + 1.5 * mm, ix + 2 * mm, iy + 1.5 * mm)
            c.rect(ix - 2 * mm, iy - .5 * mm, 4 * mm, 1.2 * mm, fill=0, stroke=1)
            c.line(ix - 2 * mm, iy - 2 * mm, ix + 1 * mm, iy - 2 * mm)
        elif motif == "trust":
            c.circle(ix, iy, 3.5 * mm, fill=0, stroke=1)
            c.line(ix - 1.8 * mm, iy, ix - .3 * mm, iy - 1.5 * mm)
            c.line(ix - .3 * mm, iy - 1.5 * mm, ix + 2 * mm, iy + 1.8 * mm)
        elif motif == "accessibility":
            c.circle(ix, iy + 2.7 * mm, 1.1 * mm, fill=0, stroke=1)
            c.line(ix, iy + 1.4 * mm, ix, iy - 1.5 * mm)
            c.line(ix - 3 * mm, iy + .5 * mm, ix + 3 * mm, iy + .5 * mm)
            c.line(ix, iy - 1.5 * mm, ix - 2.5 * mm, iy - 4 * mm)
            c.line(ix, iy - 1.5 * mm, ix + 2.5 * mm, iy - 4 * mm)
        elif motif == "speed":
            c.line(ix - 3.5 * mm, iy - 1.5 * mm, ix - 1.5 * mm, iy + 1.5 * mm)
            c.line(ix - 1.5 * mm, iy + 1.5 * mm, ix + .5 * mm, iy)
            c.line(ix + .5 * mm, iy, ix + 3.5 * mm, iy + 3 * mm)
            c.circle(ix + 3.5 * mm, iy + 3 * mm, .7 * mm, fill=1, stroke=0)
        elif motif == "security":
            p = c.beginPath()
            p.moveTo(ix, iy + 4 * mm)
            p.lineTo(ix + 3.5 * mm, iy + 2.5 * mm)
            p.lineTo(ix + 2.8 * mm, iy - 2 * mm)
            p.lineTo(ix, iy - 4 * mm)
            p.lineTo(ix - 2.8 * mm, iy - 2 * mm)
            p.lineTo(ix - 3.5 * mm, iy + 2.5 * mm)
            p.close()
            c.drawPath(p, fill=0, stroke=1)
            c.line(ix - 1.8 * mm, iy, ix - .4 * mm, iy - 1.4 * mm)
            c.line(ix - .4 * mm, iy - 1.4 * mm, ix + 2 * mm, iy + 1.5 * mm)
        elif motif == "seo":
            c.circle(ix - 1 * mm, iy + 1 * mm, 2.5 * mm, fill=0, stroke=1)
            c.line(ix + .8 * mm, iy - .8 * mm, ix + 3.7 * mm, iy - 3.7 * mm)
        elif motif == "conversion":
            c.line(ix - 3.5 * mm, iy + 3 * mm, ix + 3.5 * mm, iy + 3 * mm)
            c.line(ix - 2.5 * mm, iy + .5 * mm, ix + 2.5 * mm, iy + .5 * mm)
            c.line(ix - 1.2 * mm, iy - 2 * mm, ix + 1.2 * mm, iy - 2 * mm)
            c.line(ix - 3.5 * mm, iy + 3 * mm, ix - 1.2 * mm, iy - 2 * mm)
            c.line(ix + 3.5 * mm, iy + 3 * mm, ix + 1.2 * mm, iy - 2 * mm)
        else:
            c.rect(ix - 2.5 * mm, iy - 3 * mm, 5 * mm, 6 * mm, fill=0, stroke=1)
            c.line(ix - 1.4 * mm, iy + 1 * mm, ix + 1.4 * mm, iy + 1 * mm)
            c.line(ix - 1.4 * mm, iy - 1 * mm, ix + 1.4 * mm, iy - 1 * mm)
            c.line(ix - 1.5 * mm, iy + 1.5 * mm, ix + .5 * mm, iy)
            c.line(ix + .5 * mm, iy, ix + 3.5 * mm, iy + 3 * mm)
            c.circle(ix + 3.5 * mm, iy + 3 * mm, .7 * mm, fill=1, stroke=0)
        c.setFillColor(ink)
        c.setFont("Helvetica-Bold", 7)
        c.drawString(22 * mm, 20 * mm, self.category_label[:46])
        c.setFillColor(accent)
        c.setFont("Helvetica-Bold", 7.2)
        c.drawString(22 * mm, 14 * mm, self.label[:72])
        c.setFillColor(muted)
        c.setFont("Helvetica", 6.5)
        c.drawString(22 * mm, 7.5 * mm, self.title[:78])

        # Evidence counts come from this finding; no invented score or performance metric.
        metric_x = self.width - 48 * mm
        c.setStrokeColor(colors.HexColor("#D8E1EC"))
        c.line(metric_x - 3 * mm, 4 * mm, metric_x - 3 * mm, self.height - 4 * mm)
        c.setFillColor(ink)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(metric_x, 16 * mm, str(self.instances))
        c.setFillColor(muted)
        c.setFont("Helvetica", 5.8)
        c.drawString(metric_x, 11 * mm, "OCCURRENCE(S)")
        c.setFillColor(ink)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(metric_x + 19 * mm, 16 * mm, str(self.evidence_count))
        c.setFillColor(muted)
        c.setFont("Helvetica", 5.8)
        c.drawString(metric_x + 19 * mm, 11 * mm, "EVIDENCE ITEM(S)")
        c.setFillColor(muted)
        c.setFont("Helvetica", 5.8)
        c.drawRightString(self.width - 4 * mm, 2.5 * mm, "Observed record • no fabricated score")
        c.restoreState()


class FindingMixInfographic(Flowable):
    """Evidence-derived severity infographic; counts are not severity scores."""
    def __init__(self, findings: list[dict[str, object]]):
        super().__init__()
        self.width = 174 * mm
        self.height = 38 * mm
        self.counts = {
            level: sum(1 for item in findings if str(item.get("severity", "")).lower() == level)
            for level in ("critical", "high", "medium", "low", "info")
        }
        self.total = sum(self.counts.values())

    def draw(self):
        c = self.canv
        c.saveState()
        c.setFillColor(colors.HexColor("#F4F7FB"))
        c.setStrokeColor(colors.HexColor("#D8E1EC"))
        c.roundRect(0, 0, self.width, self.height, 7, fill=1, stroke=1)
        c.setFillColor(colors.HexColor("#17365D"))
        c.setFont("Helvetica-Bold", 10)
        c.drawString(5 * mm, self.height - 7 * mm, "FINDING SEVERITY SNAPSHOT")
        c.setFillColor(colors.HexColor("#536579"))
        c.setFont("Helvetica", 7)
        c.drawRightString(self.width - 5 * mm, self.height - 7 * mm, f"{self.total} consolidated findings")
        palette = {
            "critical": "#8E2430", "high": "#D3543C", "medium": "#E3A12F",
            "low": "#2E83A6", "info": "#6D7C91",
        }
        labels = [("critical", "CRITICAL"), ("high", "HIGH"), ("medium", "MEDIUM"), ("low", "LOW"), ("info", "INFO")]
        usable_width = self.width - 10 * mm
        gap = 2 * mm
        card_width = (usable_width - gap * 4) / 5
        for index, (level, label) in enumerate(labels):
            x = 5 * mm + index * (card_width + gap)
            c.setFillColor(colors.white)
            c.setStrokeColor(colors.HexColor("#D8E1EC"))
            c.roundRect(x, 5 * mm, card_width, 20 * mm, 3, fill=1, stroke=1)
            c.setFillColor(colors.HexColor(palette[level]))
            c.roundRect(x, 5 * mm, 2 * mm, 20 * mm, 1, fill=1, stroke=0)
            c.setFillColor(colors.HexColor("#17365D"))
            c.setFont("Helvetica-Bold", 15)
            c.drawCentredString(x + card_width / 2, 15 * mm, str(self.counts[level]))
            c.setFillColor(colors.HexColor(palette[level]))
            c.setFont("Helvetica-Bold", 6.5)
            c.drawCentredString(x + card_width / 2, 9 * mm, label)
        c.setFillColor(colors.HexColor("#536579"))
        c.setFont("Helvetica-Oblique", 6.5)
        c.drawString(5 * mm, 2.5 * mm, "Counts are grouped by recorded severity; they are not business-impact or revenue-loss estimates.")
        c.restoreState()

class AuditAreaInfographic(Flowable):
    """Compact, evidence-derived bar chart showing where consolidated findings cluster."""
    LABELS = {
        "accessibility": "Accessibility",
        "mobile_ux": "Mobile UX",
        "performance": "Performance",
        "static_performance": "Performance",
        "technical_seo": "Technical SEO",
        "on_page_seo": "On-page SEO",
        "seo": "SEO",
        "security": "Security",
        "security_headers": "Security",
        "security_exposure": "Security",
        "security_transport": "Security",
        "structured_data": "Structured data",
        "conversion_paid_traffic": "Conversion & paid traffic",
        "conversion": "Conversion & paid traffic",
        "paid_traffic": "Conversion & paid traffic",
        "trust": "Trust signals",
    }

    def __init__(self, findings: list[dict[str, object]]):
        super().__init__()
        self.width = 174 * mm
        self.height = 49 * mm
        grouped: dict[str, int] = {}
        for item in findings:
            category = str(item.get("category", "other")).lower()
            label = self.LABELS.get(category, category.replace("_", " ").title() or "Other")
            grouped[label] = grouped.get(label, 0) + 1
        self.items = sorted(grouped.items(), key=lambda pair: (-pair[1], pair[0]))[:5]
        self.max_count = max((count for _, count in self.items), default=1)

    def draw(self):
        c = self.canv
        c.saveState()
        c.setFillColor(colors.HexColor("#F4F7FB"))
        c.setStrokeColor(colors.HexColor("#D8E1EC"))
        c.roundRect(0, 0, self.width, self.height, 7, fill=1, stroke=1)
        c.setFillColor(colors.HexColor("#17365D"))
        c.setFont("Helvetica-Bold", 10)
        c.drawString(5 * mm, self.height - 7 * mm, "FINDINGS BY AUDIT AREA")
        if not self.items:
            c.setFillColor(colors.HexColor("#536579"))
            c.setFont("Helvetica", 8)
            c.drawString(5 * mm, self.height - 17 * mm, "No consolidated findings were recorded in this run.")
            c.restoreState()
            return
        label_x = 5 * mm
        bar_x = 57 * mm
        bar_width = 87 * mm
        count_x = self.width - 5 * mm
        row_y = self.height - 15 * mm
        for label, count in self.items:
            c.setFillColor(colors.HexColor("#334A62"))
            c.setFont("Helvetica", 7.5)
            c.drawString(label_x, row_y, label[:34])
            c.setFillColor(colors.HexColor("#E0E8F1"))
            c.roundRect(bar_x, row_y - 1.2 * mm, bar_width, 3.2 * mm, 1.5, fill=1, stroke=0)
            c.setFillColor(colors.HexColor("#2E83A6"))
            c.roundRect(bar_x, row_y - 1.2 * mm, max(1.5 * mm, bar_width * count / self.max_count), 3.2 * mm, 1.5, fill=1, stroke=0)
            c.setFillColor(colors.HexColor("#17365D"))
            c.setFont("Helvetica-Bold", 7.5)
            c.drawRightString(count_x, row_y, str(count))
            row_y -= 6.1 * mm
        c.setFillColor(colors.HexColor("#536579"))
        c.setFont("Helvetica-Oblique", 6.5)
        c.drawString(5 * mm, 2.5 * mm, "Counts reflect consolidated recorded findings, not severity, business impact, or revenue loss.")
        c.restoreState()



class ExecutiveSummaryInfographic(Flowable):
    """Compact, first-glance severity and execution-status summary."""
    def __init__(self, findings: list[dict[str, object]], pages_inspected: int):
        super().__init__()
        self.width = 174 * mm
        self.height = 37 * mm
        self.pages_inspected = pages_inspected
        self.metrics = [
            ("CRITICAL / HIGH", sum(1 for x in findings if str(x.get("severity", "")).lower() in {"critical", "high"}), "#8E2430"),
            ("MEDIUM", sum(1 for x in findings if str(x.get("severity", "")).lower() == "medium"), "#B87912"),
            ("LOW / INFO", sum(1 for x in findings if str(x.get("severity", "")).lower() in {"low", "info"}), "#2E83A6"),
            ("VERIFIED", sum(1 for x in findings if str(x.get("status", "")).lower() == "verified"), "#23734D"),
            ("REVIEW NEEDED", sum(1 for x in findings if str(x.get("status", "")).lower() == "manual_review_required"), "#9A6700"),
            ("NOT TESTED", sum(1 for x in findings if str(x.get("status", "")).lower() in {"not_tested", "insufficient_data"}), "#6D7C91"),
        ]

    def draw(self):
        c = self.canv
        c.saveState()
        navy = colors.HexColor("#17365D")
        c.setFillColor(navy)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(0, self.height - 4 * mm, "AUDIT AT A GLANCE")
        gap = 2 * mm
        card_w = (self.width - gap * 2) / 3
        card_h = 12 * mm
        start_y = self.height - 18 * mm
        for i, (label, value, color_hex) in enumerate(self.metrics):
            col, row = i % 3, i // 3
            x = col * (card_w + gap)
            y = start_y - row * (card_h + 2 * mm)
            c.setFillColor(colors.HexColor("#F4F7FB"))
            c.setStrokeColor(colors.HexColor("#D8E1EC"))
            c.roundRect(x, y, card_w, card_h, 3, fill=1, stroke=1)
            c.setFillColor(colors.HexColor(color_hex))
            c.roundRect(x, y, 2 * mm, card_h, 1, fill=1, stroke=0)
            c.setFillColor(colors.HexColor(color_hex))
            c.setFont("Helvetica-Bold", 13)
            c.drawString(x + 4 * mm, y + 4.5 * mm, str(value))
            c.setFillColor(navy)
            c.setFont("Helvetica-Bold", 6.5)
            c.drawString(x + 17 * mm, y + 4.8 * mm, label)
        c.setFillColor(colors.HexColor("#536579"))
        c.setFont("Helvetica-Oblique", 6.5)
        c.drawString(0, 0, f"{self.pages_inspected} page(s) inspected. Counts are consolidated findings, not a complete-check pass rate.")
        c.restoreState()


class PhaseScorecardInfographic(Flowable):
    """Per-phase visual snapshot of recorded evidence, not a fabricated check pass rate."""
    PHASES = [
        ("Technical SEO & discovery", {"seo", "technical_seo", "on_page_seo", "structured_data", "indexing", "crawlability", "robots_txt", "sitemap_xml", "llms_txt", "crawl"}),
        ("Performance & mobile UX", {"performance", "static_performance", "mobile_ux"}),
        ("Accessibility", {"accessibility", "aria_alt_text"}),
        ("Security & trust", {"security", "security_headers", "security_exposure", "security_transport", "security_dependency", "trust"}),
        ("Conversion & paid traffic", {"conversion_paid_traffic", "conversion", "paid_traffic"}),
    ]

    def __init__(self, findings: list[dict[str, object]]):
        super().__init__()
        self.width = 174 * mm
        self.row_height = 26 * mm
        self.height = 12 * mm + len(self.PHASES) * self.row_height
        self.rows = []
        for label, categories in self.PHASES:
            items = [item for item in findings if str(item.get("category", "")).lower() in categories]
            verified = sum(1 for item in items if str(item.get("status", "")).lower() == "verified")
            review = sum(1 for item in items if str(item.get("status", "")).lower() == "manual_review_required")
            not_tested = sum(1 for item in items if str(item.get("status", "")).lower() in {"not_tested", "insufficient_data"})
            total = len(items)
            evidence_pct = round(100 * verified / total) if total else None
            severity = {
                level: sum(1 for item in items if str(item.get("severity", "")).lower() == level)
                for level in ("critical", "high", "medium", "low", "info")
            }
            self.rows.append((label, total, verified, review, not_tested, evidence_pct, severity))

    def draw(self):
        c = self.canv
        c.saveState()
        navy = colors.HexColor("#17365D")
        muted = colors.HexColor("#536579")
        border = colors.HexColor("#D8E1EC")
        c.setFillColor(navy)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(0, self.height - 7 * mm, "PHASE-BY-PHASE EVIDENCE SNAPSHOT")
        y = self.height - 12 * mm
        for label, total, verified, review, not_tested, evidence_pct, severity in self.rows:
            y -= self.row_height
            c.setFillColor(colors.HexColor("#F4F7FB"))
            c.setStrokeColor(border)
            c.roundRect(0, y, self.width, self.row_height - 2 * mm, 4, fill=1, stroke=1)
            c.setFillColor(navy)
            c.setFont("Helvetica-Bold", 8)
            c.drawString(4 * mm, y + 17 * mm, label)
            c.setFillColor(muted)
            c.setFont("Helvetica", 7)
            c.drawString(4 * mm, y + 10.5 * mm, f"{total} recorded finding(s)  |  {verified} verified  |  {review} review needed  |  {not_tested} not tested / insufficient")
            if total:
                pct_text = f"{evidence_pct}% of findings verified"
                c.setFillColor(colors.HexColor("#23734D") if evidence_pct is not None and evidence_pct >= 75 else colors.HexColor("#9A6700"))
            else:
                # An empty finding bucket is not evidence of a successful audit.
                # Paid-traffic checks requiring ad-account or browser-network data
                # remain unassessed in a public-HTML-only run.
                if "conversion" in label.lower() or "paid traffic" in label.lower():
                    pct_text = "Coverage incomplete"
                else:
                    pct_text = "No finding recorded"
                c.setFillColor(muted)
            c.setFont("Helvetica-Bold", 7.5)
            c.drawRightString(self.width - 4 * mm, y + 17 * mm, pct_text)
            # Severity distribution bar is a visual index of recorded findings only.
            levels = [
                ("critical", "#8E2430"), ("high", "#D3543C"), ("medium", "#E3A12F"),
                ("low", "#2E83A6"), ("info", "#6D7C91"),
            ]
            total_severity = sum(severity.values())
            x = 4 * mm
            bar_y = y + 4 * mm
            bar_width = self.width - 8 * mm
            c.setFillColor(colors.HexColor("#E0E8F1"))
            c.roundRect(x, bar_y, bar_width, 3 * mm, 1.5, fill=1, stroke=0)
            if total_severity:
                cursor = x
                for level, hex_color in levels:
                    count = severity[level]
                    segment = bar_width * count / total_severity
                    if segment > 0:
                        c.setFillColor(colors.HexColor(hex_color))
                        c.rect(cursor, bar_y, segment, 3 * mm, fill=1, stroke=0)
                        cursor += segment
            c.setFillColor(muted)
            c.setFont("Helvetica-Oblique", 6)
            c.drawRightString(self.width - 4 * mm, y + 1 * mm, "Severity mix of recorded findings")
        c.restoreState()


def _paid_media_coverage_rows() -> list[list[str]]:
    """Describe paid-media evidence coverage without implying account-level access."""
    return [
        ["Evidence area", "Coverage in this audit"],
        ["Landing-page forms, links and visible trust signals", "Checked from bounded public HTML where available"],
        ["Publicly detectable marketing-tag signatures", "Static presence signal only; firing and event payloads not verified"],
        ["Ad-account spend, clicks and campaign settings", "Not connected / not assessed"],
        ["Conversion attribution, CPA and ROAS", "Not connected / not assessed"],
        ["Pixel or analytics event delivery", "Not verified in a live browser network session"],
        ["Campaign-to-landing-page message match", "Requires campaign creatives, targeting and landing-page context"],
    ]


def _conversion_paid_traffic_findings(findings: list[dict[str, object]]) -> list[dict[str, object]]:
    """Select the dedicated conversion/paid-traffic category without implying measured ad loss."""
    return [
        finding for finding in findings
        if str(finding.get("category", "")).strip().lower() == "conversion_paid_traffic"
    ]


class AuditPDFDocTemplate(SimpleDocTemplate):
    """Simple document template that adds PDF bookmarks and a generated contents list."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._outline_counter = 0

    def beforeDocument(self):
        # multiBuild runs several layout passes. Keep bookmark IDs stable across
        # passes so the table of contents converges instead of exhausting retries.
        self._outline_counter = 0

    def afterFlowable(self, flowable):
        # Tests and integrations may wrap Paragraph to capture rendered text;
        # use the stable ReportLab class for type checks, not the replaceable alias.
        if not isinstance(flowable, ReportLabParagraph):
            return
        style_name = getattr(flowable.style, "name", "")
        if style_name != "AuditSection":
            return
        title = flowable.getPlainText().strip()
        if not title:
            return
        self._outline_counter += 1
        key = f"audit-section-{self._outline_counter}"
        self.canv.bookmarkPage(key)
        self.canv.addOutlineEntry(title[:120], key, level=0, closed=False)
        self.notify("TOCEntry", (0, title, self.page, key))


def render_audit_pdf(
    result: AuditCheckResult,
    screenshot_data_uri: str | None = None,
    desktop_screenshot_data_uri: str | None = None,
    coverage_manifest: dict[str, object] | None = None,
    issue_screenshots_by_url: dict[str, str | dict[str, object]] | None = None,
    brand_name: str | None = None,
    brand_color: str | None = None,
    brand_logo_bytes: bytes | None = None,
    client_name: str | None = None,
) -> bytes:
    """Render an audit result into a readable, text-selectable PDF."""
    buffer = BytesIO()
    safe_target_url = _safe_public_url(result.target_url) or "Target URL omitted (unsupported or unsafe URL)"
    safe_client_name = re.sub(r"[\x00-\x1f\x7f]+", " ", client_name or "").strip()[:80]
    safe_client_name = safe_client_name.encode("cp1252", errors="replace").decode("cp1252")
    safe_brand_author = re.sub(r"[\x00-\x1f\x7f]+", " ", brand_name or "").strip()[:100]
    safe_brand_author = safe_brand_author.encode("cp1252", errors="replace").decode("cp1252")
    document_title = (
        f"{safe_client_name} — ecommerce website audit — {safe_target_url}"
        if safe_client_name else f"Ecommerce website audit — {safe_target_url}"
    )
    footer_brand = (safe_brand_author or "Ecommerce Audit Agent").upper()[:48]
    footer_subtitle = (
        f"Prepared for {safe_client_name}" if safe_client_name
        else "Evidence-first website audit"
    )[:72]
    footer_accent = (
        brand_color if isinstance(brand_color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", brand_color)
        else "#49D3C4"
    )
    doc = AuditPDFDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=document_title,
        author=safe_brand_author or "Ecommerce Audit Agent",
        subject=(
            f"Evidence-first public website audit for {safe_client_name}"
            if safe_client_name else "Evidence-first public website audit"
        ),
    )
    base = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "AuditTitle", parent=base["Title"], fontName="Helvetica-Bold",
        fontSize=20, leading=25, alignment=TA_CENTER, spaceAfter=10,
    )
    section_style = ParagraphStyle(
        "AuditSection", parent=base["Heading1"], fontSize=14, leading=18,
        textColor=colors.HexColor("#17365D"), spaceBefore=10, spaceAfter=6,
        keepWithNext=True,
    )
    finding_style = ParagraphStyle(
        "FindingTitle", parent=base["Heading2"], fontSize=11, leading=14,
        spaceBefore=8, spaceAfter=4, keepWithNext=True,
    )
    body_style = ParagraphStyle(
        "AuditBody", parent=base["BodyText"], fontSize=9, leading=12,
        spaceAfter=4, wordWrap="LTR",
    )
    small_style = ParagraphStyle(
        "AuditSmall", parent=body_style, fontSize=8, leading=10,
        textColor=colors.HexColor("#555555"),
    )

    cover_findings = _consolidate_findings(result.findings, result.check_outcomes)
    cover_priority_count = sum(
        1 for finding in cover_findings
        if str(finding.get("severity", "")).lower() in {"critical", "high"}
    )
    story = [
        PremiumCoverHero(
            safe_target_url,
            result.checked_at_utc,
            len(set(result.pages_checked)),
            len(cover_findings),
            cover_priority_count,
            brand_name=brand_name,
            brand_color=brand_color,
            brand_logo_bytes=brand_logo_bytes,
            client_name=client_name,
        ),
        Spacer(1, 5 * mm),
        Paragraph("Executive overview", section_style),
        _p(
            "A decision-focused review of observable website signals, likely areas for human verification, and practical next steps. "
            "This report distinguishes direct observations from items that need further evidence.",
            body_style,
        ),
        Paragraph("How to read this report", section_style),
        _p(
            "Verified means the stated observation was directly seen in the sampled response; it does not automatically prove business impact. "
            "Manual review required means context or human validation is needed. Not tested / insufficient data means no pass or failure can be inferred.",
            body_style,
        ),
        _p(
            "Severity is a triage aid, not a revenue-loss estimate. This report does not guarantee rankings, conversions, legal compliance, accessibility conformance, or security.",
            small_style,
        ),
    ]

    phase_cards = [
        [PhaseVisual("Technical SEO & discovery", "Metadata, crawl and index signals", "seo"),
         PhaseVisual("Performance & mobile UX", "Delivery and rendered viewport signals", "performance")],
        [PhaseVisual("Accessibility & usability", "Labels, semantics and keyboard signals", "accessibility"),
         PhaseVisual("Security & trust", "Headers and public exposure checks", "security")],
        [PhaseVisual("Conversion & paid traffic", "Journey friction and campaign-data limits", "conversion"),
         PhaseVisual("Evidence & coverage", "Sampled pages and verification status", "evidence")],
    ]
    phase_table = Table(phase_cards, colWidths=[87 * mm, 87 * mm], hAlign="LEFT")
    phase_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2 * mm),
        ("TOPPADDING", (0, 0), (-1, -1), 2 * mm),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2 * mm),
    ]))
    story.extend([phase_table, Spacer(1, 3 * mm)])
    story.append(PageBreak())
    toc = TableOfContents()
    toc.levelStyles = [
        ParagraphStyle(
            "AuditTOCLevel0", fontName="Helvetica", fontSize=9,
            leftIndent=0, firstLineIndent=0, leading=13, spaceBefore=2,
        )
    ]
    story.extend([
        Paragraph("Contents", base["Heading1"]),
        _p("Select a PDF bookmark or use these page references to navigate the report.", small_style),
        toc,
        PageBreak(),
    ])

    # Validate screenshots at the PDF boundary; only actual browser captures are accepted.
    def _screenshot_flowable(data_uri: str | None):
        if not isinstance(data_uri, str) or len(data_uri) > 1_400_000:
            return None
        match = re.fullmatch(r"data:(image/png|image/jpeg);base64,([A-Za-z0-9+/]*={0,2})", data_uri)
        if not match:
            return None
        try:
            image_bytes = base64.b64decode(match.group(2), validate=True)
            valid_png = match.group(1) == "image/png" and image_bytes.startswith(bytes.fromhex("89504e470d0a1a0a"))
            valid_jpeg = match.group(1) == "image/jpeg" and image_bytes.startswith(bytes.fromhex("ffd8ff"))
            if not image_bytes or len(image_bytes) > 1_000_000 or not (valid_png or valid_jpeg):
                return None
            candidate = Image(BytesIO(image_bytes), width=174 * mm, height=76 * mm, kind="proportional")
            candidate.hAlign = "CENTER"
            return candidate
        except (ValueError, TypeError, OSError):
            return None

    mobile_capture = _screenshot_flowable(screenshot_data_uri)
    desktop_capture = _screenshot_flowable(desktop_screenshot_data_uri)
    if desktop_capture is not None or mobile_capture is not None:
        # Keep the section heading with its real screenshots. Without this grouping,
        # ReportLab could leave the heading at the foot of one page and move both
        # screenshots to the next page, creating a confusing blank gap.
        screenshot_section = [
            Paragraph("Real website screenshots", section_style),
            _p(
                "Captured from the audited website during this run. Screenshots are visual evidence of the captured view only; "
                "they do not by themselves prove a finding or represent every page.",
                small_style,
            ),
        ]
        capture_label_style = ParagraphStyle(
            "ScreenshotCaptureLabel", parent=small_style, fontName="Helvetica-Bold",
            fontSize=8, leading=10, textColor=colors.HexColor("#245B8F"),
            backColor=colors.HexColor("#EEF4FA"), borderColor=colors.HexColor("#D5DFEA"),
            borderWidth=0.5, borderPadding=5, spaceBefore=2, spaceAfter=4,
        )
        if desktop_capture is not None:
            screenshot_section.extend([
                Paragraph("DESKTOP CAPTURE  •  1440 CSS px viewport  •  Live browser evidence", capture_label_style),
                desktop_capture, Spacer(1, 3 * mm),
            ])
        if mobile_capture is not None:
            screenshot_section.extend([
                Paragraph("MOBILE CAPTURE  •  390 CSS px viewport  •  Live browser evidence", capture_label_style),
                mobile_capture, Spacer(1, 2 * mm),
            ])
        if desktop_capture is None:
            screenshot_section.append(_p("Desktop screenshot unavailable for this run.", small_style))
        if mobile_capture is None:
            screenshot_section.append(_p("Mobile screenshot unavailable for this run.", small_style))
        story.append(KeepTogether(screenshot_section))
    else:
        story.extend([
            Paragraph("Real website screenshots", section_style),
            _p(
                "Desktop and mobile browser screenshots could not be captured for this run. No website screenshot was fabricated. "
                "The phase illustrations below are explanatory graphics only.",
                body_style,
            ),
        ])


    security = calculate_security_assessment(result.findings, result.limitations)
    story.extend([
        Paragraph("Security assessment score", section_style),
        _p(
            (
                f"Observed baseline controls score: {security['score']}% "
                if security["score"] is not None else
                "Observed baseline controls score: Not enough verified checks to calculate. "
            ) +
            "This is NOT a percentage probability of being hacked and does NOT mean the website is hack-proof. "
            f"Controls passing: {security['passed']}; controls with observed issues: {security['issues']}; "
            f"controls not verified: {security['unverified']}. "
            f"Common exposure paths checked: {security['checked_exposure_paths']}. "
            "The score covers only the baseline response headers and the small set of public exposure paths listed in this report; "
            "it excludes authenticated flows, application logic, dependencies, infrastructure, and penetration testing.",
            body_style,
        ),
    ])

    story.append(PageBreak())

    consolidated_findings = _consolidate_findings(result.findings, result.check_outcomes)
    story.append(ExecutiveSummaryInfographic(consolidated_findings, len(set(result.pages_checked))))
    story.append(Spacer(1, 4 * mm))
    story.extend([
        FindingMixInfographic(consolidated_findings),
        Spacer(1, 3 * mm),
        AuditAreaInfographic(consolidated_findings),
        Spacer(1, 4 * mm),
    ])
    story.append(PhaseScorecardInfographic(consolidated_findings))
    story.append(Spacer(1, 4 * mm))
    story.append(_p(
        "The phase percentage is the share of recorded findings marked verified, not a check pass rate. A verified finding means the observation was confirmed; it can describe either a positive signal or an issue. Explicit per-page pass/issue/warning/error outcomes are currently recorded only for the documented static HTML source checks; other executed check families are not represented in a complete outcome ledger, so a site-wide check success rate or complete execution-coverage percentage is unavailable. A phase with no recorded findings is shown as not recorded, never as 100% passed.",
        small_style,
    ))

    story.append(Paragraph("Recommended action plan", section_style))
    story.append(_p(
        "This short list orders observed high-, critical-, and medium-severity items for triage. "
        "Severity is a technical review aid, not a measured estimate of lost sales, ranking changes, or security impact. "
        "Items requiring manual review remain unconfirmed until a person validates them.",
        body_style,
    ))
    priority_actions = _prioritized_actions(consolidated_findings)
    if priority_actions:
        for action in priority_actions[:8]:
            story.append(KeepTogether([
                Paragraph(
                    f"<b>{escape(str(action['severity']).title())} — {escape(str(action['title']))}</b>",
                    finding_style,
                ),
                _p(
                    f"Status: {str(action['status']).replace('_', ' ').title()}",
                    small_style,
                ),
                _p(str(action["recommendation"]), body_style),
                _p(
                    "Estimated effort: " + str(action.get("estimated_effort") or "Needs scoping")
                    + ". Basis: " + str(action.get("effort_basis") or "Site-specific complexity is unknown."),
                    small_style,
                ),
                *[
                    _p("Dependency: " + str(dependency), small_style)
                    for dependency in (action.get("dependencies") or [])[:3]
                ],
                Spacer(1, 2 * mm),
            ]))
        if len(priority_actions) > 8:
            story.append(_p(
                f"{len(priority_actions) - 8} additional medium/high/critical action(s) are detailed in the findings section.",
                small_style,
            ))
    else:
        story.append(_p(
            "No verified or manual-review high/critical/medium actions were recorded in this run. "
            "This does not prove that no material issues exist; review coverage limitations and unverified checks.",
            body_style,
        ))

    # Keep conversion-path diagnostics visible as their own commercial review area.
    # These are source-level signals, not measured ad attribution or lost-revenue figures.
    conversion_findings = _conversion_paid_traffic_findings(consolidated_findings)
    story.append(PageBreak())
    story.append(Paragraph("Conversion & Paid-Traffic Waste Audit", section_style))
    story.append(_p(
        "This section highlights observable friction and trust signals that may deserve attention on lead, product, cart, or checkout journeys. "
        "The audit does not access ad-account spend, campaign attribution, analytics conversion events, or order data; it cannot quantify wasted spend or lost sales. "
        "A finding here is a review lead, not proof that a campaign is underperforming.",
        body_style,
    ))
    coverage_rows = _paid_media_coverage_rows()
    coverage_table = Table(
        [[_p(cell, small_style) for cell in row] for row in coverage_rows],
        colWidths=[70 * mm, 104 * mm],
        repeatRows=1,
        hAlign="LEFT",
    )
    coverage_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E8EEF5")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#17365D")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#C8D1DC")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.extend([coverage_table, Spacer(1, 3 * mm)])
    if conversion_findings:
        for item in conversion_findings:
            conversion_block = [
                Paragraph(
                    f"<b>{escape(str(item['title']))}</b>",
                    finding_style,
                ),
                _p(
                    f"Status: {str(item['status']).replace('_', ' ').title()} | "
                    f"Severity: {str(item['severity']).title()}",
                    small_style,
                ),
            ]
            evidence_items = list(item.get("evidence", []))
            if evidence_items:
                conversion_block.append(Paragraph("<b>Observed signal</b>", body_style))
                conversion_block.extend(_p("• " + str(evidence_item), body_style) for evidence_item in evidence_items[:2])
            conversion_block.extend([
                Paragraph("<b>Recommended review</b>", body_style),
                _p(str(item["recommendation"]), body_style),
                Spacer(1, 2 * mm),
            ])
            story.append(KeepTogether(conversion_block))
    else:
        story.append(_p(
            "No findings were classified under the dedicated conversion/paid-traffic category in this run. "
            "That does not establish that checkout works or that paid campaigns are efficient; the relevant journeys and campaign data were not proven by this category alone.",
            body_style,
        ))

    story.append(PageBreak())
    story.append(Paragraph("Findings and recommended actions", section_style))
    if not consolidated_findings:
        story.append(_p("No findings were produced. This is not proof that the website has no issues; review the limitations and check execution status.", body_style))

    # Build one shared reference index so a page URL is not printed repeatedly under every finding.
    evidence_urls: list[str] = []
    for finding in consolidated_findings:
        for url in finding["source_urls"]:
            if url not in evidence_urls:
                evidence_urls.append(url)
    evidence_ids = {url: f"E{index}" for index, url in enumerate(evidence_urls, 1)}

    for index, finding in enumerate(consolidated_findings, 1):
        severity = str(finding["severity"]).lower()
        severity_colors = {
            "critical": "#8E2430",
            "high": "#D3543C",
            "medium": "#B87912",
            "low": "#2E83A6",
            "info": "#6D7C91",
        }
        status_colors = {
            "verified": "#23734D",
            "manual_review_required": "#9A6700",
            "not_tested": "#6D7C91",
            "insufficient_data": "#6D7C91",
        }
        severity_color = colors.HexColor(severity_colors.get(severity, "#6D7C91"))
        status = str(finding["status"]).lower()
        status_color = colors.HexColor(status_colors.get(status, "#6D7C91"))
        header = Table(
            [[
                Paragraph(
                    f"<b>{index}. {escape(str(finding['title']))}</b>",
                    ParagraphStyle(
                        f"FindingCardTitle{index}", parent=finding_style,
                        textColor=colors.HexColor("#17365D"), fontSize=10.5,
                        leading=13, spaceBefore=0, spaceAfter=0,
                    ),
                ),
                Paragraph(
                    f'<font color="{severity_colors.get(severity, "#6D7C91")}">'
                    f"<b>{escape(severity.upper())}</b></font>",
                    ParagraphStyle(
                        f"FindingCardSeverity{index}", parent=small_style,
                        alignment=TA_CENTER, fontSize=7.5, leading=9,
                    ),
                ),
            ]],
            colWidths=[144 * mm, 30 * mm],
            hAlign="LEFT",
        )
        header.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F2F6FB")),
            ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#D5DFEA")),
            ("LINEBEFORE", (0, 0), (0, -1), 3, severity_color),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        # Defer the visual header until the status and result blocks are ready, so
        # a finding title never gets stranded at the bottom of a page by itself.
        category_line = _p(
            f"Exact check / finding: {str(finding['title'])} | "
            f"Category: {str(finding['category']).replace('_', ' ').title()} | "
            f"Status badge: {status.replace('_', ' ').title()} | "
            f"Action priority: {severity.upper()}",
            small_style,
        )

        # Keep each finding's visual header away from the foot of a page. The body may
        # continue naturally, but the title/status/result panel should start as a unit.
        story.append(KeepTogether([
            Spacer(1, 2 * mm),
            header,
            Spacer(1, 1.5 * mm),
            *([_p("Finding ID(s): " + ", ".join(str(value) for value in finding["finding_ids"]), small_style)] if finding.get("finding_ids") else []),
            FindingInsightInfographic(finding),
            Spacer(1, 1.5 * mm),
            category_line,
            Spacer(1, 1 * mm),
        ]))
        blocks = []
        instances = int(finding["instances"])
        urls = list(finding["source_urls"])
        evidence_items = list(finding["evidence"])

        # Dashboard-style result panel for every individual issue. These are
        # counts of recorded evidence, not guessed pass rates or site-wide coverage.
        dashboard_metrics = [
            ("CHECK STATUS", status.replace("_", " ").upper()),
            ("OCCURRENCES", str(instances)),
            ("AFFECTED URLS", str(len(urls))),
            ("EVIDENCE ITEMS", str(len(evidence_items))),
        ]
        dashboard_cells = []
        for metric_index, (metric_label, metric_value) in enumerate(dashboard_metrics):
            dashboard_cells.append([
                Paragraph(
                    f'<font color="#536579"><b>{escape(metric_label)}</b></font>',
                    ParagraphStyle(
                        f"FindingMetricLabel{index}_{metric_index}", parent=small_style,
                        fontSize=6.3, leading=7.2, alignment=TA_CENTER,
                    ),
                ),
                Paragraph(
                    f'<font color="{status_colors.get(status, "#6D7C91")}"><b>{escape(metric_value)}</b></font>',
                    ParagraphStyle(
                        f"FindingMetricValue{index}_{metric_index}", parent=small_style,
                        fontSize=8.2, leading=10, alignment=TA_CENTER,
                    ),
                ),
            ])
        dashboard = Table(
            [[Table([[cell[0]], [cell[1]]], colWidths=[42 * mm]) for cell in dashboard_cells]],
            colWidths=[43.5 * mm] * 4,
            hAlign="LEFT",
        )
        dashboard.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F5F8FC")),
            ("BOX", (0, 0), (-1, -1), 0.65, colors.HexColor("#D5DFEA")),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D5DFEA")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.extend([
            _p(f"Status: {status.replace('_', ' ').title()}", small_style),
            dashboard,
            Spacer(1, 1.5 * mm),
        ])
        # Only show counts when an explicit runner outcome matches this exact check.
        # Findings alone are never used to infer a pass or denominator.
        title_key = str(finding.get("title", "")).strip().lower()
        check_id_by_title = {
            "html document language is not declared": "html.document_language",
            "html document language tag needs review": "html.document_language",
            "page title": "html.title_present",
            "multiple title elements": "html.title_count",
            "meta description": "html.meta_description_present",
            "multiple meta description elements": "html.meta_description_count",
            "empty meta description content": "html.meta_description_content",
            "primary heading (h1)": "html.h1_present",
            "mobile viewport": "html.viewport_present",
            "character encoding is not explicitly declared": "html.charset_declared",
            "http and html character encoding declarations differ": "html.charset_declared",
            "conflicting character encoding declarations detected": "document.basics_metadata_landmarks",
            "invalid character encoding declaration detected": "document.basics_metadata_landmarks",
            "multiple character encoding declarations detected": "document.basics_metadata_landmarks",
            "main content landmark not detected": "html.main_landmark_present",
            "rendered document language is missing or invalid": "accessibility.rendered_document_language",
            "rendered main content landmark needs review": "accessibility.rendered_main_landmark",
            "duplicate ids were detected in the rendered document": "accessibility.rendered_duplicate_ids",
            "rendered aria references do not resolve uniquely": "accessibility.rendered_aria_references",
            "cross-origin frontend assets need subresource-integrity review": "security_dependency.subresource_integrity",
            "focusable controls are inside aria-hidden content": "accessibility.rendered_aria_hidden_focusables",
            "rendered interactive targets may be too small": "mobile_ux.rendered_touch_targets",
            "robots.txt availability": "robots_txt.discovery_rules",
            "robots.txt directive summary": "discovery.robots_txt.directives",
            "robots.txt may block the entire site": "discovery.robots_txt.wildcard_block",
            "sitemap.xml availability": "sitemap.discovered_url_status",
            "sitemap xml parsing": "discovery.sitemap_xml.parseability",
            "sitemap xml structure": "discovery.sitemap_xml.structure",
            "duplicate urls in sitemap": "discovery.sitemap_xml.duplicate_urls",
            "llms.txt availability": "llms_txt.basic_format",
            "llms.txt basic format needs review": "llms_txt.basic_format",
            "images missing alt attributes": "html.images_alt_attribute",
            "images have empty alt text": "html.images_empty_alt_attribute",
            "multiple canonical link elements": "html.canonical_declaration",
            "canonical link missing href": "html.canonical_declaration",
            "viewport configuration needs review": "mobile.viewport_configuration",
            "duplicate viewport directives need review": "mobile_ux.viewport_declaration",
            "viewport declaration not detected": "mobile_ux.viewport_declaration",
            "multiple viewport declarations need review": "mobile_ux.viewport_declaration",
            "viewport width setting needs mobile review": "mobile_ux.viewport_declaration",
            "viewport initial-scale value needs review": "mobile_ux.viewport_declaration",
            "viewport may restrict user zoom": "mobile_ux.viewport_declaration",
            "mobile viewport source could not be assessed": "mobile_ux.viewport_declaration",
            "homepage has a noindex directive": "html.meta_robots_noindex",
            "multiple meta robots elements": "html.meta_robots_noindex",
            "malformed json-ld structured data": "structured_data.jsonld_parseability",
            "visible product price differs from structured offer price": "structured_data.visible_price_consistency",
            "visible product currency differs from structured offer currency": "structured_data.visible_currency_consistency",
            "visible stock status differs from structured offer availability": "structured_data.visible_availability_consistency",
            "visible product name differs from structured product name": "structured_data.visible_name_consistency",
            "visible product sku differs from structured product sku": "structured_data.visible_sku_consistency",
            "visible product gtin differs from structured product gtin": "structured_data.visible_gtin_consistency",
            "visible product brand differs from structured brand": "structured_data.visible_brand_consistency",
            "visible product mpn differs from structured mpn": "structured_data.visible_mpn_consistency",
            "visible product condition differs from structured offer condition": "structured_data.visible_condition_consistency",
            "sitemap-listed url returned a non-success http status": "discovery.sitemap_xml.listed_url_status",
            "google pagespeed mobile performance snapshot": "performance.pagespeed_api",
            "images lack explicit width or height attributes": "performance.static_resource_signals",
            "first source-order image is lazy-loaded": "performance.static_resource_signals",
            "first source-order image is explicitly low priority": "performance.static_resource_signals",
            "many external script elements need review": "performance.static_resource_signals",
            "many stylesheet links need review": "performance.static_resource_signals",
            "large inline javascript block needs review": "performance.static_resource_signals",
            "large inline css block needs review": "performance.static_resource_signals",
            "google pagespeed performance score unavailable": "performance.pagespeed_api",
            "frontend dependency vulnerabilities not assessed": "security_dependency.target_cdn_advisories",
            "frontend dependency vulnerability lookup incomplete": "security_dependency.target_cdn_advisories",
            "versioned frontend dependency has matching osv advisories": "security_dependency.target_cdn_advisories",
            "no matching osv advisories returned for detected frontend cdn versions": "security_dependency.target_cdn_advisories",
            "new-tab links need opener-protection review": "conversion.homepage_static_signals",
            "form controls may lack accessible labels": "conversion.homepage_static_signals",
            "html form has no explicit submit control": "conversion.homepage_static_signals",
            "external form destination needs trust review": "conversion.homepage_static_signals",
            "get form may place personal or sensitive fields in the url": "conversion.homepage_static_signals",
            "form submission may downgrade to unencrypted http": "conversion.homepage_static_signals",
            "homepage contains html form(s)": "conversion.homepage_static_signals",
            "no html form detected on homepage": "conversion.homepage_static_signals",
            "homepage policy and fulfilment-link visibility": "conversion.homepage_static_signals",
            "primary conversion path signals": "conversion.homepage_static_signals",
            "campaign efficiency and live conversion events not measured": "conversion.campaign_attribution",
            "conversion signals not inspected": "conversion.homepage_static_signals",
            "conversion and paid-traffic checks could not be completed": "conversion.homepage_static_signals",
            "repeated marketing tag signatures need review": "pixel_analytics.vendor_tag_signatures",
            "publicly detectable marketing tags": "pixel_analytics.vendor_tag_signatures",
            "links may have no accessible name": "accessibility.static_signals",
            "buttons may have no accessible name": "accessibility.static_signals",
            "external link destination returned not found": "broken_external_links.sampled_urls",
            "negotiated tls protocol and cipher need review": "security.transport_tls_and_mixed_content",
            "negotiated tls protocol and cipher observed": "security.transport_tls_and_mixed_content",
            "tls certificate validity and expiry": "security.transport_tls_and_mixed_content",
            "tls certificate validation failed": "security.transport_tls_and_mixed_content",
            "tls certificate and configuration not assessed": "security.transport_tls_and_mixed_content",
            "tls certificate expiry not assessed": "security.transport_tls_and_mixed_content",
            "negotiated tls protocol and cipher not assessed": "security.transport_tls_and_mixed_content",
            "http redirects to https": "security.transport_tls_and_mixed_content",
            "http does not redirect to https": "security.transport_tls_and_mixed_content",
            "http-to-https redirect behavior not assessed": "security.transport_tls_and_mixed_content",
            "aggregateoffer price range is internally inconsistent": "structured_data.aggregate_offer_price_range",
            "aggregateoffer price range needs review": "structured_data.aggregate_offer_price_range",
            "low visible-text volume needs editorial review": "content.visible_text_volume",
            "exact duplicate visible content across sampled pages": "content.exact_duplicate_copy",
            "near-duplicate visible content needs editorial review": "content.near_duplicate_copy",
            "payment-method cues detected in source": "trust.signals",
            "payment-method cues not detected in initial html": "trust.signals",
            "guarantee/returns cues detected in source": "trust.signals",
            "guarantee/returns cues not detected in initial html": "trust.signals",
            "review/testimonial cues detected in source": "trust.signals",
            "review/testimonial cues not detected in initial html": "trust.signals",
            "support and policy cues detected in source": "trust.signals",
            "support and policy cues not detected in initial html": "trust.signals",
            "pricing and fee-transparency cues detected in source": "trust.signals",
            "pricing and fee-transparency cues not detected in initial html": "trust.signals",
            "shipping and delivery cues detected in source": "trust.signals",
            "shipping and delivery cues not detected in initial html": "trust.signals",
            "security-badge cues detected in source": "trust.signals",
            "security-badge cues not detected in initial html": "trust.signals",
            "some links use generic text that may not explain their destination": "accessibility.link_text_descriptive",
            "baseline browser security headers need review": "security_headers.standard_headers",
            "hsts policy may need review": "security_headers.header_quality",
            "cookie security attributes need review": "security_cookies.cookie_attributes",
            "cross-origin access policy needs review": "security_headers.cors_policy",
        }
        expected_check_id = check_id_by_title.get(title_key)
        recorded_outcomes = [
            outcome for outcome in getattr(result, "check_outcomes", [])
            if expected_check_id and outcome.check_id == expected_check_id
        ]
        outcome_table = _outcome_breakdown_table(recorded_outcomes, small_style)
        if outcome_table is not None:
            story.extend([
                Paragraph("<b>PAGE OUTCOME BREAKDOWN — THIS CHECK</b>", body_style),
                outcome_table,
                _p(
                    f"Denominator: {len(recorded_outcomes)} explicit outcome record(s) across "
                    f"{len({str(getattr(item, 'page_url', '') or '') for item in recorded_outcomes if getattr(item, 'page_url', None)})} distinct tested page(s). "
                    "Missing records are not passes.",
                    small_style,
                ),
                Spacer(1, 1.5 * mm),
            ])
        else:
            story.extend([
                Paragraph("<b>PAGE OUTCOME BREAKDOWN — THIS CHECK</b>", body_style),
                _p(
                    "Unavailable — no explicit outcome records were linked to this exact check. "
                    "The overall sampled-page count is not substituted as its denominator; no pass rate is inferred.",
                    small_style,
                ),
                Spacer(1, 1.5 * mm),
            ])
        if urls:
            page_rows = [[_p("AFFECTED PAGE", small_style), _p("EVIDENCE REF", small_style)]]
            for affected_url in urls:
                page_rows.append([
                    _p(affected_url, small_style),
                    _p(evidence_ids[affected_url], small_style),
                ])
            page_table = Table(
                page_rows, colWidths=[139 * mm, 35 * mm],
                repeatRows=1, hAlign="LEFT",
            )
            page_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF0F6")),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D5DFEA")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            story.extend([Paragraph("<b>Affected pages and evidence index</b>", body_style), page_table, Spacer(1, 1.5 * mm)])
        # Attach a screenshot only when the caller captured that exact affected URL.
        # Never reuse the homepage capture as evidence for a different page.
        screenshot_map = issue_screenshots_by_url or {}
        matching_capture_url = next((url for url in urls if url in screenshot_map), None)
        if matching_capture_url:
            capture_value = screenshot_map.get(matching_capture_url)
            capture_data_uri = (
                capture_value.get("data_uri")
                if isinstance(capture_value, dict)
                else capture_value
            )
            issue_capture = _screenshot_flowable(
                capture_data_uri if isinstance(capture_data_uri, str) else None
            )
            if issue_capture:
                capture_metadata = []
                if isinstance(capture_value, dict):
                    viewport = capture_value.get("viewport")
                    captured_at_utc = capture_value.get("captured_at_utc")
                    if isinstance(viewport, str) and re.fullmatch(r"\d{2,4}x\d{2,4} CSS px", viewport):
                        capture_metadata.append(viewport)
                    if isinstance(captured_at_utc, str) and re.fullmatch(
                        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",
                        captured_at_utc,
                    ):
                        capture_metadata.append(f"captured {captured_at_utc} UTC")
                if not capture_metadata:
                    capture_metadata.append("viewport/time metadata unavailable")
                blocks.extend([
                    Paragraph("<b>Live page evidence — captured from this affected URL</b>", body_style),
                    _p("Viewport/capture time: " + " · ".join(capture_metadata), small_style),
                    _p(matching_capture_url, small_style),
                    issue_capture,
                ])
            else:
                blocks.append(_p("Issue screenshot: evidence not captured (image data was invalid or exceeded the report limit).", small_style))
        else:
            blocks.append(_p("Issue screenshot: evidence not captured for this affected URL in this run; the general site screenshot is not treated as proof of this finding.", small_style))

        if instances > 1:
            blocks.append(_p(f"Occurrences consolidated: {instances}", small_style))
        if urls:
            refs = ", ".join(evidence_ids[url] for url in urls)
            blocks.append(_p(f"Evidence references: {refs}", small_style))
        if finding.get("observed_at_utc"):
            blocks.append(_p("Observed at (UTC): " + "; ".join(finding["observed_at_utc"][:3]), small_style))
        if finding.get("test_methods"):
            blocks.append(_p("Test method: " + "; ".join(finding["test_methods"][:2]), small_style))
        if finding.get("evidence_confidences"):
            blocks.append(_p("Evidence confidence: " + ", ".join(finding["evidence_confidences"]), small_style))
        if finding.get("severity_rationale"):
            blocks.append(_p("Severity rationale: " + str(finding["severity_rationale"]), small_style))
        blocks.append(Paragraph("<b>What was observed</b>", body_style))
        if evidence_items:
            # Keep observations distinct instead of flattening them into one long
            # paragraph; this preserves the connection between each evidence item
            # and its affected page when findings are consolidated across URLs.
            for evidence_item in evidence_items:
                blocks.append(_p("• " + evidence_item, body_style))
        else:
            blocks.append(_p("No specific evidence text was recorded.", body_style))
        affected_pages = finding.get("affected_pages") or []
        # Summarize only explicit outcomes already linked to this finding's
        # affected URLs/category. These are related category checks, not a claim
        # that every row directly tests the exact defect described by the finding.
        related_outcomes = []
        for affected in affected_pages:
            for outcome_record in affected.get("check_outcomes", []):
                related_outcomes.append(outcome_record)
        blocks.append(Paragraph("<b>Recorded check outcomes for affected pages</b>", body_style))
        blocks.append(_p(
            _format_check_outcome_summary_from_dicts(related_outcomes)
            if related_outcomes
            else "Unavailable for this finding: no explicit check outcome could be linked to its affected URL and category. No pass rate is inferred. "
                 "Finding evidence remains separate from check-outcome records.",
            small_style,
        ))
        if related_outcomes:
            blocks.append(_p(
                "Scope note: these are related checks recorded for the same affected URL/category; they are not necessarily a direct pass/fail measurement of this exact finding.",
                small_style,
            ))
        blocks.append(Paragraph("<b>Affected pages and observed outcomes</b>", body_style))
        if affected_pages:
            affected_rows = [[
                _p("Affected URL", small_style),
                _p("Observed outcome", small_style),
                _p("Observed value / evidence", small_style),
            ]]
            for affected in affected_pages[:25]:
                affected_rows.append([
                    _p(affected.get("url") or "URL not available", small_style),
                    _p(
                        "Finding: " + str(affected.get("outcome") or "not_tested")
                        + " / " + str(affected.get("severity") or "info")
                        + (
                            "; checks: " + ", ".join(
                                str(record.get("check_id")) + "=" + str(record.get("outcome"))
                                for record in affected.get("check_outcomes", [])[:6]
                            )
                            if affected.get("check_outcomes")
                            else "; no linked explicit per-check outcome"
                        ),
                        small_style,
                    ),
                    _p(affected.get("observed_value") or "No specific value recorded", small_style),
                ])
            affected_table = Table(
                affected_rows, colWidths=[49 * mm, 31 * mm, 88 * mm],
                repeatRows=1, hAlign="LEFT",
            )
            affected_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF0F6")),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D5DFE8")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            blocks.append(affected_table)
            if len(affected_pages) > 25:
                blocks.append(_p(f"{len(affected_pages) - 25} additional affected-page record(s) are omitted from this compact table; see the saved evidence endpoint.", small_style))
        else:
            blocks.append(_p("Affected URL or page-level observed value was not recorded for this finding.", small_style))
        blocks.extend([
            Paragraph("<b>What this means</b>", body_style),
            _p(finding["explanation"], body_style),
            Paragraph("<b>Recommended solution</b>", body_style),
            _p(finding["recommendation"], body_style),
        ])
        service_offer = _service_offer_for_finding(finding)
        if service_offer:
            blocks.extend([
                Paragraph("<b>Optional implementation support</b>", body_style),
                _p(service_offer, small_style),
            ])
        # Every finding gets an impact explanation, but fallback language stays cautious:
        # no conversion/revenue gains are presented as measured or guaranteed outcomes.
        potential_benefit, risk_if_unresolved = _business_impact_context(finding)
        blocks.extend([
            Paragraph("<b>Potential benefit if addressed</b>", body_style),
            _p(potential_benefit, body_style),
            Paragraph("<b>Risk if left unresolved</b>", body_style),
            _p(risk_if_unresolved, body_style),
        ])
        blocks.extend([
            Paragraph("<b>How to verify</b>", body_style),
        ])
        for step in finding["verification_steps"]:
            blocks.append(_p("• " + step, body_style))
        references = finding.get("standard_references") or []
        if references:
            blocks.append(Paragraph("<b>Standards and authoritative references</b>", body_style))
            for reference in references[:5]:
                blocks.append(_link(str(reference), small_style))
        dependencies = finding.get("dependencies") or []
        if dependencies:
            blocks.append(Paragraph("<b>Dependencies / prerequisites</b>", body_style))
            for dependency in dependencies[:8]:
                blocks.append(_p("• " + dependency, small_style))
        blocks.append(_p(
            "Estimated effort: " + str(finding.get("estimated_effort") or "Not estimated")
            + ". Basis: " + str(finding.get("effort_basis") or "No implementation-specific estimate recorded"),
            small_style,
        ))
        blocks.append(Spacer(1, 3 * mm))
        # Let ReportLab split long findings across pages. Keeping every paragraph
        # in one indivisible group can raise LayoutError for a verbose finding.
        story.extend(blocks)

    if evidence_urls:
        story.append(Paragraph("Evidence & References", section_style))
        story.append(_p(
            "Each reference ID below is used by the relevant consolidated finding. URLs are listed once here to keep the report concise.",
            body_style,
        ))
        for url, reference_id in evidence_ids.items():
            safe_url = escape(url, {'"': "&quot;"})
            safe_label = escape(url)
            story.append(Paragraph(
                f'<link href="{safe_url}" color="#1759a8">'
                f'{escape(reference_id)}: {safe_label}</link>',
                small_style,
            ))

    story.append(Paragraph("Sampled pages in scope", section_style))
    if result.pages_checked:
        story.append(_p(
            "The following URLs were successfully inspected during this run. This list is the observed sample, not a claim that every site URL was crawled.",
            body_style,
        ))
        for page_url in dict.fromkeys(result.pages_checked):
            safe_page_url = _safe_public_url(page_url)
            if safe_page_url:
                story.append(_p("• " + safe_page_url, small_style))
            else:
                story.append(_p("• Page URL omitted (unsupported or unsafe URL)", small_style))
    else:
        story.append(_p(
            "No page was recorded as successfully inspected. Findings and coverage should be interpreted accordingly.",
            body_style,
        ))

    story.append(Paragraph("Coverage and limitations", section_style))
    explicit_outcomes = list(getattr(result, "check_outcomes", []) or [])
    outcome_states = ("pass", "issue", "warning", "not_assessed", "error")
    outcome_counts = {
        state: sum(1 for outcome in explicit_outcomes if getattr(outcome, "outcome", None) == state)
        for state in outcome_states
    }
    outcome_denominator = len(explicit_outcomes)
    story.append(Paragraph("Explicit recorded check outcomes", base["Heading2"]))
    if outcome_denominator:
        outcome_rows = [[_p("Outcome", small_style), _p("Count", small_style), _p("Share of recorded outcomes", small_style)]]
        for state in outcome_states:
            count = outcome_counts[state]
            percentage = count / outcome_denominator * 100
            outcome_rows.append([
                _p(state.replace("_", " ").title(), body_style),
                _p(str(count), body_style),
                _p(f"{percentage:.1f}%", body_style),
            ])
        outcome_table = Table(outcome_rows, colWidths=[58 * mm, 28 * mm, 60 * mm], repeatRows=1, hAlign="LEFT")
        outcome_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF0F6")),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D5DFEA")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.extend([outcome_table, Spacer(1, 2 * mm)])
        story.append(_p(
            f"Denominator: {outcome_denominator} explicit saved outcome records. These counts describe recorded outcomes only, not every required control or every page. Missing outcomes are not passes.",
            small_style,
        ))
        # Show how recorded outcomes are distributed across audit categories so
        # a large category cannot hide behind the overall run-wide denominator.
        category_outcomes: dict[str, dict[str, int]] = {}
        for outcome in explicit_outcomes:
            category_name = str(getattr(outcome, "category", "") or "uncategorized")
            state = str(getattr(outcome, "outcome", "") or "")
            if state not in outcome_states:
                continue
            bucket = category_outcomes.setdefault(
                category_name, {**{key: 0 for key in outcome_states}, "total": 0}
            )
            bucket[state] += 1
            bucket["total"] += 1
        if category_outcomes:
            story.append(Paragraph("Recorded outcomes by audit category", base["Heading3"]))
            category_rows = [[
                _p("Category", small_style), _p("Records", small_style),
                _p("Pass", small_style), _p("Issue", small_style),
                _p("Warning", small_style), _p("Not assessed", small_style),
                _p("Error", small_style),
            ]]
            for category_name, counts in sorted(
                category_outcomes.items(), key=lambda item: (-item[1]["total"], item[0])
            )[:28]:
                category_rows.append([
                    _p(category_name.replace("_", " ").title(), small_style),
                    _p(str(counts["total"]), small_style),
                    _p(f'{counts["pass"]} ({counts["pass"] / counts["total"] * 100:.0f}%)', small_style),
                    _p(f'{counts["issue"]} ({counts["issue"] / counts["total"] * 100:.0f}%)', small_style),
                    _p(f'{counts["warning"]} ({counts["warning"] / counts["total"] * 100:.0f}%)', small_style),
                    _p(f'{counts["not_assessed"]} ({counts["not_assessed"] / counts["total"] * 100:.0f}%)', small_style),
                    _p(f'{counts["error"]} ({counts["error"] / counts["total"] * 100:.0f}%)', small_style),
                ])
            category_table = Table(
                category_rows,
                colWidths=[34 * mm, 15 * mm, 20 * mm, 20 * mm, 22 * mm, 26 * mm, 17 * mm],
                repeatRows=1, hAlign="LEFT",
            )
            category_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF0F6")),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D5DFEA")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            story.extend([category_table, Spacer(1, 2 * mm)])
            if len(category_outcomes) > 28:
                story.append(_p(
                    f"Showing 28 of {len(category_outcomes)} categories, sorted by recorded outcome count. Percentages use each category's own recorded outcomes as denominator; missing checks are not inferred.",
                    small_style,
                ))
            else:
                story.append(_p(
                    "Percentages use each category's own recorded outcomes as denominator. These are recorded outcomes, not complete category pass rates; missing checks are not inferred.",
                    small_style,
                ))
    else:
        story.append(_p(
            "Outcome distribution unavailable: this run contains no explicit check outcome records. No pass rate is inferred.",
            body_style,
        ))
    # A check-level register makes the exact recorded checks visible independently
    # of findings. Only explicit records are listed; omitted checks are not passes.
    grouped_checks: dict[str, list[object]] = {}
    for outcome in explicit_outcomes:
        check_id = str(getattr(outcome, "check_id", "") or "").strip()
        if check_id:
            grouped_checks.setdefault(check_id, []).append(outcome)
    story.append(Paragraph("Check-by-check outcome register", base["Heading2"]))
    story.append(_p(
        "This register lists only checks that emitted explicit outcome records. "
        "Each denominator is the number of recorded page/check outcomes for that check ID; "
        "a checker that emitted no record is not shown as passed or completed.",
        body_style,
    ))
    if grouped_checks:
        check_rows = [[
            _p("Exact check ID", small_style),
            _p("Category", small_style),
            _p("Pages", small_style),
            _p("Outcome breakdown", small_style),
            _p("Method / evidence sample", small_style),
        ]]
        for check_id, records in sorted(grouped_checks.items()):
            counts = {
                state: sum(1 for record in records if getattr(record, "outcome", None) == state)
                for state in outcome_states
            }
            page_urls = list(dict.fromkeys(
                str(getattr(record, "page_url", "") or "") for record in records
                if getattr(record, "page_url", None)
            ))
            category_name = next(
                (str(getattr(record, "category", "") or "") for record in records
                 if getattr(record, "category", None)), "Uncategorized"
            )
            outcome_summary = " · ".join(
                f"{state.replace('_', ' ')} {counts[state]}" for state in outcome_states
            )
            method_names = list(dict.fromkeys(
                str(getattr(record, "method", "") or "") for record in records
                if getattr(record, "method", None)
            ))
            evidence_samples = list(dict.fromkeys(
                _sanitize_report_text(getattr(record, "evidence", ""), limit=220)
                for record in records if getattr(record, "evidence", None)
            ))
            method_text = "; ".join(method_names[:2]) or "Not recorded"
            sample_page = next(
                (_safe_public_url(str(getattr(record, "page_url", "") or "")) for record in records
                 if _safe_public_url(str(getattr(record, "page_url", "") or ""))),
                None,
            )
            if sample_page:
                method_text += " | page: " + sample_page
            if evidence_samples:
                method_text += " — " + evidence_samples[0]
            check_rows.append([
                _p(check_id, small_style),
                _p(category_name.replace("_", " ").title(), small_style),
                _p(str(len(page_urls)), small_style),
                _p(outcome_summary + f" (n={len(records)})", small_style),
                _p(method_text, small_style),
            ])
        check_table = Table(
            check_rows,
            colWidths=[34 * mm, 27 * mm, 13 * mm, 57 * mm, 43 * mm],
            repeatRows=1, hAlign="LEFT",
        )
        check_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF0F6")),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D5DFEA")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.extend([check_table, Spacer(1, 2 * mm)])
    else:
        story.append(_p(
            "No check-level outcome records were supplied for this run. "
            "This is unavailable evidence, not a 0% or 100% pass result.",
            body_style,
        ))

    # Preserve page-level traceability for passing and non-finding checks too.
    # This is separate from finding cards, which intentionally contain only findings.
    story.append(Paragraph("Page-level recorded check evidence", base["Heading2"]))
    story.append(_p(
        "The following rows are the actual page/check records supplied by the audit runners. "
        "They are not extrapolated to unvisited pages. Use the check ID, exact page URL, outcome, "
        "method and evidence reference to repeat the observation.",
        body_style,
    ))
    if explicit_outcomes:
        page_outcome_rows = [[
            _p("Check ID", small_style),
            _p("Tested page", small_style),
            _p("Outcome", small_style),
            _p("Method", small_style),
            _p("Evidence reference", small_style),
            _p("Observed evidence", small_style),
        ]]
        ordered_outcomes = sorted(
            explicit_outcomes,
            key=lambda item: (
                str(getattr(item, "check_id", "") or ""),
                str(getattr(item, "page_url", "") or ""),
            ),
        )
        for outcome in ordered_outcomes[:500]:
            page_url = _safe_public_url(str(getattr(outcome, "page_url", "") or ""))
            evidence_ref = str(getattr(outcome, "evidence_ref", "") or "")
            page_outcome_rows.append([
                _p(getattr(outcome, "check_id", "Not recorded"), small_style),
                _p(page_url or "URL omitted / unavailable", small_style),
                _p(str(getattr(outcome, "outcome", "not_assessed")).replace("_", " ").title(), small_style),
                _p(_sanitize_report_text(getattr(outcome, "method", "Not recorded"), limit=180), small_style),
                _p(_sanitize_report_text(evidence_ref, limit=100), small_style),
                _p(_sanitize_report_text(getattr(outcome, "evidence", "No evidence text recorded"), limit=500), small_style),
            ])
        page_outcome_table = Table(
            page_outcome_rows,
            colWidths=[27 * mm, 47 * mm, 18 * mm, 29 * mm, 19 * mm, 34 * mm],
            repeatRows=1, hAlign="LEFT",
        )
        page_outcome_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF0F6")),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D5DFEA")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        story.extend([page_outcome_table, Spacer(1, 2 * mm)])
        if len(ordered_outcomes) > 500:
            story.append(_p(
                f"Showing 500 of {len(ordered_outcomes)} recorded page/check outcomes. "
                "The complete saved evidence set remains available through the authenticated, paginated report-evidence endpoint.",
                small_style,
            ))
    else:
        story.append(_p(
            "No page-level check outcome records were supplied. No successful check or pass result is inferred.",
            body_style,
        ))

    if coverage_manifest:
        coverage_pct = coverage_manifest.get("category_signal_coverage_pct")
        execution_pct = coverage_manifest.get("category_execution_coverage_pct")
        observed_count = coverage_manifest.get("categories_with_recorded_findings", 0)
        execution_count = coverage_manifest.get("categories_checked", 0)
        category_total = coverage_manifest.get("required_categories", 0)
        story.append(Paragraph("Audit category evidence coverage", base["Heading2"]))
        story.append(_p(
            f"Category-signal coverage: {coverage_pct}% ({observed_count} of {category_total} required categories had at least one recorded finding).",
            body_style,
        ))
        story.append(_p(
            f"Checker-group execution coverage: {execution_pct}% ({execution_count} of {category_total} category groups explicitly completed). "
            "Execution means the checker group returned; it does not mean every individual check passed.",
            body_style,
        ))
        story.append(_p(
            str(coverage_manifest.get("important_note", "Coverage is a conservative summary of recorded signals, not proof that every check ran or passed.")),
            small_style,
        ))
        coverage_rows = [[_p("Audit category", body_style), _p("Evidence status", body_style), _p("Recorded findings", body_style)]]
        for item in [
            *coverage_manifest.get("observed_categories", []),
            *coverage_manifest.get("checked_without_findings_categories", []),
            *coverage_manifest.get("not_proven_categories", []),
        ]:
            coverage_rows.append([
                _p(item.get("label", item.get("category", "Unknown")), small_style),
                _p(item.get("status", "not_proven").replace("_", " "), small_style),
                _p(str(item.get("findings_in_category", 0)), small_style),
            ])
        coverage_table = Table(coverage_rows, colWidths=[91 * mm, 43 * mm, 34 * mm], repeatRows=1, hAlign="LEFT")
        coverage_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF0F6")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#17365D")),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D5DFE8")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.extend([coverage_table, Spacer(1, 3 * mm)])
    if result.limitations:
        for limitation in dict.fromkeys(result.limitations):
            story.append(_p("• " + limitation, body_style))
    else:
        story.append(_p(
            "No explicit limitation strings were supplied by the audit engine. This absence does not mean the checks were comprehensive; use the sampled-page list and findings to understand scope.",
            body_style,
        ))

    story.extend([
        Spacer(1, 3 * mm),
        Paragraph("Manual review checklist — not performed by this automated run", section_style),
        _p(
            "These items are provided as a repeatable human-review checklist. They are not marked passed by this public source scan; complete them in the relevant browser, device, assistive technology and user context.",
            body_style,
        ),
        _p("Not tested — complete keyboard-only navigation, logical focus order, visible focus, and focus not obscured by sticky UI.", body_style),
        _p("Not tested — zoom and reflow at 200%/400% and narrow viewport widths including 320 CSS px; verify no loss of content or two-dimensional scrolling except where essential.", body_style),
        _p("Not tested — contrast, text resizing, text spacing, motion/animation preferences, and readable error/help text.", body_style),
        _p("Not tested — screen-reader names, roles, states, status messages, form labels, validation errors and dynamic content announcements.", body_style),
        _p("Not tested — target size and spacing, touch operation, drag alternatives, orientation changes, and sticky elements obscuring controls.", body_style),
        _p("Not tested — checkout and account journeys with keyboard and assistive technology using authorized test accounts; no real orders or payments are submitted.", body_style),
        _link("https://www.w3.org/TR/WCAG22/", small_style),
        Paragraph("Methodology and independent verification", section_style),
        _p(
            "The audit evaluates bounded public HTTP responses and source-level signals. It does not automatically prove how a page behaves after JavaScript execution, after login, in every browser or region, or in Google Search. Recheck each finding using the listed verification steps and an independent tool appropriate to the issue; record the date, tested URL, environment and outcome. For example, performance observations can be compared with Google PageSpeed Insights, structured data with Google's Rich Results Test where applicable, and accessibility signals with a manual keyboard/screen-reader review plus an accessibility checker. Tool output can differ by run and does not replace expert review.",
            body_style,
        ),
        Paragraph("Run scope and collection limits", section_style),
        _p(
            f"Audit timestamp (UTC): {escape(str(result.checked_at_utc))}. "
            f"HTTP user agent: {escape(USER_AGENT)}. "
            f"Request timeout: {REQUEST_TIMEOUT_SECONDS:g} seconds. "
            f"Maximum response body: {MAX_RESPONSE_BYTES:,} bytes. "
            f"Redirect limit: {MAX_REDIRECTS}. "
            f"Same-origin crawl page cap: {MAX_CRAWL_PAGES}; homepage link cap: {MAX_LINKS_FROM_HOME}; "
            f"sitemap URL cap: {MAX_URLS_FROM_SITEMAP}. "
            "These are configured collection limits, not a claim that every limit was reached or every URL was tested. "
            "The PDF uses selectable text and bookmarks; tagged-PDF structure and assistive-technology reading order are not certified by this renderer and should be reviewed separately.",
            body_style,
        ),
        Paragraph("Security testing scope", section_style),
        _p(
            "Security checks in this report are passive, public and non-destructive. OWASP Top 10:2025 is referenced only as a risk-awareness taxonomy; this report is not an OWASP assessment, penetration test, vulnerability certification, or proof that the site is secure. Active testing requires explicit authorization and a separate agreed scope.",
            body_style,
        ),
        _link("https://owasp.org/www-project-top-ten/", small_style),
        Paragraph("Plain-language glossary", section_style),
        _p(
            "Verified: the stated observation was seen in the sampled response. Manual review required: context or a person is needed before confirming a defect. Not tested / insufficient data: no conclusion can be drawn. Evidence reference: a URL recorded for an observation. Source-level check: inspection of returned HTML or headers, not a full browser interaction. Severity: a triage label, not a measured financial impact.",
            body_style,
        ),
        Spacer(1, 3 * mm),
        Paragraph("Optional implementation support", section_style),
        _p("If you would prefer a team to implement and retest the recommended changes, JunctionTools can discuss relevant remediation services. This offer is separate from the findings; no fix, ranking improvement, revenue uplift, or compliance outcome is guaranteed.", body_style),
        _p("Method note: checks are limited to the URLs and responses listed in this report. Results can differ by time, location, cache, user agent, rendering mode, and third-party data source. Independently repeat each verification step before making business decisions.", small_style),
        Spacer(1, 2 * mm),
        Paragraph("Disclaimer", section_style),
        _p("This report presents observations from a bounded set of public website checks at the time shown. It is not a complete security assessment, penetration test, WCAG conformance audit, legal opinion, guarantee of search rankings, or forecast of conversions or revenue. Checks not performed or not verified must not be interpreted as passing. Confirm findings in the relevant production context before acting on them.", body_style),
    ])

    def footer(canvas, document):
        canvas.saveState()
        # Restrained running header and footer keep multi-page client reports branded
        # without competing with the evidence or screenshots.
        canvas.setStrokeColor(colors.HexColor(footer_accent))
        canvas.setLineWidth(0.8)
        canvas.line(18 * mm, A4[1] - 15 * mm, A4[0] - 18 * mm, A4[1] - 15 * mm)
        canvas.setFillColor(colors.HexColor("#17365D"))
        canvas.setFont("Helvetica-Bold", 7)
        canvas.drawString(18 * mm, A4[1] - 11 * mm, footer_brand)
        try:
            report_host = (urlsplit(result.target_url).hostname or "website").lower()
        except (ValueError, UnicodeError):
            report_host = "website"
        canvas.setFillColor(colors.HexColor("#2E83A6"))
        canvas.setFont("Helvetica", 7)
        canvas.drawRightString(A4[0] - 18 * mm, A4[1] - 11 * mm, f"CLIENT REPORT  •  {report_host[:48]}")
        canvas.setStrokeColor(colors.HexColor("#D5DCE5"))
        canvas.line(18 * mm, 13 * mm, A4[0] - 18 * mm, 13 * mm)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#555555"))
        canvas.drawString(18 * mm, 8 * mm, footer_subtitle)
        canvas.drawRightString(A4[0] - 18 * mm, 8 * mm, f"Page {document.page}")
        canvas.restoreState()

    doc.multiBuild(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()