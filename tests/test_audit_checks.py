import asyncio
from urllib.parse import urlsplit

import pytest

import audit_checks


def test_normalize_target_accepts_one_dns_terminal_dot():
    assert audit_checks.normalize_target("https://Example.COM./products") == (
        "https://example.com/products"
    )


@pytest.mark.parametrize("target", [
    "https://example.com../products",
    "https://example.com.../products",
])
def test_normalize_target_rejects_multiple_dns_terminal_dots(target):
    with pytest.raises(ValueError, match="malformed hostname"):
        audit_checks.normalize_target(target)


def test_normalize_target_adds_https_and_drops_fragment():
    assert audit_checks.normalize_target("Example.COM/path#section") == "https://example.com/path"


def test_finding_ids_are_stable_and_distinguish_affected_urls():
    first = audit_checks._finding(
        "technical_seo", "Page title", "verified", "low", "Evidence A",
        "Explanation", "Recommendation", ["Retest"], "https://shop.example/a"
    )
    repeated = audit_checks._finding(
        "technical_seo", "Page title", "verified", "low", "Different later evidence",
        "Explanation", "Recommendation", ["Retest"], "https://shop.example/a"
    )
    other_page = audit_checks._finding(
        "technical_seo", "Page title", "verified", "low", "Evidence A",
        "Explanation", "Recommendation", ["Retest"], "https://shop.example/b"
    )
    assert first.finding_id.startswith("F-")
    assert first.finding_id == repeated.finding_id
    assert first.finding_id != other_page.finding_id


@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1",
        "http://10.0.0.1",
        "http://169.254.169.254/latest/meta-data",
        "http://localhost",
        "http://service.local",
        "file:///etc/passwd",
        "https://user:pass@example.com",
        "https://example.com:8443",
        "https://example.com\\\\@127.0.0.1",
    ],
)
def test_normalize_target_rejects_unsafe_or_unsupported_targets(target):
    with pytest.raises(ValueError):
        audit_checks.normalize_target(target)


@pytest.mark.parametrize(
    "target",
    [
        "http://example.com:443/",
        "https://example.com:80/",
    ],
)
def test_normalize_target_rejects_default_port_for_wrong_scheme(target):
    with pytest.raises(ValueError, match="Non-standard ports"):
        audit_checks.normalize_target(target)


def test_parser_detects_viewport_and_missing_alt():
    html = """
    <html><head><title>Shop home</title>
    <meta name="description" content="A shop">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    </head><body><h1>Shop</h1><img src="/hero.jpg"><img src="/decorative.png" alt=""></body></html>
    """
    parser = audit_checks._PageParser()
    parser.feed(html)
    assert parser.title_text == "Shop home"
    assert parser.meta_description == "A shop"
    assert parser.viewport == "width=device-width, initial-scale=1"
    assert parser.h1_count == 1
    assert parser.images == 2
    assert parser.images_missing_alt == 1



@pytest.mark.parametrize(
    ("head", "expected_title", "expected_evidence"),
    [
        (
            '<link rel="canonical" href="https://shop.example/one">'
            '<link rel="canonical" href="https://shop.example/two">',
            "Multiple canonical link elements",
            "Found 2 canonical link elements",
        ),
        (
            '<link rel="canonical">',
            "Canonical link missing href",
            "1 canonical link element(s) have no usable href",
        ),
    ],
)
def test_homepage_reports_malformed_canonical_declarations(head, expected_title, expected_evidence):
    html = f"<html><head>{head}</head><body><h1>Shop</h1></body></html>"
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    finding = next(item for item in findings if item.title == expected_title)
    assert finding.status == "verified"
    assert finding.severity == "medium"
    assert expected_evidence in finding.evidence
    assert finding.recommendation
    assert finding.verification_steps


@pytest.mark.parametrize(
    "canonical_href",
    [
        "javascript:alert(1)",
        "https://user:pass@shop.example/product",
        "https://shop.example/product#details",
        "https://[invalid",
    ],
)
def test_homepage_reports_malformed_canonical_destination(canonical_href):
    html = f'<html><head><link rel="canonical" href="{canonical_href}"></head><body><h1>Shop</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    finding = next(item for item in findings if item.title == "Canonical URL is malformed")
    assert finding.status == "verified"
    assert finding.severity == "medium"
    assert finding.source_url == "https://shop.example/"
    assert finding.recommendation
    assert finding.verification_steps


def test_homepage_accepts_relative_canonical_destination():
    html = '<html><head><link rel="canonical" href="/products/widget"></head><body><h1>Widget</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, "https://shop.example/products/widget", {})
    assert not any(item.title == "Canonical URL is malformed" for item in findings)


@pytest.mark.parametrize(
    ("page_url", "canonical_href", "should_flag"),
    [
        ("https://shop.example/product", "https://shop.example/product", False),
        ("https://shop.example/product", "/product", False),
        ("https://shop.example/product", "https://other.example/product", True),
        ("https://shop.example/product", "http://shop.example/product", True),
    ],
)
def test_homepage_reviews_cross_origin_canonical_targets(page_url, canonical_href, should_flag):
    html = f'<html><head><link rel="canonical" href="{canonical_href}"></head><body><h1>Product</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, page_url, {})
    matches = [item for item in findings if item.title == "Canonical points to a different origin"]
    assert bool(matches) is should_flag
    if matches:
        assert matches[0].status == "manual_review_required"
        assert matches[0].severity == "medium"
        assert matches[0].source_url == page_url
        assert matches[0].verification_steps


@pytest.mark.parametrize(
    ("jsonld", "expected_title"),
    [
        ('{"@context":"https://schema.org","@type":"Product"}', "Product structured data missing name"),
        ('{"@context":"https://schema.org","@type":"Product","name":"Example item","image":"https://shop.example/item.jpg"}', None),
        ('{"@context":"https://schema.org","@type":"Product"', "Malformed JSON-LD structured data"),
    ],
)
def test_homepage_checks_jsonld_syntax_and_product_name(jsonld, expected_title):
    html = f'<html><head><script type="application/ld+json">{jsonld}</script></head><body><h1>Shop</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    structured_findings = [item for item in findings if item.category == "structured_data"]
    if expected_title is None:
        assert not any(item.title in {"Malformed JSON-LD structured data", "Product structured data missing name"} for item in structured_findings)
    else:
        finding = next(item for item in structured_findings if item.title == expected_title)
        assert finding.status == "verified"
        assert finding.evidence and finding.recommendation and finding.verification_steps


@pytest.mark.parametrize(
    ("description", "should_flag"),
    [
        (None, True),
        ("", True),
        ("A stainless steel water bottle.", False),
        (123, True),
    ],
)
def test_homepage_checks_product_description(description, should_flag):
    import json
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Example",
        "image": "https://shop.example/item.jpg",
    }
    if description is not None:
        product["description"] = description
    html = f'<html><head><script type="application/ld+json">{json.dumps(product)}</script></head><body><h1>Shop</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    matches = [item for item in findings if item.title == "Product structured data missing description"]
    assert bool(matches) is should_flag
    if matches:
        assert matches[0].severity == "low"
        assert matches[0].source_url == "https://shop.example/"


