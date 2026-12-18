"""Conservative viewport checks from returned HTML; not rendered mobile testing."""
from __future__ import annotations

from html.parser import HTMLParser
import math

from audit_checks import AuditFinding


class _ViewportParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.declarations: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "meta":
            return
        values = {key.lower(): value or "" for key, value in attrs}
        if values.get("name", "").strip().lower() == "viewport":
            self.declarations.append(values.get("content", "").strip())


def _is_numeric_zoom_limit(value: str) -> bool:
    """Return whether a viewport zoom limit is a parseable number."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return number >= 0


def inspect_mobile_viewport(html: str, page_url: str) -> list[AuditFinding]:
    """Flag missing/incomplete viewport declarations and source directives that disable zoom."""
    parser = _ViewportParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception as exc:
        return [AuditFinding(
            category="mobile_ux",
            title="Mobile viewport source could not be assessed",
            status="not_tested",
            severity="info",
            evidence=(
                f"The returned HTML could not be fully parsed for viewport declarations on {page_url}; "
                f"parser error type: {type(exc).__name__}."
            ),
            explanation=(
                "A parser failure is not evidence that the page has a mobile layout defect. "
                "The viewport check is inconclusive because the returned HTML could not be reliably inspected."
            ),
            recommendation=(
                "Inspect the rendered page and its viewport declaration in a browser; do not infer mobile compatibility "
                "from this inconclusive source check."
            ),
            verification_steps=[
                "Inspect the final rendered DOM for meta name=viewport.",
                "Test reflow at 320 CSS px and common mobile widths, including zoom and text enlargement.",
            ],
            source_url=page_url,
        )]

    findings: list[AuditFinding] = []
    if not parser.declarations:
        findings.append(AuditFinding(
            category="mobile_ux",
            title="Viewport declaration not detected",
            status="manual_review_required",
            severity="medium",
            evidence=f'No meta name="viewport" declaration was found in returned HTML for {page_url}.',
            explanation="Without a viewport declaration, mobile browsers may lay out the page at a wider virtual width. This source check cannot establish actual rendering, and JavaScript may change the DOM.",
            recommendation='Inspect the rendered page; if the declaration is genuinely missing, use a responsive viewport such as width=device-width, initial-scale=1. Do not disable user zoom.',
            verification_steps=[
                'Inspect the rendered DOM and source for meta name="viewport".',
                "Test reflow at 320 CSS px and common mobile widths, including zoom and text enlargement.",
            ],
            source_url=page_url,
        ))
        return findings

    contents = [value.lower() for value in parser.declarations]
    # Parse comma/semicolon-separated directives instead of substring matching:
    # maximum-scale=10 must not be misread as maximum-scale=1.
    directives: list[dict[str, str]] = []
    duplicate_directives: list[str] = []
    for declaration_index, content in enumerate(contents, start=1):
        parsed: dict[str, str] = {}
        seen_keys: set[str] = set()
        for item in content.replace(";", ",").split(","):
            if "=" not in item:
                continue
            key, value = item.split("=", 1)
            normalized_key = key.strip()
            if normalized_key in seen_keys and normalized_key:
                duplicate_directives.append(f"declaration {declaration_index}: {normalized_key}")
            seen_keys.add(normalized_key)
            parsed[normalized_key] = value.strip()
        directives.append(parsed)

    if duplicate_directives:
        findings.append(AuditFinding(
            category="mobile_ux",
            title="Duplicate viewport directives need review",
            status="manual_review_required",
            severity="low",
            evidence=(
                f"Repeated viewport directive keys were found in returned HTML for {page_url}: "
                + ", ".join(duplicate_directives[:8])
                + ("; additional duplicates omitted." if len(duplicate_directives) > 8 else ".")
            ),
            explanation=(
                "Repeated width, scale, or zoom directives within one viewport declaration can make "
                "the intended mobile configuration ambiguous. This source check does not determine "
                "which value a browser applies."
            ),
            recommendation=(
                "Keep one intentional value for each viewport directive and verify the rendered "
                "layout, initial scale, and user zoom behavior in supported mobile browsers."
            ),
            verification_steps=[
                "Inspect the exact meta viewport content string in source and rendered DOM.",
                "Test mobile reflow and user zoom after removing conflicting directives.",
            ],
            source_url=page_url,
        ))

    if len(parser.declarations) > 1:
        findings.append(AuditFinding(
            category="mobile_ux",
            title="Multiple viewport declarations need review",
            status="manual_review_required",
            severity="low",
            evidence=f"Found {len(parser.declarations)} viewport declarations in returned HTML for {page_url}.",
            explanation="Multiple viewport declarations can make it unclear which responsive settings are intended; actual browser behavior depends on document order and runtime changes.",
            recommendation="Review the page template and retain one intentional viewport declaration unless there is a documented reason otherwise.",
            verification_steps=[
                "Inspect all meta name=viewport declarations in the returned and rendered HTML.",
                "Confirm the final page reflows correctly at narrow widths and remains zoomable.",
            ],
            source_url=page_url,
        ))

    if not any(parsed.get("width", "").replace(" ", "") == "device-width" for parsed in directives):
        findings.append(AuditFinding(
            category="mobile_ux",
            title="Viewport width setting needs mobile review",
            status="manual_review_required",
            severity="low",
            evidence=f"Found {len(parser.declarations)} viewport declaration(s), but none explicitly set width=device-width in returned HTML for {page_url}.",
            explanation="A non-device viewport width can make responsive layouts behave unexpectedly on narrow screens. This source-level signal does not prove a layout defect.",
            recommendation="Review the rendered mobile layout and use an appropriate device-width viewport if the current configuration is unintended.",
            verification_steps=[
                "Inspect the computed viewport and rendered layout in a mobile browser.",
                "Test reflow at 320 CSS px and common mobile widths.",
            ],
            source_url=page_url,
        ))

    invalid_initial_scales: list[str] = []
    for parsed in directives:
        if "initial-scale" not in parsed:
            continue
        raw_scale = parsed.get("initial-scale", "").strip()
        try:
            scale = float(raw_scale)
        except (TypeError, ValueError, OverflowError):
            invalid_initial_scales.append("non-numeric or empty initial-scale")
            continue
        if not math.isfinite(scale) or scale < 0.1 or scale > 10:
            invalid_initial_scales.append("initial-scale outside the supported 0.1–10 range")

    if invalid_initial_scales:
        findings.append(AuditFinding(
            category="mobile_ux",
            title="Viewport initial-scale value needs review",
            status="manual_review_required",
            severity="low",
            evidence=(
                f"Found {len(invalid_initial_scales)} invalid or out-of-range initial-scale directive(s) "
                f"in returned HTML for {page_url}; directive values are not reproduced."
            ),
            explanation=(
                "An empty, non-numeric, non-finite, or out-of-range initial-scale value may be ignored "
                "or interpreted inconsistently by browsers. This source check does not establish the "
                "rendered zoom behavior."
            ),
            recommendation=(
                "Review the viewport declaration and use a valid initial-scale value appropriate to "
                "the responsive layout. Preserve user zoom and verify the rendered result on mobile."
            ),
            verification_steps=[
                "Inspect the final viewport declaration in the returned and rendered HTML.",
                "Test initial page scale, pinch zoom, and text enlargement on mobile browsers.",
            ],
            source_url=page_url,
        ))

    zoom_restricted = any(
        parsed.get("user-scalable", "").strip().lower() in {"no", "0"}
        or (
            parsed.get("maximum-scale", "").strip() != ""
            and _is_numeric_zoom_limit(parsed.get("maximum-scale", "").strip())
            and float(parsed["maximum-scale"].strip()) <= 1
        )
        for parsed in directives
    )
    if zoom_restricted:
        findings.append(AuditFinding(
            category="mobile_ux",
            title="Viewport may restrict user zoom",
            status="manual_review_required",
            severity="medium",
            evidence=f"Viewport content includes a user-scalable=no or maximum-scale=1 directive in returned HTML for {page_url}.",
            explanation="Restricting zoom can prevent some users from enlarging content. Browser behavior varies, so the rendered experience still needs confirmation.",
            recommendation="Remove unnecessary zoom restrictions and confirm users can zoom or enlarge text without losing content or functionality.",
            verification_steps=[
                "Test pinch zoom and text enlargement on a mobile device or emulator.",
                "Check reflow and keyboard access after zooming.",
            ],
            source_url=page_url,
        ))
    return findings
