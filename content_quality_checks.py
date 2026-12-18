"""Conservative visible-content volume, exact-duplicate and near-duplicate checks.

These are bounded source-level editorial review signals. They do not judge
writing quality, usefulness, originality, or search-engine quality.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Mapping

from audit_checks import AuditFinding, CheckOutcome


MIN_VISIBLE_WORDS = 100
FINGERPRINT_MIN_WORDS = 100


class _VisibleContentParser(HTMLParser):
    _IGNORED = {"script", "style", "noscript", "svg", "template", "nav", "footer", "header"}
    _VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.body_parts: list[str] = []
        self.main_parts: list[str] = []
        self._ignored_depth = 0
        self._main_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        attributes = {str(key).lower(): str(value or "").lower() for key, value in attrs}
        inline_style = attributes.get("style", "")
        classes = set(re.split(r"[^a-z0-9]+", attributes.get("class", "")))
        hidden_classes = {"hidden", "d-none", "is-hidden", "visually-hidden", "sr-only", "screen-reader-only"}
        hidden = (
            "hidden" in attributes
            or "inert" in attributes
            or attributes.get("aria-hidden") == "true"
            or bool(classes.intersection(hidden_classes))
            or re.search(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)", inline_style) is not None
        )
        if self._ignored_depth:
            if tag not in self._VOID:
                self._ignored_depth += 1
            return
        if tag in self._IGNORED or hidden:
            # Void elements have no closing tag; never leave the parser in an
            # ignored state after a hidden img/input/meta element.
            if tag not in self._VOID:
                self._ignored_depth = 1
            return
        if tag in {"main", "article"}:
            self._main_depth += 1

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in self._VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._VOID:
            return
        if self._ignored_depth:
            self._ignored_depth = max(0, self._ignored_depth - 1)
            return
        if tag in {"main", "article"}:
            self._main_depth = max(0, self._main_depth - 1)

    def handle_data(self, data: str) -> None:
        if self._ignored_depth or not data.strip():
            return
        normalized = " ".join(data.split())
        if normalized:
            self.body_parts.append(normalized)
            if self._main_depth:
                self.main_parts.append(normalized)


def _normalized_visible_text(html: str) -> str:
    parser = _VisibleContentParser()
    parser.feed(html[:1_000_000])
    parser.close()
    main_text = " ".join(parser.main_parts)
    body_text = " ".join(parser.body_parts)
    selected = main_text if len(re.findall(r"\w+", main_text, flags=re.UNICODE)) >= 20 else body_text
    normalized = unicodedata.normalize("NFKC", selected).casefold()
    return " ".join(normalized.split())


def _visible_text_shingles(words: list[str], *, width: int = 5, maximum: int = 2500) -> set[str]:
    """Build a deterministic, bounded word-shingle signature for near-duplicate review."""
    total = len(words) - width + 1
    if total <= 0:
        return set()
    if total <= maximum:
        positions = range(total)
    else:
        # Evenly sample across the document so long pages cannot dominate memory.
        positions = sorted({round(index * (total - 1) / (maximum - 1)) for index in range(maximum)})
    return {" ".join(words[index:index + width]) for index in positions}


def inspect_content_quality(
    html: str,
    page_url: str,
    *,
    prior_fingerprints: Mapping[str, str] | None = None,
    prior_shingles: dict[str, set[str]] | None = None,
) -> tuple[list[AuditFinding], list[CheckOutcome], str | None]:
    """Return bounded content-volume, exact-duplicate and near-duplicate review signals."""
    normalized_text = _normalized_visible_text(html)
    words = re.findall(r"[\w]+(?:['’\-][\w]+)*", normalized_text, flags=re.UNICODE)
    word_count = len(words)
    findings: list[AuditFinding] = []
    outcomes: list[CheckOutcome] = []
    observed_at = datetime.now(timezone.utc).isoformat()

    if word_count < MIN_VISIBLE_WORDS:
        evidence = (
            f"The bounded static HTML source-text extractor found {word_count} visible word(s) "
            f"against a {MIN_VISIBLE_WORDS}-word review threshold. CSS visibility and JavaScript-rendered text are not evaluated. This is a low-volume signal, "
            "not a judgment of content quality or page usefulness."
        )
        findings.append(AuditFinding(
            category="content_quality",
            title="Low visible-text volume needs editorial review",
            status="manual_review_required",
            severity="low",
            evidence=evidence,
            explanation=(
                "A small amount of visible text can make a page difficult to understand, but image-led "
                "products, interactive applications, and intentionally concise landing pages may be valid. "
                "This source-only heuristic does not assess originality, usefulness, or search ranking."
            ),
            recommendation=(
                "Review the page in its rendered context. Add clear, genuinely useful product or category "
                "information only where it helps visitors; do not add filler text to reach a word count."
            ),
            verification_steps=[
                "Inspect the rendered page and identify the primary user task.",
                "Confirm that important product/category details are visible and understandable.",
                "Have the content owner review whether the page needs additional unique explanatory content.",
            ],
            source_url=page_url,
            test_method="bounded static HTML source-text extraction excluding script, style, navigation, header, footer and explicitly hidden elements; CSS visibility and JavaScript rendering are not evaluated",
            evidence_confidence="limited",
        ))
        volume_outcome = "warning"
    else:
        evidence = (
            f"The bounded static HTML source-text extractor found {word_count} word(s), meeting the "
            f"{MIN_VISIBLE_WORDS}-word low-volume review threshold. This does not establish content quality."
        )
        volume_outcome = "pass"
    outcomes.append(CheckOutcome(
        check_id="content.visible_text_volume",
        category="content_quality",
        page_url=page_url,
        outcome=volume_outcome,
        observed_at_utc=observed_at,
        method="bounded static HTML source-text extraction; CSS visibility and JavaScript rendering are not evaluated",
        evidence=evidence,
        evidence_ref="content.visible_text_volume",
    ))

    fingerprint = None
    if word_count >= FINGERPRINT_MIN_WORDS:
        fingerprint = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
        duplicate_url = (prior_fingerprints or {}).get(fingerprint)
        if duplicate_url and duplicate_url != page_url:
            duplicate_evidence = (
                "The normalized source text exactly matches another page in the bounded crawl sample: "
                f"{duplicate_url}. Page text is not reproduced in the evidence."
            )
            findings.append(AuditFinding(
                category="content_quality",
                title="Exact duplicate visible content across sampled pages",
                status="manual_review_required",
                severity="low",
                evidence=duplicate_evidence,
                explanation=(
                    "Exact visible-text duplication can be intentional for localized, faceted, or template "
                    "pages, but may also indicate duplicated page content. This comparison is limited to the "
                    "bounded HTML sample and does not evaluate canonicalization or search-engine selection."
                ),
                recommendation=(
                    "Review both pages and their canonical/variant intent. Keep genuinely distinct pages "
                    "useful and self-consistent; consolidate or canonicalize only where the site owner confirms "
                    "the pages are duplicate variants."
                ),
                verification_steps=[
                    "Compare both rendered pages and their intended audience/search intent.",
                    "Review canonical URLs, product variants, locale and filter parameters.",
                    "Confirm any consolidation or canonical change with the site owner.",
                ],
                source_url=page_url,
                test_method="SHA-256 comparison of normalized visible text across the bounded same-origin HTML sample",
                evidence_confidence="moderate",
            ))
            duplicate_outcome = "warning"
        else:
            duplicate_evidence = (
                "No exact duplicate normalized visible-text match was found among earlier pages in this bounded sample. "
                "Near-duplicate similarity is recorded separately; subjective writing quality is not assessed."
            )
            duplicate_outcome = "pass"
    else:
        duplicate_evidence = (
            f"Exact duplicate comparison was not performed because the page had fewer than "
            f"{FINGERPRINT_MIN_WORDS} visible words."
        )
        duplicate_outcome = "not_assessed"
    outcomes.append(CheckOutcome(
        check_id="content.exact_duplicate_copy",
        category="content_quality",
        page_url=page_url,
        outcome=duplicate_outcome,
        observed_at_utc=observed_at,
        method="bounded exact normalized source-text fingerprint comparison",
        evidence=duplicate_evidence,
        evidence_ref="content.exact_duplicate_copy",
    ))

    near_duplicate_evidence = (
        f"Near-duplicate comparison requires at least {FINGERPRINT_MIN_WORDS} visible words and a prior eligible page in the bounded crawl sample."
    )
    near_duplicate_outcome = "not_assessed"
    if word_count >= FINGERPRINT_MIN_WORDS and prior_shingles is not None:
        current_shingles = _visible_text_shingles(words)
        comparable_pages = [
            (prior_url, prior_signature)
            for prior_url, prior_signature in prior_shingles.items()
            if prior_url != page_url and prior_url != duplicate_url and prior_signature
        ]
        near_matches: list[tuple[str, float]] = []
        if current_shingles and comparable_pages:
            for prior_url, prior_signature in comparable_pages:
                union_size = len(current_shingles | prior_signature)
                if not union_size:
                    continue
                similarity = len(current_shingles & prior_signature) / union_size
                if similarity >= 0.92:
                    near_matches.append((prior_url, similarity))
        if near_matches:
            near_duplicate_outcome = "warning"
            near_duplicate_evidence = (
                "The normalized visible-text sample is highly similar to another eligible page in this bounded crawl: "
                + "; ".join(f"{url} ({score:.0%} five-word-shingle similarity)" for url, score in near_matches[:5])
                + ". Shared template text can contribute to similarity; review both pages in context."
            )
            findings.append(AuditFinding(
                category="content_quality",
                title="Near-duplicate visible content needs editorial review",
                status="manual_review_required",
                severity="low",
                evidence=near_duplicate_evidence,
                explanation=(
                    "Highly similar source text can be intentional for product variants, localized pages, or repeated catalog templates. "
                    "This bounded comparison is a review signal, not a search-engine duplicate-content verdict."
                ),
                recommendation=(
                    "Compare the pages' purpose, product details, audience, locale, canonical URLs, and unique information. "
                    "Improve genuinely distinct pages with useful content; consolidate only when the owner confirms they represent the same page intent."
                ),
                verification_steps=[
                    "Review the paired rendered pages and identify the shared and page-specific information.",
                    "Check canonical, locale, product-variant and filter intent before making structural changes.",
                    "Confirm any content consolidation with the site owner.",
                ],
                source_url=page_url,
                test_method="bounded Jaccard comparison of sampled five-word shingles from normalized static visible text",
                evidence_confidence="limited",
            ))
        elif comparable_pages:
            near_duplicate_outcome = "pass"
            near_duplicate_evidence = (
                f"No prior eligible page reached the 92% near-duplicate review threshold; {len(comparable_pages)} earlier page signature(s) were compared. "
                "The comparison is bounded and does not assess editorial quality or JavaScript-rendered text."
            )
        else:
            near_duplicate_evidence = (
                "No earlier eligible page signature was available in this crawl, so pairwise near-duplicate comparison was not assessed."
            )
        # Keep at most one compact signature per eligible page in the crawl index.
        prior_shingles[page_url] = current_shingles
    outcomes.append(CheckOutcome(
        check_id="content.near_duplicate_copy",
        category="content_quality",
        page_url=page_url,
        outcome=near_duplicate_outcome,
        observed_at_utc=observed_at,
        method="bounded Jaccard comparison of sampled five-word shingles from normalized static visible text",
        evidence=near_duplicate_evidence,
        evidence_ref="content.near_duplicate_copy",
    ))
    return findings, outcomes, fingerprint