@pytest.mark.parametrize(
    ("image", "should_flag"),
    [
        (None, True),
        ("", True),
        ("https://shop.example/item.jpg", False),
        (["", "https://shop.example/item-2.jpg"], False),
        ([{"@type": "ImageObject", "contentUrl": "https://shop.example/item.jpg"}], False),
    ],
)
def test_homepage_checks_product_image_property(image, should_flag):
    import json
    product = {"@context": "https://schema.org", "@type": "Product", "name": "Example"}
    if image is not None:
        product["image"] = image
    html = f'<html><head><script type="application/ld+json">{json.dumps(product)}</script></head><body><h1>Shop</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    image_findings = [item for item in findings if item.title == "Product structured data missing image"]
    assert bool(image_findings) is should_flag
    if image_findings:
        assert image_findings[0].status == "verified"
        assert image_findings[0].source_url == "https://shop.example/"


@pytest.mark.parametrize(
    ("offers", "should_flag"),
    [
        (None, True),
        ({}, True),
        ({"price": "19.99", "priceCurrency": "USD"}, False),
        ([{"price": "19.99", "priceCurrency": "USD"}], False),
        ({"@type": "AggregateOffer", "lowPrice": "10", "priceCurrency": "USD"}, False),
        ("not-an-offer", True),
    ],
)
def test_homepage_checks_product_offer_presence(offers, should_flag):
    import json
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Example",
        "image": "https://shop.example/item.jpg",
    }
    if offers is not None:
        product["offers"] = offers
    html = f'<html><head><script type="application/ld+json">{json.dumps(product)}</script></head><body><h1>Shop</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    matches = [item for item in findings if item.title == "Product structured data has no offer information"]
    assert bool(matches) is should_flag
    if matches:
        assert matches[0].severity == "low"
        assert matches[0].source_url == "https://shop.example/"


@pytest.mark.parametrize(
    ("availability", "expected_title"),
    [
        (None, "Product offers missing availability"),
        ("", "Product offers missing availability"),
        ("https://schema.org/InStock", None),
        ("https://schema.org/UnknownState", "Product offers have invalid availability"),
    ],
)
def test_homepage_checks_offer_availability_presence_and_value(availability, expected_title):
    import json
    offer = {"price": "19.99", "priceCurrency": "USD"}
    if availability is not None:
        offer["availability"] = availability
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Example",
        "image": "https://shop.example/item.jpg",
        "offers": offer,
    }
    html = f'<html><head><script type="application/ld+json">{json.dumps(product)}</script></head><body><h1>Shop</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    availability_findings = [
        item for item in findings
        if item.title in {
            "Product offers missing availability",
            "Product offers have invalid availability",
        }
    ]
    if expected_title is None:
        assert availability_findings == []
    else:
        assert len(availability_findings) == 1
        assert availability_findings[0].title == expected_title
        assert availability_findings[0].source_url == "https://shop.example/"


@pytest.mark.parametrize(
    ("availability", "should_flag"),
    [
        ("https://schema.org/InStock", False),
        ("https://schema.org/OutOfStock", False),
        ("https://schema.org/UnknownState", True),
        ({"value": "InStock"}, True),
        (None, False),
    ],
)
def test_homepage_checks_product_offer_availability(availability, should_flag):
    import json
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Example",
        "image": "https://shop.example/item.jpg",
        "offers": {"price": "19.99", "priceCurrency": "USD"},
    }
    if availability is not None:
        product["offers"]["availability"] = availability
    html = f'<html><head><script type="application/ld+json">{json.dumps(product)}</script></head><body><h1>Shop</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    matches = [item for item in findings if item.title == "Product offers have invalid availability"]
    assert bool(matches) is should_flag
    if matches:
        assert matches[0].status == "verified"
        assert matches[0].source_url == "https://shop.example/"


@pytest.mark.parametrize(
    ("offer", "expected_title"),
    [
        ({"price": "19.99", "priceCurrency": "USD", "availability": "https://schema.org/InStock"}, None),
        ({"priceCurrency": "USD", "availability": "https://schema.org/InStock"}, "Product offers missing price"),
        ({"price": "19.99", "availability": "https://schema.org/InStock"}, "Product offers missing or invalid currency"),
        ({"price": "-1", "priceCurrency": "USD", "availability": "https://schema.org/InStock"}, "Product offers missing price"),
    ],
)
def test_homepage_checks_product_offer_price_and_currency(offer, expected_title):
    product = {"@context": "https://schema.org", "@type": "Product", "name": "Example", "image": "https://shop.example/item.jpg"}
    product["offers"] = offer
    import json
    jsonld = json.dumps(product)
    html = f'<html><head><script type="application/ld+json">{jsonld}</script></head><body><h1>Shop</h1></body></html>'
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    offer_findings = [item for item in findings if item.category == "structured_data" and "Product offers" in item.title]
    if expected_title is None:
        assert offer_findings == []
    else:
        finding = next(item for item in offer_findings if item.title == expected_title)
        assert finding.status == "verified"
        assert finding.evidence and finding.recommendation and finding.verification_steps


def test_homepage_findings_include_evidence_and_verification_steps():
    findings = audit_checks.inspect_homepage(
        "<html><head></head><body><img src='x'></body></html>",
        "https://shop.example/",
        {},
    )
    assert findings
    assert all(item.evidence and item.explanation and item.recommendation for item in findings)
    assert all(item.verification_steps for item in findings)
    assert any(item.title == "Mobile viewport" for item in findings)
    assert any(item.title == "Images missing an alt attribute" for item in findings)


class FakeContent:
    def __init__(self, body):
        self.body = body.encode()

    async def iter_chunked(self, size):
        yield self.body


class FakeResponse:
    def __init__(self, status, headers=None, body=""):
        self.status = status
        self.headers = headers or {}
        self.charset = "utf-8"
        self.content = FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.urls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, allow_redirects=False):
        self.urls.append(url)
        return self.handler(url)


@pytest.mark.asyncio
async def test_discovery_file_server_errors_are_inconclusive_not_missing(monkeypatch):
    def handler(url):
        path = urlsplit(url).path
        if path == "/":
            return FakeResponse(200, {"Content-Type": "text/html"}, "<html><h1>Shop</h1></html>")
        if path == "/robots.txt":
            return FakeResponse(403, {}, "Forbidden")
        if path == "/sitemap.xml":
            return FakeResponse(503, {}, "Unavailable")
        if path == "/llms.txt":
            return FakeResponse(404, {}, "Not found")
        raise AssertionError(f"Unexpected request: {url}")

    session = FakeSession(handler)
    monkeypatch.setattr(audit_checks.aiohttp, "ClientSession", lambda **kwargs: session)
    monkeypatch.setattr(audit_checks.aiohttp, "TCPConnector", lambda **kwargs: object())
    monkeypatch.setattr(audit_checks.aiohttp, "ClientTimeout", lambda **kwargs: object())

    result = await audit_checks.run_phase_one_checks("https://shop.example/")
    by_title = {finding.title: finding for finding in result.findings}
    assert by_title["robots.txt availability"].status == "not_tested"
    assert "does not establish whether robots.txt exists" in by_title["robots.txt availability"].explanation
    assert by_title["sitemap.xml availability"].status == "not_tested"
    assert "does not establish whether sitemap.xml exists" in by_title["sitemap.xml availability"].explanation
    assert by_title["llms.txt availability"].status == "verified"
    assert "not found" in by_title["llms.txt availability"].explanation
    assert by_title["Google indexing status not verified"].status == "not_tested"
    assert "does not prove that Google has indexed" in by_title["Google indexing status not verified"].explanation
    assert any("Google index status is not queried" in item for item in result.limitations)


