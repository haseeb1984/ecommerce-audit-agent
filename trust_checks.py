"""Conservative source-level trust-signal inventory for public ecommerce pages."""
from __future__ import annotations
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit
from audit_checks import AuditFinding, _finding

MAX_TEXT_CHARS = 250_000
MAX_ASSET_REFERENCES = 2_000
PATTERNS = {
    "payment": re.compile(r"visa|mastercard|american express|amex|discover|diners club|unionpay|maestro|paypal|venmo|apple pay|google pay|shop pay|shopify payments|klarna|afterpay|clearpay|affirm|sezzle|zip pay|cash app pay|stripe|payment method|secure checkout", re.I),
    "guarantee": re.compile(r"money[- ]back|money back guarantee|satisfaction guarantee|free returns|easy returns|refund policy|warranty", re.I),
    "reviews": re.compile(r"customer reviews?|verified reviews?|testimonials?|trustpilot|reviews\.io|yotpo|judge\.me", re.I),
    "support": re.compile(r"contact us|customer support|customer service|support team|live chat|help center|returns policy|privacy policy|terms and conditions", re.I),
    "price_transparency": re.compile(r"tax included|vat included|duties included|no hidden fees|all fees included|price includes tax|tax calculated at checkout|shipping calculated at checkout|estimated total", re.I),
    "shipping": re.compile(r"free shipping|shipping costs?|delivery costs?|delivery estimates?|estimated delivery|dispatch times?|shipping policy|delivery policy|track (?:your )?order", re.I),
    "security": re.compile(r"ssl.?secure|secure site|security badge|verified secure|secure shopping|protected by|norton secured|mcafee secure|trust seal|security seal", re.I),
}
ASSET_HINTS = {
    "payment": re.compile(r"visa|mastercard|amex|discover|diners.?club|unionpay|maestro|paypal|venmo|apple.?pay|google.?pay|shop.?pay|klarna|afterpay|clearpay|affirm|sezzle|zip.?pay|cash.?app|payment|stripe", re.I),
    "guarantee": re.compile(r"guarantee|money.?back|refund|warranty|return.?policy|secure.?checkout", re.I),
    "shipping": re.compile(r"shipping|delivery|dispatch|track.?order", re.I),
    "reviews": re.compile(r"review|testimonial|trustpilot|yotpo|judge.?me|rating|stars?", re.I),
    "support": re.compile(r"contact|support|help|faq|privacy|terms|return|refund|customer.?service", re.I),
    "price_transparency": re.compile(r"tax|vat|duties|fees|pricing|total", re.I),
    "security": re.compile(r"ssl.?secure|secure|security|norton|mcafee|trust.?seal|verified|protection|badge", re.I),
}
class _TrustSignalParser(HTMLParser):
    _VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    _IGNORED = {"script", "style", "noscript", "template"}
    _HIDDEN_CLASSES = {"hidden", "d-none", "is-hidden", "visually-hidden", "sr-only", "screen-reader-only"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text_parts = []
        self.asset_refs = []
        self.text_length = 0
        self._skip_stack: list[bool] = []

    def handle_starttag(self, tag, attrs):
        values = {key.lower(): value or "" for key, value in attrs}
        tag = tag.lower()
        classes = set(re.split(r"[^a-z0-9]+", values.get("class", "").lower()))
        style = re.sub(r"\s+", "", values.get("style", "").lower())
        parent_skipped = self._skip_stack[-1] if self._skip_stack else False
        hidden = (
            parent_skipped
            or tag in self._IGNORED
            or "hidden" in values
            or "inert" in values
            or values.get("aria-hidden", "").strip().lower() == "true"
            or bool(classes.intersection(self._HIDDEN_CLASSES))
            or "display:none" in style
            or "visibility:hidden" in style
        )
        self._skip_stack.append(hidden)
        if hidden:
            if tag in self._VOID:
                self._skip_stack.pop()
            return

        if tag in {"img", "iframe", "source"}:
            for key in ("src", "data-src", "data-lazy-src", "data-original", "srcset", "data-srcset", "alt", "title", "aria-label"):
                value = values.get(key, "").strip()
                if value and len(self.asset_refs) < MAX_ASSET_REFERENCES:
                    self.asset_refs.append(value[:500])
        elif tag in {"a", "button", "section", "div", "span", "svg"}:
            for key in ("aria-label", "title", "class", "id"):
                value = values.get(key, "").strip()
                if value and len(self.asset_refs) < MAX_ASSET_REFERENCES:
                    self.asset_refs.append(value[:500])
            if tag == "a":
                href = values.get("href", "").strip()
                if href and len(self.asset_refs) < MAX_ASSET_REFERENCES:
                    try:
                        parsed_href = urlsplit(href)
                        safe_href_signal = (parsed_href.hostname or "") + (parsed_href.path or "")
                    except (ValueError, UnicodeError):
                        safe_href_signal = href.split("?", 1)[0].split("#", 1)[0]
                    if safe_href_signal:
                        self.asset_refs.append(safe_href_signal[:500])

        if tag in self._VOID:
            self._skip_stack.pop()

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in self._VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag.lower() in self._VOID:
            return
        if self._skip_stack:
            self._skip_stack.pop()

    def handle_data(self, data):
        if (self._skip_stack and self._skip_stack[-1]) or self.text_length >= MAX_TEXT_CHARS:
            return
        clean = " ".join(data.split())
        if clean:
            clean = clean[:MAX_TEXT_CHARS - self.text_length]
            self.text_parts.append(clean)
            self.text_length += len(clean)

def inspect_trust_signals(html: str, source_url: str) -> list[AuditFinding]:
    """Inventory detectable cues; never judge trustworthiness or badge authenticity."""
    parser = _TrustSignalParser()
    parser.feed(html[:MAX_TEXT_CHARS])
    visible_text = " ".join(parser.text_parts)
    assets = " ".join(parser.asset_refs)
    findings = []
    for key, label in (
        ("payment", "Payment-method cues"),
        ("guarantee", "Guarantee/returns cues"),
        ("reviews", "Review/testimonial cues"),
        ("support", "Support and policy cues"),
        ("price_transparency", "Pricing and fee-transparency cues"),
        ("shipping", "Shipping and delivery cues"),
        ("security", "Security-badge cues"),
    ):
        text_match = bool(PATTERNS[key].search(visible_text))
        asset_match = key in ASSET_HINTS and bool(ASSET_HINTS[key].search(assets))
        if text_match or asset_match:
            details = []
            if text_match: details.append("matching text was found in returned HTML")
            if asset_match: details.append("matching image/asset attributes or component labels were found")
            findings.append(_finding(
                "trust_inspector", f"{label} detected in source", "manual_review_required", "info",
                f"{label} were detected on {source_url}: " + "; ".join(details) + ".",
                "This is only a source-level presence signal. It does not prove a badge is genuine, a payment method is available at checkout, a guarantee is honored, reviews are authentic, or a policy is legally adequate.",
                "Manually confirm the signal is visible and accurate in the rendered customer journey. Verify third-party badges with their provider and ensure policies match actual operations.",
                ["Open the page in a browser and confirm the cue is visible and current.", "Verify any badge or review widget with its issuing provider.", "Check relevant product, cart, checkout, and policy pages where applicable."],
                source_url,
            ))
        else:
            findings.append(_finding(
                "trust_inspector", f"{label} not detected in initial HTML", "manual_review_required", "info",
                f"No recognizable {label.lower()} text or source attribute was detected in the inspected HTML for {source_url}.",
                "The cue may be unnecessary, appear on another page, or be injected by JavaScript/third-party widgets. This result does not establish that the store lacks the signal or is untrustworthy, and does not prove the signal is genuine or available in the live purchase journey.",
                "Review the rendered storefront and relevant purchase journey. Add or change trust information only when accurate, applicable, and useful to customers.",
                ["Inspect rendered homepage and relevant product/cart/checkout pages.", "Check JavaScript-rendered widgets and mobile layout.", "Confirm claims and policy links are accurate before changing them."],
                source_url,
            ))
    return findings