@pytest.mark.asyncio
async def test_homepage_audit_includes_bounded_dependency_findings(monkeypatch):
    import dependency_checks

    html = '<html><head><script src="https://cdn.jsdelivr.net/npm/jquery@3.7.1/dist/jquery.min.js"></script></head></html>'

    def handler(url):
        path = urlsplit(url).path
        if path == "/":
            return FakeResponse(200, {"Content-Type": "text/html"}, html)
        if path in {"/robots.txt", "/sitemap.xml", "/llms.txt"}:
            return FakeResponse(404, {}, "Not found")
        raise AssertionError(f"Unexpected request: {url}")

    session = FakeSession(handler)
    monkeypatch.setattr(audit_checks.aiohttp, "ClientSession", lambda **kwargs: session)
    monkeypatch.setattr(audit_checks.aiohttp, "TCPConnector", lambda **kwargs: object())
    monkeypatch.setattr(audit_checks.aiohttp, "ClientTimeout", lambda **kwargs: object())

    async def fake_dependency_check(observed_html, page_url):
        assert observed_html == html
        assert page_url == "https://shop.example/"
        return ([audit_checks.AuditFinding(
            category="security_dependency",
            title="Dependency integration fixture",
            status="manual_review_required",
            severity="medium",
            evidence="Fixture advisory reference only.",
            explanation="This test verifies that dependency findings are included.",
            recommendation="Review the dependency in a package-aware scanner.",
            verification_steps=["Confirm the package and version."],
            source_url=page_url,
        )], ["Dependency integration limitation fixture."])

    monkeypatch.setattr(dependency_checks, "inspect_client_dependency_versions", fake_dependency_check)
    result = await audit_checks.run_phase_one_checks("https://shop.example/")

    assert any(item.title == "Dependency integration fixture" for item in result.findings)
    assert "Dependency integration limitation fixture." in result.limitations


@pytest.mark.asyncio
async def test_safe_get_rejects_redirect_to_localhost():
    client = FakeSession(lambda url: FakeResponse(302, {"Location": "http://127.0.0.1/admin"}))
    with pytest.raises(ValueError):
        await audit_checks._safe_get(client, "https://shop.example/")
    assert len(client.urls) == 1

@pytest.mark.asyncio
async def test_safe_get_rejects_cross_origin_redirect_when_origin_is_pinned():
    client = FakeSession(lambda url: FakeResponse(
        302, {"Location": "https://other.example/robots.txt"}
    ))
    with pytest.raises(ValueError, match="same-origin crawl boundary"):
        await audit_checks._safe_get(
            client,
            "https://shop.example/robots.txt",
            allowed_origin="https://shop.example/",
        )
    assert len(client.urls) == 1


@pytest.mark.asyncio
async def test_safe_get_rejects_off_origin_initial_url_when_origin_is_pinned():
    client = FakeSession(lambda url: (_ for _ in ()).throw(
        AssertionError(f"Unexpected request: {url}")
    ))
    with pytest.raises(ValueError, match="Initial request left the permitted same-origin crawl boundary"):
        await audit_checks._safe_get(
            client,
            "https://other.example/robots.txt",
            allowed_origin="https://shop.example/",
        )
    assert client.urls == []


@pytest.mark.asyncio
async def test_safe_get_follows_relative_redirect():
    def handler(url):
        if urlsplit(url).path == "/":
            return FakeResponse(301, {"Location": "/home"})
        return FakeResponse(200, {"Content-Type": "text/html"}, "<h1>Store</h1>")

    client = FakeSession(handler)
    status, body, headers, final_url = await audit_checks._safe_get(client, "https://shop.example/")
    assert status == 200
    assert "<h1>Store</h1>" in body
    assert urlsplit(final_url).path == "/home"
    assert len(client.urls) == 2


@pytest.mark.asyncio
async def test_public_resolver_rejects_private_dns_answer(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, **kwargs):
            return [(audit_checks.socket.AF_INET, audit_checks.socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(OSError, match="private or non-public"):
        await audit_checks.PublicOnlyResolver().resolve("test.example", 443)


@pytest.mark.asyncio
async def test_public_resolver_pins_public_ip(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, **kwargs):
            return [(audit_checks.socket.AF_INET, audit_checks.socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    result = await audit_checks.PublicOnlyResolver().resolve("public.example", 443)
    assert result[0]["host"] == "8.8.8.8"
    assert result[0]["hostname"] == "public.example"

@pytest.mark.parametrize(
    "viewport,expected_title",
    [
        ("", "Mobile viewport"),
        ("width=980", "Viewport may use a fixed layout width"),
        ("width=device-width, initial-scale=1, user-scalable=no", "Viewport may restrict zoom"),
        ("width=device-width, initial-scale=1, maximum-scale=1.0", "Viewport may restrict zoom"),
        ("width=device-width, initial-scale=1", "Mobile viewport declaration"),
    ],
)
def test_viewport_checks_identify_common_mobile_misconfigurations(viewport, expected_title):
    meta = f'<meta name="viewport" content="{viewport}">' if viewport else ""
    findings = audit_checks.inspect_homepage(
        f"<html><head>{meta}</head><body><h1>Shop</h1></body></html>",
        "https://shop.example/",
        {},
    )
    assert any(f.title == expected_title for f in findings)

def test_robots_directive_summary_counts_rules_without_claiming_full_validation():
    findings = audit_checks.inspect_discovery_contents(
        "robots_txt",
        """User-agent: *
Disallow: /admin/
Allow: /products/
Sitemap: https://shop.example/sitemap.xml
""",
        "https://shop.example/robots.txt",
    )
    assert len(findings) == 1
    assert findings[0].status == "verified"
    assert "1 User-agent" in findings[0].evidence
    assert "1 Allow" in findings[0].evidence
    assert "1 Disallow" in findings[0].evidence
def test_sitemap_parser_flags_malformed_xml_and_invalid_locations():
    malformed = audit_checks.inspect_discovery_contents(
        "sitemap_xml", "<urlset><url>", "https://shop.example/sitemap.xml"
    )[0]
    assert malformed.status == "verified"
    assert "not well-formed XML" in malformed.evidence

    invalid = audit_checks.inspect_discovery_contents(
        "sitemap_xml",
        "<urlset><url><loc>/relative-path</loc></url></urlset>",
        "https://shop.example/sitemap.xml",
    )[0]
    assert invalid.status == "manual_review_required"
    assert "without an absolute HTTP(S) URL: 1" in invalid.evidence


def test_sitemap_parser_handles_malformed_authorities_and_invalid_ports():
    finding = audit_checks.inspect_discovery_contents(
        "sitemap_xml",
        "<urlset>"
        "<url><loc>https://shop.example:99999/products/one</loc></url>"
        "<url><loc>https://[broken-ipv6/products/two</loc></url>"
        "</urlset>",
        "https://shop.example/sitemap.xml",
    )[0]
    assert finding.status == "manual_review_required"
    assert "entries without an absolute HTTP(S) URL: 2" in finding.evidence


def test_sitemap_parser_accepts_basic_urlset():
    finding = audit_checks.inspect_discovery_contents(
        "sitemap_xml",
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://shop.example/product/1</loc></url></urlset>',
        "https://shop.example/sitemap.xml",
    )[0]
    assert finding.status == "verified"
    assert "Root element: urlset" in finding.evidence
    assert "loc entries: 1" in finding.evidence


@pytest.mark.asyncio
async def test_safe_get_stops_after_redirect_limit():
    client = FakeSession(lambda url: FakeResponse(302, {"Location": "/again"}))
    with pytest.raises(ValueError, match="redirect limit"):
        await audit_checks._safe_get(client, "https://shop.example/")
    assert len(client.urls) == audit_checks.MAX_REDIRECTS + 1


@pytest.mark.asyncio
async def test_safe_get_rejects_oversized_content_length_before_reading_body():
    client = FakeSession(lambda url: FakeResponse(
        200, {"Content-Length": str(audit_checks.MAX_RESPONSE_BYTES + 1)}, ""
    ))
    with pytest.raises(ValueError, match="1 MB size limit"):
        await audit_checks._safe_get(client, "https://shop.example/")


@pytest.mark.asyncio
async def test_public_resolver_rejects_mixed_public_and_private_dns_answers(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, **kwargs):
            return [
                (audit_checks.socket.AF_INET, audit_checks.socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)),
                (audit_checks.socket.AF_INET, audit_checks.socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            ]

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(OSError, match="private or non-public"):
        await audit_checks.PublicOnlyResolver().resolve("mixed.example", 443)


@pytest.mark.asyncio
async def test_public_resolver_rejects_empty_dns_answer(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, **kwargs):
            return []

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(OSError, match="private or non-public"):
        await audit_checks.PublicOnlyResolver().resolve("empty.example", 443)


@pytest.mark.asyncio
@pytest.mark.parametrize("content_length", ["unknown", "-1", "1.5"])
async def test_safe_get_rejects_malformed_or_negative_content_length(content_length):
    client = FakeSession(lambda url: FakeResponse(
        200, {"Content-Length": content_length}, "small body"
    ))
    with pytest.raises(ValueError, match="invalid Content-Length"):
        await audit_checks._safe_get(client, "https://shop.example/")


@pytest.mark.asyncio
async def test_safe_get_rejects_streamed_body_over_limit_even_without_content_length():
    response = FakeResponse(200, {}, "x" * (audit_checks.MAX_RESPONSE_BYTES + 1))
    client = FakeSession(lambda url: response)
    with pytest.raises(ValueError, match="1 MB size limit"):
        await audit_checks._safe_get(client, "https://shop.example/")


@pytest.mark.parametrize(
    "target",
    [
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[fe80::1]/",
    ],
)
def test_normalize_target_rejects_non_public_ipv4_ipv6_and_obfuscated_loopback(target):
    with pytest.raises(ValueError):
        audit_checks.normalize_target(target)


@pytest.mark.asyncio
async def test_public_resolver_rejects_dns_resolution_failure(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, **kwargs):
            raise audit_checks.socket.gaierror("temporary resolution failure")

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(OSError, match="Could not resolve target host"):
        await audit_checks.PublicOnlyResolver().resolve("dns-failure.example", 443)


@pytest.mark.asyncio
async def test_safe_get_rejects_redirect_with_multiple_trailing_host_dots():
    client = FakeSession(lambda url: FakeResponse(
        302, {"Location": "https://shop.example../admin"}
    ))
    with pytest.raises(ValueError, match="malformed hostname"):
        await audit_checks._safe_get(
            client, "https://shop.example/", allowed_origin="https://shop.example/"
        )
    assert len(client.urls) == 1


@pytest.mark.asyncio
async def test_safe_get_rejects_redirect_with_embedded_credentials():
    client = FakeSession(lambda url: FakeResponse(
        302, {"Location": "https://user:pass@public.example/private"}
    ))
    with pytest.raises(ValueError, match="embedded credentials"):
        await audit_checks._safe_get(client, "https://shop.example/")
    assert len(client.urls) == 1


@pytest.mark.asyncio
async def test_safe_get_rejects_redirect_to_unsupported_port():
    client = FakeSession(lambda url: FakeResponse(
        302, {"Location": "https://public.example:8443/admin"}
    ))
    with pytest.raises(ValueError, match="Non-standard ports"):
        await audit_checks._safe_get(client, "https://shop.example/")
    assert len(client.urls) == 1


@pytest.mark.asyncio
async def test_safe_get_rejects_redirect_to_non_http_scheme():
    client = FakeSession(lambda url: FakeResponse(
        302, {"Location": "file:///etc/passwd"}
    ))
    with pytest.raises(ValueError, match="Only public HTTP and HTTPS"):
        await audit_checks._safe_get(client, "https://shop.example/")
    assert len(client.urls) == 1

@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["0x7f000001", "2130706433", "0177.0.0.1", "127.1"])
async def test_public_resolver_rejects_obfuscated_loopback_dns_result(host, monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, **kwargs):
            return [(audit_checks.socket.AF_INET, audit_checks.socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(OSError, match="private or non-public"):
        await audit_checks.PublicOnlyResolver().resolve(host, 443)




@pytest.mark.asyncio
async def test_safe_get_preserves_multiple_x_robots_tag_headers():
    class MultiValueHeaders(dict):
        def getall(self, name, default=None):
            if name.lower() == "x-robots-tag":
                return ["index, follow", "noindex"]
            return default or []

    client = FakeSession(lambda url: FakeResponse(
        200, MultiValueHeaders({"Content-Type": "text/html", "X-Robots-Tag": "index, follow"}),
        "<html></html>",
    ))
    status, _, headers, _ = await audit_checks._safe_get(client, "https://shop.example/")

    assert status == 200
    assert headers["x-robots-tag"] == "index, follow, noindex"


@pytest.mark.asyncio
async def test_safe_get_preserves_multiple_set_cookie_headers():
    class MultiValueHeaders(dict):
        def getall(self, name, default=None):
            if name.lower() == "set-cookie":
                return [
                    "session=redacted; Path=/; Secure; HttpOnly; SameSite=Lax",
                    "analytics=redacted; Path=/; SameSite=Lax",
                ]
            return default or []

    client = FakeSession(lambda url: FakeResponse(
        200, MultiValueHeaders({
            "Content-Type": "text/html",
            "Set-Cookie": "session=redacted; Path=/; Secure; HttpOnly; SameSite=Lax",
        }), "<html></html>",
    ))
    status, _, headers, _ = await audit_checks._safe_get(client, "https://shop.example/")

    assert status == 200
    assert "analytics=redacted" in headers["set-cookie"]
    assert "session=redacted" in headers["set-cookie"]


def test_present_homepage_elements_do_not_recommend_adding_them_again():
    html = (
        '<html><head><title>Example Store</title>'
        '<meta name="description" content="A useful store description">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '</head><body><h1>Example Store</h1></body></html>'
    )
    findings = audit_checks.inspect_homepage(
        html, "https://shop.example/", {"content-type": "text/html"}
    )
    by_title = {finding.title: finding for finding in findings}

    assert "Add a unique, descriptive title" not in by_title["Page title"].recommendation
    assert "Add a concise, page-specific meta description" not in by_title["Meta description"].recommendation
    assert "Keep the title accurate" in by_title["Page title"].recommendation
    assert "Keep the description accurate" in by_title["Meta description"].recommendation


def test_homepage_reports_duplicate_title_elements():
    findings = audit_checks.inspect_homepage(
        '<html><head><title>First title</title><title>Second title</title></head>'
        '<body><h1>Shop</h1></body></html>',
        "https://shop.example/",
        {},
    )
    finding = next(item for item in findings if item.title == "Multiple title elements")
    assert finding.status == "verified"
    assert finding.severity == "medium"
    assert "Found 2 title elements" in finding.evidence
    assert finding.verification_steps


@pytest.mark.parametrize(
    ("descriptions", "expected_empty"),
    [
        ('<meta name="description" content="First"><meta name="description" content="Second">', 0),
        ('<meta name="description" content="Useful"><meta name="description" content="">', 1),
    ],
)
def test_homepage_reports_duplicate_meta_descriptions(descriptions, expected_empty):
    findings = audit_checks.inspect_homepage(
        f"<html><head>{descriptions}</head><body><h1>Shop</h1></body></html>",
        "https://shop.example/",
        {},
    )
    finding = next(item for item in findings if item.title == "Multiple meta description elements")
    assert finding.status == "verified"
    assert f"{expected_empty} empty element(s)" in finding.evidence
    assert finding.recommendation
    assert finding.verification_steps


def test_single_meta_description_does_not_trigger_duplicate_finding():
    findings = audit_checks.inspect_homepage(
        '<html><head><meta name="description" content="Useful description"></head>'
        '<body><h1>Shop</h1></body></html>',
        "https://shop.example/",
        {},
    )
    assert not any(item.title == "Multiple meta description elements" for item in findings)


@pytest.mark.parametrize(
    ("html", "headers", "expected_source"),
    [
        (
            '<html><head><meta name="robots" content="index, noindex"></head><body><h1>Shop</h1></body></html>',
            {},
            "meta name=robots",
        ),
        (
            '<html><head></head><body><h1>Shop</h1></body></html>',
            {"x-robots-tag": "index, follow, noindex"},
            "X-Robots-Tag response header",
        ),
        (
            '<html><head><meta name="robots" content="index, follow"></head><body><h1>Shop</h1></body></html>',
            {"x-robots-tag": "index, follow"},
            None,
        ),
    ],
)
def test_homepage_noindex_detection_uses_explicit_directives(html, headers, expected_source):
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", headers)
    noindex = [item for item in findings if item.title == "Homepage has a noindex directive"]
    if expected_source is None:
        assert noindex == []
    else:
        assert len(noindex) == 1
        assert noindex[0].status == "verified"
        assert expected_source in noindex[0].evidence
        assert "may be intentional" in noindex[0].explanation
        assert noindex[0].verification_steps



def test_homepage_reports_duplicate_meta_robots_elements():
    html = (
        '<html><head><meta name="robots" content="index, follow">'
        '<meta name="robots" content="noindex"></head><body><h1>Shop</h1></body></html>'
    )
    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    duplicate = next(item for item in findings if item.title == "Multiple meta robots elements")
    noindex = next(item for item in findings if item.title == "Homepage has a noindex directive")
    assert duplicate.status == "verified"
    assert duplicate.severity == "medium"
    assert "Found 2 meta name=robots elements" in duplicate.evidence
    assert duplicate.verification_steps
    assert "may be intentional" in noindex.explanation


def test_single_meta_robots_element_does_not_trigger_duplicate_finding():
    findings = audit_checks.inspect_homepage(
        '<html><head><meta name="robots" content="index, follow"></head><body><h1>Shop</h1></body></html>',
        "https://shop.example/",
        {},
    )
    assert not any(item.title == "Multiple meta robots elements" for item in findings)


@pytest.mark.parametrize(
    ("robots", "should_flag"),
    [
        ("User-agent: *\nDisallow: /\n", True),
        ("User-agent: *\nDisallow: /private/\n", False),
        ("User-agent: ExampleBot\nDisallow: /\n", False),
        ("User-agent: *\nAllow: /\nDisallow: /private/\n", False),
        ("User-agent: Googlebot\nDisallow: /tmp/\nUser-agent: *\nDisallow: /\n", True),
    ],
)
def test_robots_txt_detects_wildcard_full_site_block(robots, should_flag):
    findings = audit_checks.inspect_discovery_contents(
        "robots_txt", robots, "https://shop.example/robots.txt"
    )
    matches = [item for item in findings if item.title == "robots.txt may block the entire site"]
    assert bool(matches) is should_flag
    if should_flag:
        assert matches[0].severity == "high"
        assert matches[0].source_url == "https://shop.example/robots.txt"
        assert "may be intentional" in matches[0].explanation
        assert matches[0].verification_steps


def test_sitemap_seed_extraction_keeps_only_valid_same_origin_urls():
    xml = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<url><loc>https://shop.example/products/one</loc></url>'
        '<url><loc>https://other.example/products/two</loc></url>'
        '<url><loc>http://127.0.0.1/private</loc></url>'
        '<url><loc>https://shop.example/products/one</loc></url>'
        '</urlset>'
    )
    urls, limitations = audit_checks.extract_same_origin_sitemap_urls(
        xml, "https://shop.example/sitemap.xml", "https://shop.example/"
    )
    assert urls == ["https://shop.example/products/one"]
    assert any("another origin" in item for item in limitations)
    assert any("valid supported public" in item for item in limitations)


def test_sitemap_seed_extraction_reports_invalid_xml_and_sitemap_index():
    urls, limitations = audit_checks.extract_same_origin_sitemap_urls(
        "<urlset><url>", "https://shop.example/sitemap.xml", "https://shop.example/"
    )
    assert urls == []
    assert any("invalid" in item for item in limitations)

    urls, limitations = audit_checks.extract_same_origin_sitemap_urls(
        '<sitemapindex><sitemap><loc>https://shop.example/nested.xml</loc></sitemap></sitemapindex>',
        "https://shop.example/sitemap.xml", "https://shop.example/"
    )
    assert urls == []
    assert any("sitemap index" in item for item in limitations)


def test_sitemap_reports_duplicate_exact_loc_entries():
    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<url><loc>https://shop.example/products/widget</loc></url>'
        '<url><loc>https://shop.example/products/widget</loc></url>'
        '<url><loc>https://shop.example/products/other</loc></url>'
        '</urlset>'
    )
    findings = audit_checks.inspect_discovery_contents(
        "sitemap_xml", sitemap, "https://shop.example/sitemap.xml"
    )
    duplicate = next(item for item in findings if item.title == "Duplicate URLs in sitemap")
    assert duplicate.status == "verified"
    assert duplicate.severity == "low"
    assert "Found 1 duplicate" in duplicate.evidence
    assert duplicate.source_url == "https://shop.example/sitemap.xml"
    assert duplicate.verification_steps


def test_sitemap_does_not_report_unique_loc_entries_as_duplicates():
    sitemap = (
        '<urlset><url><loc>https://shop.example/a</loc></url>'
        '<url><loc>https://shop.example/b</loc></url></urlset>'
    )
    findings = audit_checks.inspect_discovery_contents(
        "sitemap_xml", sitemap, "https://shop.example/sitemap.xml"
    )
    assert not any(item.title == "Duplicate URLs in sitemap" for item in findings)


def test_aggregate_offer_price_range_is_accepted_without_scalar_price():
    html = '''<html><head><script type="application/ld+json">
    {"@type":"Product","name":"Widget","offers":{"@type":"AggregateOffer",
    "lowPrice":"10.00","highPrice":"25.00","priceCurrency":"USD",
    "availability":"https://schema.org/InStock"}}
    </script></head><body><h1>Widget</h1></body></html>'''
    findings = audit_checks.inspect_homepage(html, "https://shop.example/widget", {})
    assert not any(item.title == "Product offers missing price" for item in findings)
    assert not any(item.title == "Aggregate product offer has an invalid price range" for item in findings)


def test_aggregate_offer_flags_low_price_above_high_price():
    html = '''<html><head><script type="application/ld+json">
    {"@type":"Product","name":"Widget","offers":{"@type":"AggregateOffer",
    "lowPrice":"30","highPrice":"20","priceCurrency":"USD",
    "availability":"https://schema.org/InStock"}}
    </script></head><body><h1>Widget</h1></body></html>'''
    findings = audit_checks.inspect_homepage(html, "https://shop.example/widget", {})
    finding = next(item for item in findings if item.title == "Aggregate product offer has an invalid price range")
    assert finding.status == "verified"
    assert finding.severity == "medium"
    assert finding.verification_steps

@pytest.mark.parametrize(
    ("image_html", "expected_title"),
    [
        ('<img src="/product.jpg">', "Images missing alt attributes"),
        ('<img src="/product.jpg" alt="">', "Images have empty alt text"),
    ],
)
def test_homepage_reports_image_alt_issues_with_distinct_findings(image_html, expected_title):
    findings = audit_checks.inspect_homepage(
        f"<html><head><title>Shop</title></head><body>{image_html}</body></html>",
        "https://shop.example/",
        {},
    )
    matching = [item for item in findings if item.title == expected_title]
    assert len(matching) == 1
    assert matching[0].status == "verified"
    assert matching[0].verification_steps
    other_title = (
        "Images have empty alt text"
        if expected_title == "Images missing alt attributes"
        else "Images missing alt attributes"
    )
    assert not any(item.title == other_title for item in findings)


def test_homepage_does_not_flag_images_with_descriptive_alt_text():
    findings = audit_checks.inspect_homepage(
        '<html><head><title>Shop</title></head><body><img src="/product.jpg" alt="Blue cotton shirt"></body></html>',
        "https://shop.example/",
        {},
    )
    assert not any(item.title in {
        "Images missing alt attributes", "Images have empty alt text"
    } for item in findings)




@pytest.mark.parametrize(
    ("aggregate_rating", "should_flag"),
    [
        ({"@type": "AggregateRating", "ratingValue": "4.7", "reviewCount": 120}, False),
        ({"@type": "AggregateRating", "ratingValue": "6", "bestRating": "5", "worstRating": "1"}, True),
        ({"@type": "AggregateRating", "ratingValue": "not-a-number", "reviewCount": 12}, True),
        ({"@type": "AggregateRating", "ratingValue": "4.5", "reviewCount": -2}, True),
        ({"@type": "AggregateRating", "ratingValue": "4.5", "reviewCount": 0}, True),
        ({"@type": "AggregateRating", "ratingValue": "4.5", "bestRating": "five"}, True),
        ({"@type": "AggregateRating", "ratingValue": "2", "bestRating": "1", "worstRating": "5"}, True),
    ],
)
def test_product_aggregate_rating_checks_numeric_shape_and_bounds(aggregate_rating, should_flag):
    import json

    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Example item",
        "aggregateRating": aggregate_rating,
    }
    findings = audit_checks.inspect_homepage(
        f'<html><head><script type="application/ld+json">{json.dumps(product)}</script></head><body><h1>Example item</h1></body></html>',
        "https://shop.example/product",
        {},
    )
    matches = [
        finding for finding in findings
        if finding.title == "Product aggregate rating needs review"
    ]
    assert bool(matches) is should_flag
    if matches:
        assert matches[0].category == "structured_data"
        assert matches[0].status == "verified"
        assert matches[0].source_url == "https://shop.example/product"
        assert "cannot confirm that reviews are genuine" in matches[0].explanation
        assert matches[0].verification_steps



def test_homepage_outcomes_record_explicit_pass_and_issue_states_with_evidence():
    html = """
    <html lang="en"><head><title>Example shop</title>
    <meta name="description" content="Shop products">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta charset="utf-8"></head>
    <body><main><h1>Products</h1></main></body></html>
    """
    outcomes = audit_checks.record_homepage_outcomes(
        html,
        "https://shop.example/",
        {"content-type": "text/html; charset=utf-8"},
        "2026-10-24T00:00:00+00:00",
    )
    by_id = {item.check_id: item for item in outcomes}
    assert len(by_id) >= 16  # New check IDs may be added without breaking existing coverage
    assert by_id["html.images_alt_attribute"].outcome == "pass"
    assert by_id["html.images_empty_alt_attribute"].outcome == "pass"
    assert by_id["html.title_present"].outcome == "pass"
    assert by_id["html.meta_description_present"].outcome == "pass"
    assert by_id["html.document_language"].outcome == "pass"
    assert by_id["html.charset_declared"].outcome == "pass"
    assert all(item.page_url == "https://shop.example/" for item in outcomes)
    assert all(item.observed_at_utc == "2026-10-24T00:00:00+00:00" for item in outcomes)
    assert all(item.method and item.evidence and item.evidence_ref for item in outcomes)


def test_duplicate_title_description_and_h1_outcomes_are_warnings():
    html = """
    <html lang="en"><head>
    <title>One</title><title>Two</title>
    <meta name="description" content="First">
    <meta name="description" content="Second">
    </head><body><h1>First</h1><h1>Second</h1></body></html>
    """
    outcomes = audit_checks.record_homepage_outcomes(
        html, "https://shop.example/duplicates", {},
        "2026-10-25T00:00:00+00:00",
    )
    by_id = {item.check_id: item for item in outcomes}
    assert by_id["html.title_count"].outcome == "warning"
    assert by_id["html.meta_description_count"].outcome == "warning"
    assert by_id["html.meta_description_content"].outcome == "pass"
    assert by_id["html.h1_count"].outcome == "warning"
    assert "does not assess snippet selection" in by_id["html.meta_description_count"].evidence


def test_empty_meta_description_content_is_distinguished_from_missing_declaration():
    outcomes = audit_checks.record_homepage_outcomes(
        '<html><head><meta name="description" content=""></head><body></body></html>',
        "https://shop.example/empty-description", {},
        "2026-10-25T00:00:00+00:00",
    )
    by_id = {item.check_id: item for item in outcomes}
    assert by_id["html.meta_description_present"].outcome == "issue"
    assert by_id["html.meta_description_content"].outcome == "issue"
    assert "empty declaration count: 1" in by_id["html.meta_description_content"].evidence


def test_homepage_outcomes_record_issue_instead_of_inferring_pass_from_missing_elements():
    outcomes = audit_checks.record_homepage_outcomes(
        "<html><head></head><body><p>Shop</p></body></html>",
        "https://shop.example/",
        {"content-type": "text/html"},
        "2026-10-24T00:00:00+00:00",
    )
    by_id = {item.check_id: item for item in outcomes}
    assert by_id["html.title_present"].outcome == "issue"
    assert by_id["html.meta_description_present"].outcome == "issue"
    assert by_id["html.h1_present"].outcome == "issue"
    assert by_id["html.viewport_present"].outcome == "issue"



def test_homepage_outcome_does_not_pass_for_only_empty_h1_elements():
    outcomes = audit_checks.record_homepage_outcomes(
        "<html lang='en'><head><title>Shop</title></head><body><h1>   </h1></body></html>",
        "https://shop.example/",
        {"content-type": "text/html; charset=utf-8"},
        "2026-10-24T00:00:00+00:00",
    )
    h1_outcome = next(item for item in outcomes if item.check_id == "html.h1_present")
    assert h1_outcome.outcome == "issue"
    assert "empty H1 count: 1" in h1_outcome.evidence



@pytest.mark.parametrize(
    ("jsonld", "expected"),
    [
        ('{"@type":"Product","name":"Widget"}', "pass"),
        ('{"@type":"Product",', "issue"),
    ],
)
def test_homepage_outcomes_record_jsonld_parseability(jsonld, expected):
    html = (
        "<html><head><title>Shop</title>"
        '<script type="application/ld+json">' + jsonld + "</script>"
        "</head><body><h1>Shop</h1></body></html>"
    )
    outcomes = audit_checks.record_homepage_outcomes(
        html,
        "https://shop.example/",
        {"content-type": "text/html; charset=utf-8"},
        "2026-10-25T00:00:00+00:00",
    )
    outcome = next(item for item in outcomes if item.check_id == "structured_data.jsonld_parseability")
    assert outcome.outcome == expected
    assert "JSON-LD script blocks: 1" in outcome.evidence
    assert outcome.method
    assert outcome.evidence_ref



def test_crawl_applies_one_global_discovery_budget_to_sitemap_and_homepage_links(monkeypatch):
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        return 404, "not found", {"content-type": "text/plain"}, url

    monkeypatch.setattr(audit_checks, "_safe_get", fake_safe_get)
    sitemap_seeds = [f"https://shop.example/sitemap/{index}" for index in range(250)]
    homepage_links = "".join(
        f'<a href="/product/{index}">Product</a>' for index in range(250)
    )
    checked, findings, limitations = asyncio.run(audit_checks.crawl_same_origin_pages(
        client=object(),
        homepage_url="https://shop.example/",
        homepage_html=f"<html><body>{homepage_links}</body></html>",
        max_pages=300,
        seed_urls=sitemap_seeds,
    ))

    # The homepage counts as one of the 250 admitted URLs, leaving 249
    # discovery slots. Sitemap seeds retain priority over homepage links.
    assert len(requested) == audit_checks.MAX_DISCOVERED_LINKS - 1
    assert requested == sitemap_seeds[:audit_checks.MAX_DISCOVERED_LINKS - 1]
    assert any("discovery was capped at 250 total URLs" in item for item in limitations)


def test_sitemap_seed_http_failure_records_explicit_url_status(monkeypatch):
    async def fake_safe_get(client, url, allowed_origin=None):
        return 404, "not found", {"content-type": "text/plain"}, url

    monkeypatch.setattr(audit_checks, "_safe_get", fake_safe_get)
    outcomes = []
    checked, findings, limitations = asyncio.run(audit_checks.crawl_same_origin_pages(
        client=object(),
        homepage_url="https://shop.example/",
        homepage_html="<html><head></head><body><h1>Shop</h1></body></html>",
        max_pages=3,
        seed_urls=["https://shop.example/products/missing"],
        outcome_records=outcomes,
    ))
    status_outcome = next(item for item in outcomes if item.check_id == "discovery.sitemap_xml.listed_url_status")
    assert status_outcome.outcome == "issue"
    assert status_outcome.page_url == "https://shop.example/products/missing"
    assert any(item.title == "Sitemap-listed URL returned a non-success HTTP status" for item in findings)



def test_empty_image_alt_is_warning_not_automatic_accessibility_failure():
    outcomes = audit_checks.record_homepage_outcomes(
        '<html lang="en"><head><title>Shop</title></head><body><img src="/decorative.svg" alt=""></body></html>',
        "https://shop.example/",
        {"content-type": "text/html; charset=utf-8"},
        "2026-10-25T00:00:00+00:00",
    )
    outcome = next(item for item in outcomes if item.check_id == "html.images_empty_alt_attribute")
    assert outcome.outcome == "warning"
    assert "context is needed" in outcome.evidence



@pytest.mark.parametrize(
    ("canonical_markup", "expected"),
    [
        ('<link rel="canonical" href="https://shop.example/product">', "pass"),
        ('<link rel="canonical" href="javascript:alert(1)">', "issue"),
        ('<link rel="canonical" href="/one"><link rel="canonical" href="/two">', "issue"),
        ("", "warning"),
    ],
)
def test_canonical_declaration_outcomes_are_conservative(canonical_markup, expected):
    html = f'<html lang="en"><head><title>Shop</title>{canonical_markup}</head><body></body></html>'
    outcomes = audit_checks.record_homepage_outcomes(
        html,
        "https://shop.example/product",
        {"content-type": "text/html; charset=utf-8"},
        "2026-10-25T00:00:00+00:00",
    )
    outcome = next(item for item in outcomes if item.check_id == "html.canonical_declaration")
    assert outcome.outcome == expected
    assert outcome.method == "bounded static HTML source inspection"
    assert outcome.evidence_ref



@pytest.mark.parametrize(
    ("viewport", "expected"),
    [
        ("width=device-width, initial-scale=1", "pass"),
        ("width=980, initial-scale=1", "warning"),
        ("width=device-width", "warning"),
        ("", "not_assessed"),
    ],
)
def test_viewport_configuration_outcome_is_separate_from_responsive_testing(viewport, expected):
    html = f'<html lang="en"><head><title>Shop</title><meta name="viewport" content="{viewport}"></head><body></body></html>'
    outcomes = audit_checks.record_homepage_outcomes(
        html,
        "https://shop.example/",
        {"content-type": "text/html; charset=utf-8"},
        "2026-10-25T00:00:00+00:00",
    )
    outcome = next(item for item in outcomes if item.check_id == "mobile.viewport_configuration")
    assert outcome.outcome == expected
    assert "does not test rendered responsiveness" in outcome.evidence



@pytest.mark.parametrize(
    ("markup", "headers", "expected"),
    [
        ('<meta name="robots" content="noindex,follow">', {"content-type": "text/html; charset=utf-8"}, "warning"),
        ("", {"content-type": "text/html; charset=utf-8", "x-robots-tag": "noindex"}, "warning"),
        ('<meta name="robots" content="index,follow">', {"content-type": "text/html; charset=utf-8"}, "pass"),
    ],
)
def test_indexing_signal_outcome_includes_meta_and_response_header(markup, headers, expected):
    html = f'<html lang="en"><head><title>Shop</title>{markup}</head><body></body></html>'
    outcomes = audit_checks.record_homepage_outcomes(
        html,
        "https://shop.example/",
        headers,
        "2026-10-25T00:00:00+00:00",
    )
    outcome = next(item for item in outcomes if item.check_id == "html.meta_robots_noindex")
    assert outcome.outcome == expected
    assert "not proof of actual search-engine index status" in outcome.evidence



def test_homepage_flags_unsafe_link_schemes_without_echoing_destinations():
    html = """
    <html><head><title>Shop</title></head><body>
      <a href="javascript:runSomething()">Action</a>
      <a href="https://user:secret@example.com/path?token=private">External</a>
      <a href="https://shop.example/products/1">Product</a>
    </body></html>
    """
    findings = audit_checks.inspect_homepage(
        html,
        "https://shop.example/",
        {"content-type": "text/html; charset=utf-8"},
    )
    finding = next(item for item in findings if item.title == "Link destinations need source-level review")
    assert finding.status == "manual_review_required"
    assert "1 script/data/file scheme target(s)" in finding.evidence
    assert "1 HTTP(S) target(s) containing URL credentials" in finding.evidence
    assert "secret" not in finding.evidence
    assert "token=private" not in finding.evidence



@pytest.mark.parametrize(
    ("rel", "should_flag"),
    [
        ("", True),
        ("nofollow", True),
        ("noopener", False),
        ("noreferrer", False),
        ("nofollow noopener", False),
    ],
)
def test_homepage_reviews_target_blank_opener_isolation(rel, should_flag):
    rel_attribute = f' rel="{rel}"' if rel else ""
    html = (
        "<html lang=\"en\"><head><title>Shop</title></head><body>"
        f'<a href="https://partner.example/" target="_blank"{rel_attribute}>Partner</a>'
        "</body></html>"
    )
    findings = audit_checks.inspect_homepage(
        html, "https://shop.example/", {"content-type": "text/html"}
    )
    matches = [
        item for item in findings
        if item.title == "New-tab links lack explicit opener isolation"
    ]
    assert bool(matches) is should_flag
    if matches:
        assert matches[0].status == "manual_review_required"
        assert "1 anchor link(s)" in matches[0].evidence
        assert "partner.example" not in matches[0].evidence


def test_page_parser_bounds_retained_anchor_details_but_counts_all_links():
    html = (
        '<html lang="en"><head><title>Shop</title></head><body>'
        + ''.join(f'<a href="/product/{index}">Product</a>' for index in range(750))
        + '</body></html>'
    )
    parser = audit_checks._PageParser()
    parser.feed(html)

    assert parser.links == 750
    assert len(parser.link_hrefs) == 500
    assert len(parser.link_attributes) == 500
    assert parser.link_hrefs[0] == '/product/0'
    assert parser.link_hrefs[-1] == '/product/499'


@pytest.mark.asyncio
async def test_public_resolver_rejects_excessive_dns_address_fanout(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, family, type):
            return [
                (2, 1, 6, "", (f"8.8.{index // 250}.{index % 250 + 1}", port))
                for index in range(audit_checks.MAX_DNS_ADDRESSES + 1)
            ]

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(OSError, match="more than 32 DNS addresses"):
        await audit_checks.PublicOnlyResolver().resolve("shop.example", 443)


@pytest.mark.asyncio
async def test_public_resolver_rejects_malformed_dns_address_records(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, family, type):
            return [(2, 1, 6, "", ("not-an-ip-address", port))]

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(OSError, match="invalid DNS address record"):
        await audit_checks.PublicOnlyResolver().resolve("shop.example", 443)


@pytest.mark.asyncio
async def test_public_resolver_deduplicates_dns_addresses_before_returning(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, family, type):
            return [
                (2, 1, 6, "", ("8.8.8.8", port)),
                (2, 1, 6, "", ("8.8.8.8", port)),
            ]

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    resolved = await audit_checks.PublicOnlyResolver().resolve("shop.example", 443)
    assert [item["host"] for item in resolved] == ["8.8.8.8"]


def test_sitemap_seed_extraction_rejects_unsafe_xml_entity_declarations():
    xml = (
        '<!DOCTYPE urlset [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<urlset><url><loc>&xxe;</loc></url></urlset>'
    )
    urls, limitations = audit_checks.extract_same_origin_sitemap_urls(
        xml, "https://shop.example/sitemap.xml", "https://shop.example/"
    )
    assert urls == []
    assert any("unsafe XML constructs" in item for item in limitations)


def test_jsonld_object_walker_handles_deeply_nested_values_without_python_recursion():
    nested = {"@type": "Product", "name": "Deep product"}
    for _ in range(1500):
        nested = {"nested": nested}

    entities = list(audit_checks._iter_jsonld_objects(nested))
    assert any(entity.get("@type") == "Product" for entity in entities)


def test_nested_jsonld_product_entities_are_discovered_for_homepage_findings_and_outcomes():
    import json

    product = {
        "@type": "https://schema.org/Product",
        "name": "Nested Widget",
        "description": "A product nested as the main entity.",
        "image": "https://shop.example/widget.jpg",
        "sku": "WIDGET-1",
        "offers": {
            "@type": "https://schema.org/Offer",
            "price": "19.99",
            "priceCurrency": "USD",
            "availability": "https://schema.org/InStock",
        },
    }
    payload = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "mainEntity": product,
        "publisher": {"@type": "Organization", "name": "Example Store"},
    }
    html = (
        "<html lang='en'><head><title>Nested product</title>"
        f"<script type='application/ld+json'>{json.dumps(payload)}</script>"
        "</head><body><main><h1>Nested product</h1></main></body></html>"
    )

    findings = audit_checks.inspect_homepage(html, "https://shop.example/", {})
    assert not any(
        finding.title == "Product structured data missing name"
        for finding in findings
    )

    outcomes = {
        item.check_id: item
        for item in audit_checks.record_homepage_outcomes(
            html,
            "https://shop.example/",
            {"content-type": "text/html; charset=utf-8"},
            "2026-11-04T00:00:00+00:00",
        )
    }
    assert outcomes["structured_data.product_name"].outcome == "pass"
    assert outcomes["structured_data.product_description"].outcome == "pass"
    assert outcomes["structured_data.product_image"].outcome == "pass"
    assert outcomes["structured_data.product_identifiers"].outcome == "pass"
    assert outcomes["structured_data.offer_price"].outcome == "pass"
    assert outcomes["structured_data.offer_currency"].outcome == "pass"
    assert outcomes["structured_data.offer_availability"].outcome == "pass"
    assert outcomes["structured_data.organization_markup"].outcome == "pass"


def test_nested_productgroup_entities_are_discovered_inside_jsonld_item_lists():
    import json

    payload = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "itemListElement": [{
            "@type": "ListItem",
            "item": {
                "@type": "ProductGroup",
                "name": "Widget family",
                "hasVariant": [{
                    "@type": "Product",
                    "name": "Widget blue",
                    "@id": "https://shop.example/widget-blue",
                }],
            },
        }],
    }
    html = (
        "<html lang='en'><head><title>Catalog</title>"
        f"<script type='application/ld+json'>{json.dumps(payload)}</script>"
        "</head><body><main><h1>Catalog</h1></main></body></html>"
    )
    outcomes = {
        item.check_id: item
        for item in audit_checks.record_homepage_outcomes(
            html,
            "https://shop.example/",
            {},
            "2026-11-04T00:00:00+00:00",
        )
    }
    assert outcomes["structured_data.product_group_variants"].outcome == "pass"
    assert "ProductGroup entities: 1" in outcomes["structured_data.product_group_variants"].evidence


@pytest.mark.asyncio
async def test_public_resolver_rejects_excessive_unique_dns_answers(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, **kwargs):
            return [
                (audit_checks.socket.AF_INET, audit_checks.socket.SOCK_STREAM, 6, "", (f"8.8.8.{index}", port))
                for index in range(1, audit_checks.MAX_DNS_ADDRESSES + 2)
            ]

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(OSError, match=f"more than {audit_checks.MAX_DNS_ADDRESSES} DNS addresses"):
        await audit_checks.PublicOnlyResolver().resolve("many-addresses.example", 443)


@pytest.mark.asyncio
async def test_public_resolver_deduplicates_dns_answers_before_applying_cap(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, host, port, **kwargs):
            return [
                (audit_checks.socket.AF_INET, audit_checks.socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)),
                (audit_checks.socket.AF_INET, audit_checks.socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)),
            ]

    monkeypatch.setattr(audit_checks.asyncio, "get_running_loop", lambda: FakeLoop())
    result = await audit_checks.PublicOnlyResolver().resolve("duplicate-address.example", 443)
    assert len(result) == 1
    assert result[0]["host"] == "8.8.8.8"
