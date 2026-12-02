from __future__ import annotations

import pytest

import crawl_checks


class FakeClientSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
async def test_sitemap_discovered_url_status_is_recorded_without_claiming_indexing(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<url><loc>https://shop.example/products/missing</loc></url>'
        '</urlset>'
    )

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url in {"https://shop.example/robots.txt", "https://shop.example/llms.txt"}:
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            return 200, sitemap, {"content-type": "application/xml"}, url
        if url == "https://shop.example/products/missing":
            return 404, "", {"content-type": "text/html"}, url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    findings, checked, _ = await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/", outcome_records=outcomes
    )

    outcome = next(item for item in outcomes if item.check_id == "sitemap.discovered_url_status")
    assert outcome.outcome == "issue"
    assert outcome.page_url == "https://shop.example/products/missing"
    assert "HTTP 404" in outcome.evidence
    assert any(item.title == "Internal URL returned an error" for item in findings)
    assert "https://shop.example/products/missing" in checked

@pytest.mark.asyncio
async def test_bounded_crawl_records_additional_page_check_outcomes_without_false_applicability(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return 200, (
                '<html><head><title>Store</title><link rel="canonical" href="/">'
                '</head><body><form method="GET" action="/search">'
                '<input name="q"></form></body></html>'
            ), {"content-type": "text/html"}, url
        if url in {"https://shop.example/robots.txt", "https://shop.example/llms.txt",
                   "https://shop.example/sitemap.xml"}:
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/", outcome_records=outcomes
    )
    outcome_ids = {item.check_id for item in outcomes}
    assert "indexability.canonical" in outcome_ids
    assert "security.headers_and_forms" in outcome_ids
    assert "technical_seo.meta_refresh" in outcome_ids
    assert "pixel_analytics.consent_signals" in outcome_ids
    # Product-only checks must not be reported as passing on the homepage.
    assert "structured_data.product" not in outcome_ids
    assert "ecommerce_catalog.navigation" not in outcome_ids


@pytest.mark.asyncio
async def test_product_specific_outcomes_are_recorded_only_for_product_routes(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    pages = {
        "https://shop.example/": (
            200,
            '<html><head><title>Store</title></head><body><a href="/products/widget">Widget</a></body></html>',
            {"content-type": "text/html"},
            "https://shop.example/",
        ),
        "https://shop.example/products/widget": (
            200,
            '<html><head><title>Widget</title></head><body><h1>Widget</h1></body></html>',
            {"content-type": "text/html"},
            "https://shop.example/products/widget",
        ),
    }

    async def fake_safe_get(client, url, allowed_origin=None):
        if url in pages:
            return pages[url]
        if url in {"https://shop.example/robots.txt", "https://shop.example/llms.txt",
                   "https://shop.example/sitemap.xml"}:
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/", outcome_records=outcomes
    )
    product_schema = [
        item for item in outcomes
        if item.check_id == "structured_data.product"
    ]
    catalog = [
        item for item in outcomes
        if item.check_id == "ecommerce_catalog.navigation"
    ]
    assert len(product_schema) == 1
    assert product_schema[0].page_url == "https://shop.example/products/widget"
    assert product_schema[0].outcome == "warning"
    assert len(catalog) == 1
    assert catalog[0].page_url == "https://shop.example/products/widget"


@pytest.mark.asyncio
async def test_crawl_resolves_relative_links_using_same_origin_base_href(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    pages = {
        "https://shop.example/": (
            200,
            '<html><head><base href="/store/"><title>Store</title></head>'
            '<body><a href="products/one">Product</a></body></html>',
            {"content-type": "text/html"},
            "https://shop.example/",
        ),
        "https://shop.example/store/products/one": (
            200,
            '<html><head><title>Product</title></head><body><h1>One</h1></body></html>',
            {"content-type": "text/html"},
            "https://shop.example/store/products/one",
        ),
    }
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        return pages.get(url, (404, "", {"content-type": "text/plain"}, url))

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert "https://shop.example/store/products/one" in requested
    assert "https://shop.example/store/products/one" in checked


@pytest.mark.asyncio
async def test_off_origin_base_href_cannot_expand_crawl_scope(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><base href="https://other.example/"></head>'
                '<body><a href="products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        if url in {"https://shop.example/robots.txt", "https://shop.example/llms.txt"}:
            return 404, "", {"content-type": "text/plain"}, url
        if url.startswith("https://shop.example/"):
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected off-origin URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert checked == ["https://shop.example/"]


@pytest.mark.asyncio
async def test_bounded_crawl_stays_same_origin_and_detects_missing_titles(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    pages = {
        "https://shop.example/": (
            200,
            '<html><head><title>Store</title></head><body>'
            '<a href="/products/one">Product</a>'
            '<a href="https://other.example/phish">External</a>'
            '<a href="mailto:support@shop.example">Email</a>'
            '</body></html>',
            {"content-type": "text/html"},
            "https://shop.example/",
        ),
        "https://shop.example/products/one": (
            200,
            '<html><head></head><body><h1>Product One</h1><img src="/photo.jpg"></body></html>',
            {"content-type": "text/html"},
            "https://shop.example/products/one",
        ),
    }
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        return pages.get(url, (404, "", {"content-type": "text/plain"}, url))

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/"
    )

    assert "https://shop.example/products/one" in requested
    assert not any("other.example" in url for url in requested)
    assert any(f.title == "Internal page missing a title" for f in findings)
    assert any(f.title == "Internal page missing meta description" for f in findings)
    assert any(f.title == "Internal page missing primary heading (H1)" for f in findings)
    assert any(f.title == "Internal page images missing alt attributes" for f in findings)
    assert len(checked) == 2
    assert limitations


@pytest.mark.asyncio
async def test_bounded_crawl_reports_internal_http_errors(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return 200, '<a href="/broken">Broken</a>', {"content-type": "text/html"}, url
        return 404, "", {"content-type": "text/html"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, _ = await crawl_checks.run_bounded_site_crawl("shop.example")

    assert any(f.title == "Internal URL returned an error" for f in findings)
    assert "https://shop.example/broken" in checked



@pytest.mark.asyncio
async def test_crawl_flags_off_origin_canonical_and_noindex(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title>'
                '<meta name="robots" content="noindex, follow">'
                '<link rel="canonical" href="https://other.example/copy">'
                '</head><body><a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title><meta name="description" content="A product"></head></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert any(f.title == "Canonical URL points outside this page origin" for f in findings)
    assert any(f.title == "Page contains a noindex directive" for f in findings)



@pytest.mark.asyncio
async def test_multiple_canonical_declarations_require_review(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title>'
                '<link rel="canonical" href="/">'
                '<link rel="canonical" href="https://other.example/copy">'
                '<link rel="canonical">'
                '</head><body><a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    finding = next(f for f in findings if f.title == "Multiple canonical declarations detected")
    assert finding.status == "manual_review_required"
    assert "3 link elements" in finding.evidence
    missing_href = next(f for f in findings if f.title == "Canonical declaration is missing href")
    assert missing_href.status == "manual_review_required"
    assert "1 canonical link element" in missing_href.evidence


@pytest.mark.asyncio
async def test_malformed_canonical_is_reviewed_without_crashing(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title>'
                '<link rel="canonical" href="https://[broken-ipv6/copy">'
                '</head><body><a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    finding = next(f for f in findings if f.title == "Canonical URL is malformed")
    assert finding.status == "manual_review_required"
    assert "broken-ipv6" in finding.evidence
    assert "https://shop.example/" in checked


@pytest.mark.asyncio
async def test_productgroup_nested_in_graph_is_detected(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title>'
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@graph":[{"@type":"ProductGroup",'
            '"name":"Shirt","hasVariant":[{"@type":"Product","name":"Blue Shirt",'
            '"image":["https://shop.example/blue.jpg"],"offers":{"@type":"Offer",'
            '"price":"12.00","priceCurrency":"USD","availability":"https://schema.org/InStock"}}]}]}'
            '</script></head><body><h1>Shirt</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert not any(f.title == "Product structured data not detected" for f in findings)
    assert not any(f.title == "Product JSON-LD needs property review" for f in findings)


@pytest.mark.asyncio
async def test_product_page_detects_product_jsonld(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product One</title>'
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"Product",'
            '"name":"Product One","offers":{"@type":"Offer","price":"10.00"}}'
            '</script></head><body><h1>Product One</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    schema_finding = next(f for f in findings if f.category == "structured_data")
    assert schema_finding.title == "Product structured data detected"
    assert schema_finding.status == "verified"


@pytest.mark.asyncio
async def test_product_page_without_product_jsonld_requires_review(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product One</title></head><body>'
            '<h1>Product One</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    schema_finding = next(f for f in findings if f.category == "structured_data")
    assert schema_finding.title == "Product structured data not detected"
    assert schema_finding.status == "manual_review_required"



@pytest.mark.asyncio
async def test_bounded_crawl_uses_same_origin_sitemap_urls(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    product = "https://shop.example/products/from-sitemap"
    requests = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requests.append(url)
        if url == homepage:
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="https://outside.example/products/skip">External</a>'
                '</body></html>',
                {"content-type": "text/html"},
                homepage,
            )
        if url == "https://shop.example/sitemap.xml":
            return (
                200,
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<url><loc>{product}</loc></url>'
                '<url><loc>https://outside.example/products/skip</loc></url>'
                '</urlset>',
                {"content-type": "application/xml"},
                url,
            )
        if url == product:
            return (
                200,
                '<html><head><title>Product</title><meta name="description" content="Item">'
                '</head><body><h1>Product</h1></body></html>',
                {"content-type": "text/html"},
                product,
            )
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(homepage)

    assert product in requests
    assert product in checked
    assert not any("outside.example" in url for url in requests)
    assert any("sitemap.xml" in item for item in limitations)



@pytest.mark.asyncio
async def test_sitemap_image_extension_locations_are_not_crawled_as_pages(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    product = "https://shop.example/products/widget"
    media = "https://shop.example/media/image-without-file-extension"
    requested = []
    sitemap = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">'
        f'<url><loc>{product}</loc><image:image><image:loc>{media}</image:loc>'
        '</image:image></url></urlset>'
    )

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/robots.txt":
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            return 200, sitemap, {"content-type": "application/xml"}, url
        if url == product:
            return 200, '<html><head><title>Widget</title></head><body><h1>Widget</h1></body></html>', {"content-type": "text/html"}, url
        if url == media:
            raise AssertionError("Image extension location must not be fetched as a page")
        if url in {"https://shop.example/llms.txt"}:
            return 404, "", {"content-type": "text/plain"}, url
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert product in checked
    assert media not in requested


@pytest.mark.asyncio
async def test_crawl_interleaves_homepage_links_and_sitemap_urls_within_page_budget(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    homepage_pages = [f"https://shop.example/collections/{i}" for i in range(20)]
    sitemap_pages = [f"https://shop.example/products/{i}" for i in range(20)]
    anchors = "".join(
        f'<a href="{url}">Collection</a>' for url in homepage_pages
    )
    sitemap = (
        "<urlset>" + "".join(
            f"<url><loc>{url}</loc></url>" for url in sitemap_pages
        ) + "</urlset>"
    )

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == homepage:
            return 200, f"<html><head><title>Store</title></head><body>{anchors}</body></html>", {"content-type": "text/html"}, homepage
        if url == "https://shop.example/sitemap.xml":
            return 200, sitemap, {"content-type": "application/xml"}, url
        if url == "https://shop.example/robots.txt":
            return 404, "", {"content-type": "text/plain"}, url
        return 200, "<html><head><title>Page</title></head><body></body></html>", {"content-type": "text/html"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    checked_products = [url for url in checked if "/products/" in url]
    checked_collections = [url for url in checked if "/collections/" in url]
    assert len(checked) <= crawl_checks.MAX_CRAWL_PAGES
    assert checked_products
    assert checked_collections


@pytest.mark.asyncio
async def test_product_jsonld_reports_missing_common_properties_for_review(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title>'
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"Product","name":"Product One"}'
            '</script></head><body><h1>Product One</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    property_finding = next(
        f for f in findings if f.title == "Product JSON-LD needs property review"
    )
    assert property_finding.status == "manual_review_required"
    assert "image" in property_finding.evidence
    assert "offers (price and availability details)" in property_finding.evidence


@pytest.mark.asyncio
async def test_product_jsonld_rejects_nonempty_but_wrong_shaped_properties(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title>'
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"Product",'
            '"name":{"@type":"Thing"},"image":{"@type":"ImageObject"},'
            '"offers":{"@type":"Offer","price":{"amount":"12"},'
            '"priceCurrency":[],"availability":{"@type":"Thing"}}}'
            '</script></head><body><h1>Product</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    finding = next(f for f in findings if f.title == "Product JSON-LD needs property review")
    assert finding.status == "manual_review_required"
    for property_name in ("name", "image", "offers.price", "offers.priceCurrency", "offers.availability"):
        assert property_name in finding.evidence


@pytest.mark.asyncio
async def test_product_jsonld_with_common_properties_has_no_property_gap_finding(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title>'
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"Product","name":"Product One",'
            '"image":["https://shop.example/one.jpg"],"offers":{"@type":"Offer",'
            '"price":"10.00","priceCurrency":"USD","availability":"https://schema.org/InStock"}}'
            '</script></head><body><h1>Product One</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert not any(f.title == "Product JSON-LD needs property review" for f in findings)


@pytest.mark.asyncio
async def test_category_like_page_without_h1_is_flagged_for_review(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/collections/shoes">Shoes</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Shoes</title></head><body><div>Products</div></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert any(
        f.title == "Category-like page has no H1 in returned HTML"
        and f.status == "manual_review_required"
        for f in findings
    )



@pytest.mark.asyncio
async def test_category_page_detects_itemlist_jsonld(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/collections/shoes">Shoes</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Shoes</title>'
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"ItemList",'
            '"itemListElement":[{"@type":"ListItem","position":1,"url":"https://shop.example/products/one"}]}'
            '</script></head><body><h1>Shoes</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    schema_finding = next(
        f for f in findings if f.title == "Category/list structured data detected"
    )
    assert schema_finding.status == "verified"


@pytest.mark.asyncio
async def test_internal_page_missing_viewport_is_flagged_for_manual_review(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title><meta name="viewport" content="width=device-width, initial-scale=1"></head>'
                '<body><a href="/collections/shoes">Shoes</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Shoes</title></head><body><h1>Shoes</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    finding = next(
        f for f in findings
        if f.title == "Viewport declaration not detected"
    )
    assert finding.status == "manual_review_required"
    assert "320 CSS px" in " ".join(finding.verification_steps)




def test_llms_txt_reports_optional_missing_file_without_ranking_claim():
    from crawl_checks import inspect_llms_txt

    findings = inspect_llms_txt("", 404, "https://shop.example/llms.txt")
    assert len(findings) == 1
    assert findings[0].category == "llms_txt"
    assert findings[0].status == "manual_review_required"
    assert "not a required web standard" in findings[0].explanation


def test_llms_txt_flags_empty_and_incomplete_content_without_echoing_body():
    from crawl_checks import inspect_llms_txt

    empty = inspect_llms_txt("  \n", 200, "https://shop.example/llms.txt", "text/plain")
    incomplete = inspect_llms_txt("# Shop guide\nPrivate draft content", 200, "https://shop.example/llms.txt")
    assert empty[0].title == "llms.txt response is empty"
    assert incomplete[0].title == "llms.txt format needs a quick review"
    assert "Private draft content" not in incomplete[0].evidence


def test_llms_txt_accepts_basic_markdown_signals_but_disclaims_crawler_use():
    from crawl_checks import inspect_llms_txt

    findings = inspect_llms_txt(
        "# Shop guide\n\nPublic pages for the store.\n\n[Products](https://shop.example/products)",
        200,
        "https://shop.example/llms.txt",
        "text/plain; charset=utf-8",
    )
    assert len(findings) == 1
    assert findings[0].status == "verified"
    assert "do not prove" in findings[0].explanation


def test_hreflang_valid_alternates_do_not_create_review_finding():
    html = """
    <html><head>
      <link rel="alternate" hreflang="en" href="https://shop.example/en/product">
      <link rel="alternate" hreflang="fr-CA" href="https://shop.example/fr-ca/product">
      <link rel="alternate" hreflang="x-default" href="https://shop.example/product">
    </head></html>
    """
    assert crawl_checks.inspect_hreflang(html, "https://shop.example/en/product") == []


def test_hreflang_malformed_language_target_and_duplicate_are_reviewed():
    html = """
    <html><head>
      <link rel="alternate" hreflang="english_US" href="javascript:alert(1)">
      <link rel="alternate" hreflang="fr" href="https://shop.example/fr/product">
      <link rel="alternate" hreflang="FR" href="https://shop.example/fr-ca/product">
      <link rel="alternate" hreflang="de">
      <link rel="alternate" hreflang="es" href="https://shop.example:not-a-port/es/product">
      <link rel="alternate" hreflang="it" href="https://[broken-ipv6/it/product">
    </head></html>
    """
    findings = crawl_checks.inspect_hreflang(html, "https://shop.example/en/product")
    assert len(findings) == 1
    finding = findings[0]
    assert finding.category == "international_seo"
    assert finding.status == "manual_review_required"
    assert "english_US" in finding.evidence
    assert "(malformed or unsupported target URL omitted)" in finding.evidence
    assert "FR" in finding.evidence or "fr" in finding.evidence
    assert "(missing href)" in finding.evidence
    assert "https://shop.example:not-a-port/es/product" in finding.evidence
    assert "https://[broken-ipv6/it/product" in finding.evidence


def test_hreflang_absence_is_not_assumed_to_be_a_problem():
    assert crawl_checks.inspect_hreflang(
        "<html><head><title>Single-language shop</title></head></html>",
        "https://shop.example/",
    ) == []



@pytest.mark.asyncio
async def test_crawl_preserves_noindex_across_duplicate_meta_robots_tags(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title>'
                '<meta name="robots" content="noindex">'
                '<meta name="robots" content="index, follow">'
                '</head><body><a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert any(
        f.title == "Multiple meta robots declarations detected"
        and f.status == "manual_review_required"
        for f in findings
    )
    assert any(
        f.title == "Page contains a noindex directive"
        and f.status == "verified"
        and "noindex" in f.evidence
        for f in findings
    )


@pytest.mark.asyncio
async def test_crawl_detects_x_robots_tag_noindex_without_meta_robots(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>Home</body></html>',
                {"content-type": "text/html", "x-robots-tag": "noindex"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title></head><body>Product</body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    noindex = [f for f in findings if f.title == "Page contains a noindex directive"]
    assert len(noindex) == 1
    assert "X-Robots-Tag='noindex'" in noindex[0].evidence


@pytest.mark.asyncio
async def test_sitemap_entity_expansion_is_rejected_safely(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    requested = []
    hostile_sitemap = (
        '<!DOCTYPE urlset [<!ENTITY expansion "https://shop.example/products/hidden">]>'
        '<urlset><url><loc>&expansion;</loc></url></urlset>'
    )

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/sitemap.xml":
            return 200, hostile_sitemap, {"content-type": "application/xml"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(homepage)

    assert homepage in checked
    assert "https://shop.example/products/hidden" not in requested
    assert any("sitemap.xml" in item for item in limitations)

@pytest.mark.asyncio
async def test_crawl_deduplicates_query_variants_and_fragments(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, ('<html><head><title>Shop</title></head><body>'
                         '<a href="/products/one?utm_source=a">one</a>'
                         '<a href="/products/one?utm_source=b#details">one duplicate</a>'
                         '<a href="/collections/sale#top">sale</a></body></html>'), {"content-type": "text/html"}, homepage
        if url == "https://shop.example/sitemap.xml":
            return 404, "", {"content-type": "application/xml"}, url
        return 200, '<html><head><title>Page</title></head><body></body></html>', {"content-type": "text/html"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)
    assert "https://shop.example/products/one" in checked
    assert "https://shop.example/collections/sale" in checked
    assert requested.count("https://shop.example/products/one") == 1
    assert not any("utm_source" in url or "#" in url for url in requested)


async def _empty_exposure(*args, **kwargs):
    return [], []


async def _empty_transport(*args, **kwargs):
    return [], []


@pytest.mark.asyncio
async def test_crawl_respects_page_budget_and_homepage_link_discovery_cap(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    monkeypatch.setattr(crawl_checks, "MAX_CRAWL_PAGES", 12)
    monkeypatch.setattr(crawl_checks, "MAX_LINKS_FROM_HOME", 5)
    homepage = "https://shop.example/"
    requested = []
    links = "".join(f'<a href="/p{i}">P{i}</a>' for i in range(12))

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, f'<html><head><title>Shop</title></head><body>{links}</body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/sitemap.xml":
            return 404, "", {"content-type": "application/xml"}, url
        return 200, '<html><head><title>Page</title></head><body></body></html>', {"content-type": "text/html"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)
    assert len(checked) == 6
    assert len([url for url in checked if url != homepage]) == 5
    assert all(f"https://shop.example/p{i}" in checked for i in range(5))
    assert not any(f"https://shop.example/p{i}" in checked for i in range(5, 12))

@pytest.mark.asyncio
async def test_crawl_caps_sitemap_url_discovery(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    monkeypatch.setattr(crawl_checks, "MAX_CRAWL_PAGES", 12)
    monkeypatch.setattr(crawl_checks, "MAX_URLS_FROM_SITEMAP", 3)
    homepage = "https://shop.example/"
    sitemap = '<urlset>' + ''.join(
        f'<url><loc>https://shop.example/products/{i}</loc></url>' for i in range(10)
    ) + '</urlset>'
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/sitemap.xml":
            return 200, sitemap, {"content-type": "application/xml"}, url
        return 200, '<html><head><title>Product</title></head><body></body></html>', {"content-type": "text/html"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)
    assert all(f"https://shop.example/products/{i}" in checked for i in range(3))
    assert not any(f"https://shop.example/products/{i}" in checked for i in range(3, 10))
    assert len([url for url in checked if "/products/" in url]) == 3

@pytest.mark.asyncio
async def test_crawl_fetch_failure_is_not_reported_as_verified_broken_link(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body><a href="/products/one">One</a></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/sitemap.xml":
            return 404, "", {"content-type": "application/xml"}, url
        if url == "https://shop.example/products/one":
            raise TimeoutError("simulated timeout")
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)
    fetch_findings = [f for f in findings if f.title == "Internal page could not be checked"]
    assert len(fetch_findings) == 1
    assert fetch_findings[0].status == "not_tested"
    assert not any(f.title == "Internal URL returned an error" for f in findings)
    assert homepage in checked
    assert "https://shop.example/products/one" not in checked



@pytest.mark.asyncio
async def test_product_jsonld_malformed_block_is_reviewed_without_crashing(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product One</title>'
            '<script type="application/ld+json">{"@type":"Product",</script>'
            '</head><body><h1>Product One</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    schema_finding = next(
        f for f in findings
        if f.category == "structured_data" and "Product structured data" in f.title
    )
    assert schema_finding.title == "Product structured data could not be parsed"
    assert schema_finding.status == "manual_review_required"


@pytest.mark.asyncio
async def test_same_origin_canonical_is_not_flagged_as_off_origin(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title>'
                '<link rel="canonical" href="https://shop.example:443/"></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert not any(
        f.title == "Canonical URL points outside this page origin"
        for f in findings
    )


@pytest.mark.asyncio
async def test_crawl_skips_malformed_link_urls_and_accepts_default_port_same_origin(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    final_home = "https://shop.example:443/"
    valid = "https://shop.example/products/valid"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="https://[broken-ipv6/products/bad">Malformed</a>'
                '<a href="https://shop.example/products/valid">Valid</a>'
                '</body></html>',
                {"content-type": "text/html"},
                final_home,
            )
        if url == "https://shop.example:443/sitemap.xml":
            return 404, "", {"content-type": "application/xml"}, url
        if url in {valid, "https://shop.example:443/products/valid"}:
            return (
                200,
                '<html><head><title>Valid product</title></head><body><h1>Valid</h1></body></html>',
                {"content-type": "text/html"},
                url,
            )
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert valid in checked or "https://shop.example:443/products/valid" in checked
    assert not any("broken-ipv6" in url for url in requested)
    assert not any(f.title == "Internal page could not be checked" for f in findings)


@pytest.mark.asyncio
async def test_crawl_expands_limited_same_origin_sitemap_index(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    monkeypatch.setattr(crawl_checks, "MAX_CRAWL_PAGES", 12)
    monkeypatch.setattr(crawl_checks, "MAX_URLS_FROM_SITEMAP", 5)
    monkeypatch.setattr(crawl_checks, "MAX_CHILD_SITEMAPS", 2)
    homepage = "https://shop.example/"
    index = (
        "<sitemapindex>"
        "<sitemap><loc>https://shop.example/products-sitemap.xml</loc></sitemap>"
        "<sitemap><loc>https://outside.example/evil.xml</loc></sitemap>"
        "<sitemap><loc>https://shop.example/categories-sitemap.xml</loc></sitemap>"
        "<sitemap><loc>https://shop.example/ignored-sitemap.xml</loc></sitemap>"
        "</sitemapindex>"
    )
    product_sitemap = (
        "<urlset>" + "".join(
            f"<url><loc>https://shop.example/products/{i}</loc></url>" for i in range(4)
        ) + "</urlset>"
    )
    category_sitemap = (
        "<urlset>" + "".join(
            f"<url><loc>https://shop.example/categories/{i}</loc></url>" for i in range(4)
        ) + "</urlset>"
    )
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/sitemap.xml":
            return 200, index, {"content-type": "application/xml"}, url
        if url == "https://shop.example/products-sitemap.xml":
            return 200, product_sitemap, {"content-type": "application/xml"}, url
        if url == "https://shop.example/categories-sitemap.xml":
            return 200, category_sitemap, {"content-type": "application/xml"}, url
        if url == "https://shop.example/ignored-sitemap.xml":
            raise AssertionError("Child sitemap cap should prevent this request")
        if url.startswith("https://shop.example/products/") or url.startswith("https://shop.example/categories/"):
            return 200, '<html><head><title>Item</title></head><body><h1>Item</h1></body></html>', {"content-type": "text/html"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, limitations = await crawl_checks.run_bounded_site_crawl(homepage)

    assert any("at most 2 same-origin child sitemaps" in item and "8 fetched sitemap documents" in item for item in limitations)
    assert "https://shop.example/products/0" in checked
    assert "https://shop.example/categories/0" in checked
    assert not any("outside.example" in url or "evil.xml" in url for url in requested)
    assert "https://shop.example/ignored-sitemap.xml" not in requested
    assert len([url for url in checked if "/products/" in url or "/categories/" in url]) <= 5


@pytest.mark.asyncio
async def test_crawl_page_budget_of_one_checks_only_homepage(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    monkeypatch.setattr(crawl_checks, "MAX_CRAWL_PAGES", 1)
    homepage = "https://shop.example/"

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body><a href="/product">Product</a></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/sitemap.xml":
            return 404, "", {"content-type": "application/xml"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert checked == [homepage]


@pytest.mark.asyncio
async def test_crawl_flags_multiple_h1_as_review_not_automatic_error(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title><meta name="description" content="Store"></head>'
                '<body><a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title><meta name="description" content="Product"></head>'
            '<body><h1>Product</h1><section><h1>Related products</h1></section></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    finding = next(f for f in findings if f.title == "Internal page has multiple H1 headings")
    assert finding.status == "manual_review_required"
    assert finding.severity == "low"
    assert "2 H1 elements" in finding.evidence
    assert "not automatically an SEO error" in finding.explanation

@pytest.mark.asyncio
async def test_crawl_flags_empty_alt_on_internal_page_for_contextual_review(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title></head><body>'
            '<img src="/decorative.svg" alt="">'
            '<img src="/product-detail.jpg" alt="">'
            '</body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    finding = next(f for f in findings if f.title == "Internal page images have empty alt text")
    assert finding.status == "manual_review_required"
    assert finding.severity == "low"
    assert "2 of 2 image element(s)" in finding.evidence
    assert "appropriate for decorative images" in finding.explanation

@pytest.mark.asyncio
async def test_crawl_reports_empty_and_duplicate_meta_descriptions_separately(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title>'
            '<meta name="description" content="">'
            '<meta name="description" content="Product details">'
            '</head><body><h1>Product</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    empty = next(f for f in findings if f.title == "Internal page has an empty meta description")
    duplicate = next(f for f in findings if f.title == "Internal page has multiple meta descriptions")
    assert empty.status == "manual_review_required"
    assert "1 empty meta description" in empty.evidence
    assert duplicate.status == "manual_review_required"
    assert "2 meta description elements" in duplicate.evidence
    assert not any(
        f.title == "Internal page missing meta description"
        and f.source_url == "https://shop.example/products/one"
        for f in findings
    )

@pytest.mark.asyncio
async def test_crawl_reports_title_and_description_length_as_review_signals(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store home</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title>'
            '<meta name="description" content="Short description">'
            '</head><body><h1>Product</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    title = next(f for f in findings if f.title == "Internal page title length needs review")
    description = next(f for f in findings if f.title == "Internal page meta description length needs review")
    assert title.status == "manual_review_required"
    assert any("7 characters" in f.evidence for f in findings if f.title == "Internal page title length needs review")
    assert description.status == "manual_review_required"
    assert any("17 characters" in f.evidence for f in findings if f.title == "Internal page meta description length needs review")
    assert "not proof of an SEO error" in title.explanation

@pytest.mark.asyncio
async def test_crawl_distinguishes_empty_and_duplicate_title_elements(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title></title><title> </title></head>'
            '<body><h1>Product</h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    empty = next(f for f in findings if f.title == "Internal page has an empty title element")
    duplicate = next(f for f in findings if f.title == "Internal page has multiple title elements")
    assert empty.status == "verified"
    assert "2 title element(s)" in empty.evidence
    assert duplicate.status == "manual_review_required"
    assert "2 title elements" in duplicate.evidence
    assert not any(f.title == "Internal page missing a title" for f in findings)

@pytest.mark.asyncio
async def test_crawl_flags_empty_h1_heading_for_contextual_review(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        return (
            200,
            '<html><head><title>Product</title></head><body>'
            '<h1></h1><h1> </h1></body></html>',
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    finding = next(f for f in findings if f.title == "Internal page has empty H1 headings")
    assert finding.status == "manual_review_required"
    assert finding.severity == "low"
    assert "2 empty H1 element(s) among 2 H1 element(s)" in finding.evidence
    assert "source-only crawler does not execute" in finding.explanation

def test_anchor_name_parser_flags_links_without_text_or_accessible_label():
    parser = crawl_checks._AnchorNameParser()
    parser.feed(
        '<a href="/empty"></a>'
        '<a href="/labelled" aria-label="Open cart"></a>'
        '<a href="/image"><img src="/icon.svg" alt="Account"></a>'
        '<a href="/text"><span>Contact</span></a>'
        '<a href="/title" title="Help"></a>'
    )
    assert parser.empty_name_hrefs == ["/empty"]


def test_hreflang_inspection_flags_duplicate_language_and_malformed_target():
    html = """
    <html><head>
      <link rel="alternate" hreflang="en" href="https://shop.example/en/">
      <link rel="alternate" hreflang="en" href="https://shop.example/en-us/">
      <link rel="alternate" hreflang="fr" href="http://[broken">
    </head></html>
    """
    findings = crawl_checks.inspect_hreflang(html, "https://shop.example/")
    finding = next(f for f in findings if f.title == "Hreflang declarations need review")
    assert finding.status == "manual_review_required"
    assert "duplicate language tag(s): en" in finding.evidence
    assert "target URL issue(s)" in finding.evidence


def test_hreflang_inspection_accepts_distinct_valid_language_targets():
    html = """
    <html><head>
      <link rel="alternate" hreflang="en-US" href="https://shop.example/us/">
      <link rel="alternate" hreflang="fr-FR" href="https://shop.example/fr/">
      <link rel="alternate" hreflang="x-default" href="https://shop.example/">
    </head></html>
    """
    assert crawl_checks.inspect_hreflang(html, "https://shop.example/") == []


def test_meta_refresh_parses_quoted_and_unquoted_urls():
    quoted = crawl_checks.inspect_meta_refresh(
        '<html><head><meta http-equiv="refresh" content="0; url=\'https://outside.example/next?token=secret\'"></head></html>',
        "https://shop.example/",
    )
    unquoted = crawl_checks.inspect_meta_refresh(
        '<html><head><meta http-equiv="refresh" content="5; URL=https://outside.example/next"></head></html>',
        "https://shop.example/",
    )
    assert len(quoted) == 1
    assert "outside.example" in quoted[0].evidence
    assert "secret" not in quoted[0].evidence
    assert len(unquoted) == 1
    assert "outside.example" in unquoted[0].evidence


def test_meta_refresh_same_origin_and_missing_url_do_not_claim_external_redirect():
    same_origin = crawl_checks.inspect_meta_refresh(
        '<meta http-equiv="refresh" content="0; url=/next">',
        "https://shop.example/",
    )
    missing = crawl_checks.inspect_meta_refresh(
        '<meta http-equiv="refresh" content="5">',
        "https://shop.example/",
    )
    assert len(same_origin) == 1
    assert same_origin[0].severity == "low"
    assert "External destination" not in same_origin[0].evidence
    assert missing == []


def test_meta_refresh_redacts_userinfo_query_and_fragment_from_external_destination():
    findings = crawl_checks.inspect_meta_refresh(
        '<meta http-equiv="refresh" content="0; url=\'https://alice:password@outside.example/next?token=secret#account\'">',
        "https://shop.example/",
    )
    assert len(findings) == 1
    evidence = findings[0].evidence
    assert "outside.example/next" in evidence
    assert "alice" not in evidence
    assert "password" not in evidence
    assert "secret" not in evidence
    assert "account" not in evidence


def test_same_origin_rejects_malformed_authorities_without_raising():
    assert not crawl_checks._same_origin(
        "https://[2001:db8::1/path", "https://[2001:db8::1]/"
    )
    assert not crawl_checks._same_origin(
        "https://shop.example:invalid/", "https://shop.example/"
    )
    assert not crawl_checks._same_origin(
        "https://user@shop.example/", "https://shop.example/"
    )


def test_same_origin_accepts_valid_bracketed_ipv6_and_default_port():
    assert crawl_checks._same_origin(
        "https://[2001:db8::1]:443/products",
        "https://[2001:db8::1]/",
    )


def test_same_origin_normalizes_one_dns_trailing_dot_and_rejects_multiple():
    assert crawl_checks._same_origin(
        "https://shop.example./products", "https://shop.example/"
    )
    assert crawl_checks._same_origin(
        "https://shop.example/products", "https://shop.example./"
    )
    assert not crawl_checks._same_origin(
        "https://shop.example../products", "https://shop.example/"
    )
    assert not crawl_checks._same_origin(
        "https://other.example./products", "https://shop.example/"
    )


def test_meta_refresh_default_ports_are_same_origin():
    findings = crawl_checks.inspect_meta_refresh(
        '<meta http-equiv="refresh" content="0; url=https://shop.example:443/next">',
        "https://shop.example/",
    )
    assert len(findings) == 1
    assert findings[0].severity == "low"
    assert "External destination" not in findings[0].evidence


def test_meta_refresh_directive_limit_is_disclosed():
    html = "".join(
        '<meta http-equiv="refresh" content="0; url=/page">'
        for _ in range(22)
    )
    findings = crawl_checks.inspect_meta_refresh(html, "https://shop.example/")
    assert len(findings) == 1
    assert "Detected 22 meta-refresh directive(s)" in findings[0].evidence
    assert "Only the first 20 directives were inspected" in findings[0].evidence


def test_hreflang_malformed_destination_redacts_credentials_query_and_fragment():
    findings = crawl_checks.inspect_hreflang(
        '<link rel="alternate" hreflang="en" href="https://user:password@outside.example/page?token=secret#section">'
        '<link rel="alternate" hreflang="en" href="javascript:alert(1)">',
        "https://shop.example/",
    )
    finding = next(item for item in findings if item.title == "Hreflang declarations need review")
    assert "outside.example/page" in finding.evidence
    assert "user" not in finding.evidence
    assert "password" not in finding.evidence
    assert "secret" not in finding.evidence
    assert "section" not in finding.evidence
    assert "javascript:alert" not in finding.evidence
    assert "malformed or unsupported target URL omitted" in finding.evidence



def test_canonical_page_url_normalizes_default_ports_and_tracking_queries():
    assert crawl_checks._canonical_page_url(
        "https://SHOP.example:443/products/one?utm_source=email#details"
    ) == "https://shop.example/products/one"
    assert crawl_checks._canonical_page_url(
        "http://shop.example:80/products/one?sort=price"
    ) == "http://shop.example/products/one"


def test_canonical_page_url_normalizes_unreserved_escapes_but_preserves_reserved_escapes():
    assert crawl_checks._canonical_page_url(
        "https://shop.example/products/%7euser"
    ) == "https://shop.example/products/~user"
    assert crawl_checks._canonical_page_url(
        "https://shop.example/private%2fitem"
    ) == "https://shop.example/private%2Fitem"
    assert crawl_checks._canonical_page_url(
        "https://shop.example/path%3fvalue"
    ) == "https://shop.example/path%3Fvalue"


def test_canonical_page_url_preserves_non_default_ports_and_ipv6_authorities():
    assert crawl_checks._canonical_page_url(
        "https://shop.example:8443/products/one"
    ) == "https://shop.example:8443/products/one"
    assert crawl_checks._canonical_page_url(
        "https://[2001:db8::1]:443/products/one"
    ) == "https://[2001:db8::1]/products/one"


def test_canonical_page_url_redacts_userinfo_for_invalid_port_fallback():
    canonical = crawl_checks._canonical_page_url(
        "https://alice:secret@shop.example:invalid/private?token=hidden"
    )
    assert canonical == "https://shop.example:invalid/private"
    assert "alice" not in canonical
    assert "secret" not in canonical
    assert "hidden" not in canonical


def test_canonical_page_url_does_not_collapse_multiple_trailing_host_dots():
    assert crawl_checks._canonical_page_url(
        "https://shop.example../products"
    ) == "https://shop.example./products"


def test_canonical_page_url_rejects_malformed_bracketed_authority():
    with pytest.raises(ValueError):
        crawl_checks._canonical_page_url("https://[2001:db8::1/products")


def test_canonical_page_url_does_not_preserve_userinfo_in_normalized_authority():
    assert crawl_checks._canonical_page_url(
        "https://user:secret@shop.example/products/one?token=private"
    ) == "https://shop.example/products/one"


@pytest.mark.asyncio
async def test_bounded_crawl_runs_security_header_quality_on_sampled_html(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        return (
            200,
            '<html><head><title>Store</title></head><body><h1>Shop</h1></body></html>',
            {
                "content-type": "text/html",
                "content-security-policy": "default-src *; script-src 'unsafe-inline'",
                "strict-transport-security": "max-age=3600",
            },
            "https://shop.example/",
        )

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert "https://shop.example/" in checked
    assert any(f.title == "Content Security Policy may be overly permissive" for f in findings)
    assert any(f.title == "HSTS policy may need review" for f in findings)
    assert any(f.title == "Baseline browser security headers need review" for f in findings)


def test_robots_txt_flags_sitewide_wildcard_disallow_for_manual_review():
    from crawl_checks import inspect_robots_txt

    findings, limitations = inspect_robots_txt(
        "User-agent: *\nDisallow: /\nSitemap: https://shop.example/sitemap.xml\n",
        "https://shop.example/robots.txt",
    )
    assert len(findings) == 1
    assert findings[0].category == "indexing"
    assert findings[0].severity == "high"
    assert findings[0].status == "manual_review_required"
    assert "Disallow: /" in findings[0].evidence
    assert not limitations


def test_robots_txt_does_not_treat_agent_specific_disallow_as_sitewide():
    from crawl_checks import inspect_robots_txt

    findings, limitations = inspect_robots_txt(
        "User-agent: Googlebot\nDisallow: /\n"
        "User-agent: *\nDisallow: /private/\n",
        "https://shop.example/robots.txt",
    )
    assert findings == []
    assert any("did not declare a Sitemap URL" in item for item in limitations)


def test_robots_txt_ignores_comments_and_empty_disallow():
    from crawl_checks import inspect_robots_txt

    findings, _ = inspect_robots_txt(
        "# Disallow: /\nUser-agent: *\nDisallow:\n",
        "https://shop.example/robots.txt",
    )
    assert findings == []


def test_robots_txt_does_not_carry_wildcard_group_into_later_agent_group():
    from crawl_checks import inspect_robots_txt

    findings, _ = inspect_robots_txt(
        "User-agent: *\nDisallow: /private/\n"
        "User-agent: Googlebot\nDisallow: /\n",
        "https://shop.example/robots.txt",
    )
    assert findings == []


def test_robots_txt_consecutive_user_agents_share_group_before_rules():
    from crawl_checks import inspect_robots_txt

    findings, _ = inspect_robots_txt(
        "User-agent: Googlebot\nUser-agent: *\nDisallow: /\n",
        "https://shop.example/robots.txt",
    )
    assert len(findings) == 1
    assert findings[0].status == "manual_review_required"


@pytest.mark.asyncio
async def test_crawl_discovers_nonstandard_sitemap_declared_in_robots(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    sitemap = "https://shop.example/catalog-index.xml"
    product = "https://shop.example/products/from-declared-sitemap"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 200, f"User-agent: *\nAllow: /\nSitemap: {sitemap}\n", {"content-type": "text/plain"}, url
        if url == sitemap:
            return 200, f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{product}</loc></url></urlset>', {"content-type": "application/xml"}, sitemap
        if url == product:
            return 200, '<html><head><title>Product</title><meta name="description" content="Item"></head><body><h1>Product</h1></body></html>', {"content-type": "text/html"}, product
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert sitemap in requested
    assert product in checked
    assert "https://shop.example/sitemap.xml" not in requested


@pytest.mark.asyncio
async def test_crawl_ignores_cross_origin_sitemap_directive(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 200, "Sitemap: https://outside.example/sitemap.xml\n", {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            return 404, "", {"content-type": "application/xml"}, url
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert "https://outside.example/sitemap.xml" not in requested
    assert "https://shop.example/sitemap.xml" in requested
    assert any(
        finding.title == "robots.txt declares an off-origin sitemap"
        and finding.status == "manual_review_required"
        for finding in findings
    )


def test_discovered_sitemap_reports_malformed_xml():
    findings = crawl_checks.inspect_crawl_sitemap(
        "<urlset><url>", "https://shop.example/catalog.xml"
    )
    assert len(findings) == 1
    assert findings[0].title == "Discovered sitemap XML is malformed"
    assert findings[0].status == "manual_review_required"


def test_discovered_sitemap_rejects_unexpected_xml_root():
    findings = crawl_checks.inspect_crawl_sitemap(
        "<feed><entry><id>https://shop.example/item</id></entry></feed>",
        "https://shop.example/catalog.xml",
    )
    assert len(findings) == 1
    assert findings[0].title == "Discovered sitemap has an unexpected root element"


def test_discovered_sitemap_reports_empty_and_invalid_locations():
    findings = crawl_checks.inspect_crawl_sitemap(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc></loc></url><url><loc>javascript:alert(1)</loc></url></urlset>",
        "https://shop.example/catalog.xml",
    )
    assert len(findings) == 1
    assert findings[0].title == "Discovered sitemap contains invalid location entries"
    assert "empty locations: 1" in findings[0].evidence


def test_discovered_sitemap_accepts_valid_absolute_http_locations():
    findings = crawl_checks.inspect_crawl_sitemap(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://shop.example/products/one</loc></url></urlset>",
        "https://shop.example/catalog.xml",
    )
    assert findings == []


def test_discovered_sitemap_reports_off_origin_page_locations():
    findings = crawl_checks.inspect_crawl_sitemap(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://outside.example/products/one</loc></url></urlset>",
        "https://shop.example/catalog.xml",
    )
    assert len(findings) == 1
    assert findings[0].title == "Discovered sitemap contains invalid location entries"
    assert "off-origin locations: 1" in findings[0].evidence


def test_discovered_sitemap_ignores_off_origin_extension_media_locations():
    findings = crawl_checks.inspect_crawl_sitemap(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">'
        '<url><loc>https://shop.example/products/widget</loc>'
        '<image:image><image:loc>https://cdn.example/images/widget.jpg</image:loc>'
        '</image:image></url></urlset>',
        "https://shop.example/sitemap.xml",
    )
    assert findings == []


def test_sitemap_protocol_loc_is_not_confused_with_extension_loc():
    findings = crawl_checks.inspect_crawl_sitemap(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:custom="https://example.com/custom">'
        '<url><custom:loc>https://cdn.example/not-a-page</custom:loc>'
        '<loc>https://shop.example/products/widget</loc></url></urlset>',
        "https://shop.example/sitemap.xml",
    )
    assert findings == []
    root = crawl_checks.ET.fromstring(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:custom="https://example.com/custom">'
        '<url><custom:loc>https://cdn.example/not-a-page</custom:loc>'
        '<loc>https://shop.example/products/widget</loc></url></urlset>'
    )
    namespace = crawl_checks._sitemap_namespace(root.tag)
    entry = next(iter(root))
    loc = next(
        item.text for item in entry
        if crawl_checks._is_sitemap_element(item.tag, "loc", namespace)
    )
    assert loc == "https://shop.example/products/widget"


@pytest.mark.asyncio
async def test_crawl_reports_unavailable_robots_declared_sitemap(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    sitemap = "https://shop.example/catalog-index.xml"

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 200, f"User-agent: *\nSitemap: {sitemap}\n", {"content-type": "text/plain"}, url
        if url == sitemap:
            return 503, "temporarily unavailable", {"content-type": "text/plain"}, sitemap
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    finding = next(item for item in findings if item.title == "Robots-declared sitemap could not be retrieved")
    assert finding.status == "manual_review_required"
    assert finding.severity == "medium"
    assert "HTTP 503" in finding.evidence


@pytest.mark.asyncio
async def test_crawl_reports_unavailable_child_sitemap_from_index(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    sitemap = "https://shop.example/sitemap.xml"
    child = "https://shop.example/products-sitemap.xml"

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 200, "", {"content-type": "text/plain"}, url
        if url == sitemap:
            body = (
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"<sitemap><loc>{child}</loc></sitemap></sitemapindex>"
            )
            return 200, body, {"content-type": "application/xml"}, sitemap
        if url == child:
            return 404, "", {"content-type": "text/plain"}, child
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    finding = next(item for item in findings if item.title == "Child sitemap could not be retrieved")
    assert finding.status == "manual_review_required"
    assert "HTTP 404" in finding.evidence


@pytest.mark.asyncio
async def test_crawl_does_not_use_robots_sitemap_redirected_off_origin(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    sitemap = "https://shop.example/catalog-index.xml"
    external = "https://outside.example/sitemap.xml"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 200, f"User-agent: *\nSitemap: {sitemap}\n", {"content-type": "text/plain"}, url
        if url == sitemap:
            body = '<urlset><url><loc>https://shop.example/products/one</loc></url></urlset>'
            return 200, body, {"content-type": "application/xml"}, external
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert any(f.title == "Sitemap redirect left the audited origin" for f in findings)
    assert external not in requested
    assert "https://shop.example/products/one" not in checked


def test_product_detail_route_without_jsonld_prompts_contextual_review():
    findings = crawl_checks.inspect_product_page_schema_presence(
        "<html><head><title>Blue Shirt</title></head><body><h1>Blue Shirt</h1></body></html>",
        "https://shop.example/products/blue-shirt",
    )
    assert len(findings) == 1
    assert findings[0].category == "structured_data"
    assert findings[0].status == "manual_review_required"
    assert findings[0].severity == "low"
    assert "does not inspect JavaScript-rendered markup" in findings[0].explanation


def test_product_detail_route_accepts_productgroup_inside_jsonld_graph():
    findings = crawl_checks.inspect_product_page_schema_presence(
        '<script type="application/ld+json">'
        '{"@context":"https://schema.org","@graph":[{"@type":"ProductGroup","name":"Shirt"}]}'
        '</script>',
        "https://shop.example/products/blue-shirt",
    )
    assert findings == []


def test_product_schema_heuristic_ignores_non_product_routes_and_malformed_jsonld():
    category = crawl_checks.inspect_product_page_schema_presence(
        "<html></html>", "https://shop.example/collections/shirts"
    )
    malformed = crawl_checks.inspect_product_page_schema_presence(
        '<script type="application/ld+json">{"@type":</script>',
        "https://shop.example/products/blue-shirt",
    )
    assert category == []
    assert len(malformed) == 1
    assert malformed[0].title == "Product structured data could not be parsed"


@pytest.mark.asyncio
async def test_crawl_prioritizes_noindex_on_product_landing_page(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    product = "https://shop.example/products/blue-shirt"

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body><a href="/products/blue-shirt">Blue shirt</a></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            return 404, "", {"content-type": "text/plain"}, url
        if url == product:
            return 200, '<html><head><title>Blue shirt</title><meta name="robots" content="noindex,follow"></head><body><h1>Blue shirt</h1></body></html>', {"content-type": "text/html"}, product
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    noindex = next(f for f in findings if f.title == "Page contains a noindex directive" and product in f.evidence)
    assert noindex.severity == "high"
    assert "commercially important organic landing pages" in noindex.explanation
    assert any(step == "Confirm the page's business purpose and intended indexability." for step in noindex.verification_steps)


@pytest.mark.asyncio
async def test_crawl_reports_sampled_internal_page_missing_title_element(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    product = "https://shop.example/products/blue-shirt"

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == homepage:
            return 200, '<html><head><title>Store home</title></head><body><a href="/products/blue-shirt">Blue shirt</a></body></html>', {"content-type": "text/html"}, homepage
        if url in {"https://shop.example/robots.txt", "https://shop.example/sitemap.xml"}:
            return 404, "", {"content-type": "text/plain"}, url
        if url == product:
            return 200, '<html><head><meta name="description" content="Blue shirt"></head><body><h1>Blue shirt</h1></body></html>', {"content-type": "text/html"}, product
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    missing_title = [
        finding for finding in findings
        if finding.title == "Internal page missing title element" and product in finding.evidence
    ]
    assert len(missing_title) == 1
    assert missing_title[0].severity == "medium"
    assert "JavaScript runs" in missing_title[0].explanation


@pytest.mark.asyncio
async def test_product_jsonld_flags_negative_price_and_malformed_currency_code(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body><a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        if url in {"https://shop.example/robots.txt", "https://shop.example/sitemap.xml"}:
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/products/one":
            body = (
                '<html><head><title>Product</title><script type="application/ld+json">'
                '{"@context":"https://schema.org","@type":"Product","name":"Product One",'
                '"image":["https://shop.example/one.jpg"],"offers":{"@type":"Offer",'
                '"price":"-10.00","priceCurrency":"US dollars",'
                '"availability":"https://schema.org/InStock"}}'
                '</script></head><body><h1>Product One</h1></body></html>'
            )
            return 200, body, {"content-type": "text/html"}, url
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, _, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    suspicious = [
        finding for finding in findings
        if finding.title == "Product offer values need validation"
    ]
    assert len(suspicious) == 1
    assert suspicious[0].status == "manual_review_required"
    assert "negative offer price" in suspicious[0].evidence
    assert "priceCurrency is not a three-letter currency code" in suspicious[0].evidence


def test_sensitive_get_form_detects_password_and_payment_fields():
    findings = crawl_checks.inspect_sensitive_get_forms(
        '<form action="/login" method="get"><input type="password" name="password">'
        '<input name="email"></form>'
        '<form action="/checkout" method="GET"><input name="cc-number" autocomplete="cc-number"></form>',
        "https://shop.example/checkout",
    )

    assert len(findings) == 1
    assert findings[0].title == "Sensitive-looking fields appear in a GET form"
    assert findings[0].status == "manual_review_required"
    assert findings[0].severity == "high"
    assert "password" in findings[0].evidence
    assert "cc-number" in findings[0].evidence
    assert "Do not submit real credentials" in findings[0].recommendation


def test_sensitive_get_form_ignores_safe_post_form_and_regular_get_search():
    findings = crawl_checks.inspect_sensitive_get_forms(
        '<form action="/login" method="post"><input type="password" name="password"></form>'
        '<form action="/search"><input type="text" name="q"></form>',
        "https://shop.example/",
    )

    assert findings == []


def test_product_schema_presence_accepts_absolute_schema_org_type_iri():
    findings = crawl_checks.inspect_product_page_schema_presence(
        '<script type="application/ld+json">'
        '{"@context":"https://schema.org","@type":"https://schema.org/Product","name":"Blue Shirt"}'
        '</script>',
        "https://shop.example/products/blue-shirt",
    )
    # A Product entity with only a name is still detected; completeness review is
    # intentionally handled by the dedicated structured-data audit module.
    assert findings == []


def test_hreflang_reports_missing_self_reference():
    findings = crawl_checks.inspect_hreflang(
        '<link rel="alternate" hreflang="fr" href="https://shop.example/fr/produit">',
        "https://shop.example/en/product",
    )
    assert len(findings) == 1
    assert findings[0].category == "international_seo"
    assert "no hreflang target appears to reference this page itself" in findings[0].evidence


def test_hreflang_accepts_self_reference_with_fragment_or_query_difference():
    findings = crawl_checks.inspect_hreflang(
        '<link rel="alternate" hreflang="en" href="https://shop.example/en/product?source=lang#top">'
        '<link rel="alternate" hreflang="fr" href="https://shop.example/fr/produit">',
        "https://shop.example/en/product",
    )
    assert findings == []


def test_canonical_review_reports_multiple_and_missing_href_declarations():
    findings = crawl_checks.inspect_canonical_declaration(
        '<link rel="canonical" href="https://shop.example/products/a">'
        '<link rel="canonical" href="">',
        "https://shop.example/products/a",
    )
    titles = {finding.title for finding in findings}
    assert "Page declares multiple canonical links" in titles
    assert "Canonical link is missing its href" in titles


def test_canonical_review_reports_malformed_target_but_accepts_valid_relative_target():
    malformed = crawl_checks.inspect_canonical_declaration(
        '<link rel="canonical" href="https://[invalid">',
        "https://shop.example/products/a",
    )
    valid = crawl_checks.inspect_canonical_declaration(
        '<link rel="canonical" href="/products/a">',
        "https://shop.example/products/a",
    )
    assert any(f.title == "Canonical target URL needs review" for f in malformed)
    assert valid == []

@pytest.mark.asyncio
async def test_bounded_crawl_discovers_nested_same_origin_links_without_exceeding_budget(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    category = "https://shop.example/collections/shoes"
    product = "https://shop.example/products/deep-product"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/collections/shoes">Shoes</a></body></html>',
                {"content-type": "text/html"},
                homepage,
            )
        if url == "https://shop.example/robots.txt":
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            return 404, "", {"content-type": "text/plain"}, url
        if url == category:
            return (
                200,
                '<html><head><title>Shoes</title></head><body>'
                '<a href="/products/deep-product?utm_source=test#details">Product</a>'
                '<a href="https://outside.example/skip">External</a></body></html>',
                {"content-type": "text/html"},
                category,
            )
        if url == product:
            return (
                200,
                '<html><head><title>Deep Product</title></head><body><h1>Deep Product</h1></body></html>',
                {"content-type": "text/html"},
                product,
            )
        # Safe exposure-path probes and unrelated fixed probes may fail closed.
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(homepage)

    assert homepage in checked
    assert category in checked
    assert product in checked
    assert requested.count(product) == 1
    assert not any("outside.example" in url for url in requested)
    assert len(checked) <= crawl_checks.MAX_CRAWL_PAGES
    assert limitations


def test_canonical_review_flags_cross_origin_target_for_manual_review():
    findings = crawl_checks.inspect_canonical_declaration(
        '<link rel="canonical" href="https://www.shop.example/products/a">',
        "https://shop.example/products/a",
    )
    assert len(findings) == 1
    assert findings[0].title == "Canonical target points to a different origin"
    assert findings[0].status == "manual_review_required"
    assert findings[0].severity == "medium"
    assert "does not fetch or validate the destination" in findings[0].explanation


def test_canonical_review_accepts_same_origin_scheme_and_default_port_normalization():
    findings = crawl_checks.inspect_canonical_declaration(
        '<link rel="canonical" href="https://shop.example:443/products/a">',
        "https://shop.example/products/a",
    )
    assert findings == []




@pytest.mark.asyncio
async def test_bounded_crawl_uses_multiple_robots_declared_sitemaps(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    first_page = "https://shop.example/products/first"
    second_page = "https://shop.example/products/second"
    first_sitemap = "https://shop.example/catalog-a.xml"
    second_sitemap = "https://shop.example/catalog-b.xml"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return (
                200,
                f"User-agent: *\nAllow: /\nSitemap: {first_sitemap}\nSitemap: {first_sitemap}?utm_source=duplicate\nSitemap: {second_sitemap}\n",
                {"content-type": "text/plain"},
                url,
            )
        if url == first_sitemap:
            return (
                200,
                f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{first_page}</loc></url></urlset>',
                {"content-type": "application/xml"},
                url,
            )
        if url == second_sitemap:
            return (
                200,
                f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{second_page}</loc></url></urlset>',
                {"content-type": "application/xml"},
                url,
            )
        if url in {first_page, second_page}:
            return 200, '<html><head><title>Product</title></head><body><h1>Item</h1></body></html>', {"content-type": "text/html"}, url
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(homepage)

    assert first_page in checked
    assert second_page in checked
    assert requested.count(first_sitemap) == 1
    assert requested.count(second_sitemap) == 1
    assert len(checked) <= crawl_checks.MAX_CRAWL_PAGES


@pytest.mark.asyncio
async def test_bounded_crawl_never_fetches_off_origin_robots_sitemap(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    external_sitemap = "https://other.example/private-map.xml"
    local_sitemap = "https://shop.example/sitemap.xml"
    product = "https://shop.example/products/item"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 200, f"User-agent: *\nSitemap: {external_sitemap}\nSitemap: {local_sitemap}\n", {"content-type": "text/plain"}, url
        if url == local_sitemap:
            return 200, f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{product}</loc></url></urlset>', {"content-type": "application/xml"}, url
        if url == product:
            return 200, '<html><head><title>Item</title></head><body><h1>Item</h1></body></html>', {"content-type": "text/html"}, url
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(homepage)

    assert external_sitemap not in requested
    assert local_sitemap in requested
    assert product in checked
    assert any(f.title == "robots.txt declares an off-origin sitemap" for f in findings)


@pytest.mark.asyncio
async def test_sitemap_index_rejects_off_origin_and_deduplicates_child_sitemaps(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    sitemap = "https://shop.example/sitemap.xml"
    child = "https://shop.example/sitemaps/products.xml"
    product = "https://shop.example/products/one"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 404, "", {"content-type": "text/plain"}, url
        if url == sitemap:
            return 200, (
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<sitemap><loc>{child}</loc></sitemap>'
                f'<sitemap><loc>{child}?utm_source=duplicate</loc></sitemap>'
                '<sitemap><loc>https://outside.example/foreign.xml</loc></sitemap>'
                '<sitemap><loc>   </loc></sitemap>'
                '</sitemapindex>'
            ), {"content-type": "application/xml"}, sitemap
        if url == child:
            return 200, (
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<url><loc>{product}</loc></url></urlset>'
            ), {"content-type": "application/xml"}, child
        if url == product:
            return 200, '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>', {"content-type": "text/html"}, product
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert requested.count(child) == 1
    assert product in checked
    assert not any("outside.example" in url for url in requested)
    assert any(
        f.title == "Sitemap index contains unusable child sitemap locations"
        and f.status == "manual_review_required"
        for f in findings
    )



@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 503])
async def test_bounded_crawl_reports_homepage_http_failure(monkeypatch, status):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        return status, "response body omitted", {"content-type": "text/html"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/"
    )

    finding = next(item for item in findings if item.title == "Homepage could not be audited")
    assert finding.status == "manual_review_required"
    assert finding.severity == ("medium" if status >= 500 else "low")
    assert str(status) in finding.evidence
    assert not checked
    assert any("Homepage HTML checks were skipped" in item for item in limitations)
    assert "response body omitted" not in finding.evidence


@pytest.mark.asyncio
async def test_bounded_crawl_reports_non_html_homepage_without_page_findings(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        return 200, '{"ok":true}', {"content-type": "application/json"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/"
    )

    finding = next(item for item in findings if item.title == "Homepage response is not HTML")
    assert finding.status == "manual_review_required"
    assert "application/json" in finding.evidence
    assert not checked
    assert any("not text/html" in item for item in limitations)


def test_canonical_inspector_flags_same_origin_non_self_target_as_review_only():
    findings = crawl_checks.inspect_canonical_declaration(
        '<html><head><link rel="canonical" href="/products/primary"></head><body></body></html>',
        "https://shop.example/products/variant",
    )
    finding = next(
        item for item in findings
        if item.title == "Canonical target differs from the inspected page URL"
    )
    assert finding.status == "manual_review_required"
    assert finding.severity == "low"
    assert "can be intentional" in finding.explanation


def test_canonical_inspector_does_not_flag_self_canonical():
    findings = crawl_checks.inspect_canonical_declaration(
        '<html><head><link rel="canonical" href="https://shop.example/products/primary"></head><body></body></html>',
        "https://shop.example/products/primary",
    )
    assert not any(
        item.title == "Canonical target differs from the inspected page URL"
        for item in findings
    )


@pytest.mark.asyncio
async def test_bounded_crawl_discloses_sitemap_urls_not_fetched_due_to_page_budget(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    urls = [f"https://shop.example/products/item-{i}" for i in range(20)]

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 200, "User-agent: *\\nSitemap: https://shop.example/sitemap.xml\\n", {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            locations = "".join(f"<url><loc>{item}</loc></url>" for item in urls)
            return 200, f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locations}</urlset>', {"content-type": "application/xml"}, url
        if url in urls:
            return 200, '<html><head><title>Product</title></head><body></body></html>', {"content-type": "text/html"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(homepage)

    assert len(checked) <= crawl_checks.MAX_CRAWL_PAGES
    assert any("discovered sitemap URL(s) were not fetched" in item for item in limitations)


@pytest.mark.asyncio
async def test_llms_txt_check_records_outcome_when_optional_file_is_missing(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        if url == "https://shop.example/products/one":
            return (
                200,
                '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>',
                {"content-type": "text/html"},
                url,
            )
        if url == "https://shop.example/llms.txt":
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/robots.txt":
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            return 404, "", {"content-type": "application/xml"}, url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    findings, _, _ = await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/", outcome_records=outcomes
    )

    llms_outcome = next(
        item for item in outcomes if item.check_id == "llms_txt.basic_format"
    )
    assert llms_outcome.outcome in {"issue", "warning", "pass"}
    assert llms_outcome.page_url == "https://shop.example/llms.txt"
    assert any("llms.txt" in item.title.lower() for item in findings)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("robots_status", "expected_outcome"),
    [(200, "pass"), (403, "not_assessed"), (404, "not_assessed"), (500, "error")],
)
async def test_robots_txt_records_check_outcome_for_success_and_unavailable_responses(
    monkeypatch, robots_status, expected_outcome
):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return (
                200,
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">Product</a></body></html>',
                {"content-type": "text/html"},
                url,
            )
        if url == "https://shop.example/products/one":
            return (
                200,
                '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>',
                {"content-type": "text/html"},
                url,
            )
        if url == "https://shop.example/llms.txt":
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/robots.txt":
            body = "User-agent: *\\nAllow: /\\n" if robots_status == 200 else ""
            return robots_status, body, {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            return 404, "", {"content-type": "application/xml"}, url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/", outcome_records=outcomes
    )

    robots_outcome = next(
        item for item in outcomes if item.check_id == "robots_txt.discovery_rules"
    )
    assert robots_outcome.outcome == expected_outcome
    assert robots_outcome.page_url == "https://shop.example/robots.txt"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "final_url", "expected_outcome"),
    [
        (200, "https://shop.example/products/available", "pass"),
        (503, "https://shop.example/products/available", "error"),
        (302, "https://external.example/products/available", "not_assessed"),
    ],
)
async def test_sitemap_discovered_url_status_classifies_success_server_error_and_off_origin_redirect(
    monkeypatch, status, final_url, expected_outcome
):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    sitemap = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<url><loc>https://shop.example/products/available</loc></url></urlset>'
    )

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url in {"https://shop.example/robots.txt", "https://shop.example/llms.txt"}:
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            return 200, sitemap, {"content-type": "application/xml"}, url
        if url == "https://shop.example/products/available":
            return status, "", {"content-type": "text/html"}, final_url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    await crawl_checks.run_bounded_site_crawl("https://shop.example/", outcome_records=outcomes)
    outcome = next(item for item in outcomes if item.check_id == "sitemap.discovered_url_status")
    assert outcome.outcome == expected_outcome
    if expected_outcome == "pass":
        assert "does not establish indexing" in outcome.evidence.lower()
    elif expected_outcome == "error":
        assert "HTTP 503" in outcome.evidence
    else:
        assert "off-origin" in outcome.evidence.lower()


@pytest.mark.asyncio
async def test_sitemap_discovered_url_status_records_fetch_exception_as_error(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    sitemap = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<url><loc>https://shop.example/products/unreachable</loc></url></urlset>'
    )

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url in {"https://shop.example/robots.txt", "https://shop.example/llms.txt"}:
            return 404, "", {"content-type": "text/plain"}, url
        if url == "https://shop.example/sitemap.xml":
            return 200, sitemap, {"content-type": "application/xml"}, url
        if url == "https://shop.example/products/unreachable":
            raise TimeoutError("synthetic timeout")
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    await crawl_checks.run_bounded_site_crawl("https://shop.example/", outcome_records=outcomes)
    outcome = next(item for item in outcomes if item.check_id == "sitemap.discovered_url_status")
    assert outcome.outcome == "error"
    assert "TimeoutError" in outcome.evidence

@pytest.mark.parametrize(
    ("robots", "url", "expected"),
    [
        ("User-agent: *\\nDisallow: /private", "https://shop.example/private", False),
        ("User-agent: *\\nDisallow: /private", "https://shop.example/products/1", True),
        ("User-agent: *\\nDisallow: /products\\nAllow: /products/public", "https://shop.example/products/public/1", True),
        ("User-agent: *\\nDisallow: /products\\nAllow: /products/public", "https://shop.example/products/secret", False),
        ("User-agent: *\\nDisallow: /*?preview=*", "https://shop.example/item?preview=yes", False),
        ("User-agent: OtherBot\\nDisallow: /\\nUser-agent: *\\nDisallow: /private", "https://shop.example/products/1", True),
        ("User-agent: EcommerceAuditBot\\nDisallow: /special", "https://shop.example/special", False),
        ("User-agent: EcommerceAuditBot\\nCrawl-delay: 5\\nUser-agent: *\\nDisallow: /", "https://shop.example/products/1", True),
        ("User-agent: *\\nDisallow: /~customer", "https://shop.example/%7ecustomer/orders", False),
        ("User-agent: *\\nDisallow: /private/item", "https://shop.example/private%2Fitem", True),
    ],
)
def test_robots_rules_are_respected_with_longest_match_and_agent_groups(robots, url, expected):
    rules = crawl_checks._parse_robots_rules(robots, crawl_checks.USER_AGENT)
    assert crawl_checks._robots_path_allowed(url, rules) is expected




def test_product_group_without_inline_variants_is_not_misreported_as_missing_offer_data():
    html = '''
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"https://schema.org/ProductGroup",
     "name":"Blue shirt family","productGroupID":"shirts-1"}
    </script>
    '''
    assert crawl_checks.inspect_product_page_schema_presence(
        html, "https://shop.example/products/blue-shirt"
    ) == []


def test_product_schema_presence_does_not_duplicate_commerce_completeness_findings():
    html = '''
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"https://schema.org/Product","name":"Blue shirt"}
    </script>
    '''
    assert crawl_checks.inspect_product_page_schema_presence(
        html, "https://shop.example/products/blue-shirt"
    ) == []


def test_sensitive_get_form_detects_one_time_codes_and_api_keys_without_reporting_values():
    html = """
    <form method="GET" action="/verify">
      <input name="one_time_code" autocomplete="one-time-code" value="123456">
      <input name="api_key" value="do-not-leak-this">
    </form>
    """
    findings = crawl_checks.inspect_sensitive_get_forms(html, "https://shop.example/verify")

    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert "one_time_code" in findings[0].evidence
    assert "api_key" in findings[0].evidence
    assert "123456" not in findings[0].evidence
    assert "do-not-leak-this" not in findings[0].evidence


def test_sensitive_fields_in_post_form_are_not_reported_as_get_form_risk():
    html = """
    <form method="POST" action="/verify">
      <input name="password" type="password">
      <input name="one_time_code" autocomplete="one-time-code">
    </form>
    """
    assert crawl_checks.inspect_sensitive_get_forms(
        html, "https://shop.example/verify"
    ) == []

@pytest.mark.asyncio
async def test_recursive_crawl_rejects_relative_links_from_off_origin_base(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    first_product = "https://shop.example/products/one"
    second_product = "https://shop.example/products/two"
    unsafe_relative = "https://shop.example/products/relative-from-unsafe-base"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, (
                '<html><head><title>Store</title></head><body>'
                '<a href="/products/one">One</a></body></html>'
            ), {"content-type": "text/html"}, homepage
        if url == first_product:
            return 200, (
                '<html><head><base href="https://outside.example/catalog/">'
                '<title>One</title></head><body>'
                '<a href="relative-from-unsafe-base">Unsafe relative</a>'
                '<a href="https://shop.example/products/two">Safe absolute same-origin</a>'
                '</body></html>'
            ), {"content-type": "text/html"}, first_product
        if url == second_product:
            return 200, '<html><head><title>Two</title></head><body><h1>Two</h1></body></html>', {"content-type": "text/html"}, second_product
        if url in {"https://shop.example/robots.txt", "https://shop.example/llms.txt", "https://shop.example/sitemap.xml"}:
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert first_product in checked
    assert second_product in checked
    assert unsafe_relative not in requested
    assert not any("outside.example" in url for url in requested)



@pytest.mark.asyncio
async def test_crawl_expands_bounded_children_of_secondary_sitemap_indexes(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    primary = "https://shop.example/catalog-main.xml"
    secondary_index = "https://shop.example/catalog-extra-index.xml"
    child_sitemap = "https://shop.example/catalog-extra-products.xml"
    primary_product = "https://shop.example/products/main"
    nested_product = "https://shop.example/products/nested"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 200, (
                f"User-agent: *\\nSitemap: {primary}\\nSitemap: {secondary_index}\\n"
            ), {"content-type": "text/plain"}, url
        if url == primary:
            return 200, (
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<sitemap><loc>{child_sitemap}</loc></sitemap></sitemapindex>'
            ), {"content-type": "application/xml"}, url
        if url == secondary_index:
            return 200, (
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<sitemap><loc>{child_sitemap}?utm_source=duplicate</loc></sitemap></sitemapindex>'
            ), {"content-type": "application/xml"}, url
        if url == child_sitemap:
            return 200, (
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<url><loc>{primary_product}</loc></url>'
                f'<url><loc>{nested_product}</loc></url></urlset>'
            ), {"content-type": "application/xml"}, url
        if url in {primary_product, nested_product}:
            return 200, '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>', {"content-type": "text/html"}, url
        if url in {"https://shop.example/llms.txt", "https://shop.example/sitemap.xml"}:
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, limitations = await crawl_checks.run_bounded_site_crawl(homepage)

    assert primary_product in checked
    assert nested_product in checked
    assert requested.count(child_sitemap) == 1
    assert len(checked) <= crawl_checks.MAX_CRAWL_PAGES


@pytest.mark.asyncio
async def test_secondary_sitemap_relative_children_use_redirected_final_url(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    homepage = "https://shop.example/"
    primary = "https://shop.example/sitemap.xml"
    secondary = "https://shop.example/legacy/index.xml"
    secondary_final = "https://shop.example/redirected/catalog/index.xml"
    expected_child = "https://shop.example/redirected/catalog/products.xml"
    stale_child = "https://shop.example/legacy/products.xml"
    product = "https://shop.example/products/from-redirected-sitemap.xml"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, homepage
        if url == "https://shop.example/robots.txt":
            return 200, f"User-agent: *\nSitemap: {primary}\nSitemap: {secondary}\n", {"content-type": "text/plain"}, url
        if url == primary:
            return 404, "", {"content-type": "text/plain"}, url
        if url == secondary:
            return 200, (
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                '<sitemap><loc>products.xml</loc></sitemap></sitemapindex>'
            ), {"content-type": "application/xml"}, secondary_final
        if url == expected_child:
            return 200, (
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<url><loc>{product}</loc></url></urlset>'
            ), {"content-type": "application/xml"}, expected_child
        if url == product:
            return 200, '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>', {"content-type": "text/html"}, product
        if url in {"https://shop.example/llms.txt"}:
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert expected_child in requested
    assert stale_child not in requested
    assert product in checked


@pytest.mark.asyncio
async def test_discovery_fetches_enforce_same_origin_redirect_boundary(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    observed = {}

    async def fake_safe_get(client, url, allowed_origin=None):
        observed[url] = allowed_origin
        if url == "https://shop.example/":
            return 200, '<html><head><title>Store</title></head><body><a href="/products/one">One</a></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/products/one":
            return 200, '<html><head><title>Product</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url in {
            "https://shop.example/llms.txt",
            "https://shop.example/robots.txt",
            "https://shop.example/sitemap.xml",
        }:
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    for url in (
        "https://shop.example/llms.txt",
        "https://shop.example/robots.txt",
        "https://shop.example/sitemap.xml",
    ):
        assert observed[url] == "https://shop.example/"
    assert observed["https://shop.example/products/one"] == "https://shop.example/"


@pytest.mark.asyncio
async def test_sitemap_discovery_enforces_one_global_document_fetch_budget(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    monkeypatch.setattr(crawl_checks, "MAX_SITEMAP_DOCUMENTS", 2)
    homepage = "https://shop.example/"
    sitemap_urls = [
        "https://shop.example/primary.xml",
        "https://shop.example/secondary.xml",
        "https://shop.example/tertiary.xml",
    ]
    requested_sitemaps = []

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/robots.txt":
            return 200, "\\n".join(f"Sitemap: {item}" for item in sitemap_urls), {"content-type": "text/plain"}, url
        if url == "https://shop.example/llms.txt":
            return 404, "", {"content-type": "text/plain"}, url
        if url in sitemap_urls:
            requested_sitemaps.append(url)
            return 200, (
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<url><loc>https://shop.example/products/{len(requested_sitemaps)}</loc></url>'
                '</urlset>'
            ), {"content-type": "application/xml"}, url
        if url.startswith("https://shop.example/products/"):
            return 200, '<html><head><title>Item</title></head><body></body></html>', {"content-type": "text/html"}, url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, _, limitations = await crawl_checks.run_bounded_site_crawl(homepage)

    assert requested_sitemaps == sitemap_urls[:2]
    assert len(requested_sitemaps) <= crawl_checks.MAX_SITEMAP_DOCUMENTS
    assert any("global limit of 2 documents" in item for item in limitations)


@pytest.mark.asyncio
async def test_product_page_records_property_level_structured_data_outcomes(monkeypatch):
    import json

    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Widget",
        "description": "A useful widget",
        "image": "https://shop.example/widget.jpg",
        "sku": "W-1",
        "offers": {
            "@type": "Offer",
            "price": "24.95",
            "priceCurrency": "USD",
            "availability": "https://schema.org/InStock",
        },
    }
    pages = {
        "https://shop.example/": (
            200,
            '<html><head><title>Store</title></head><body><a href="/products/widget">Widget</a></body></html>',
            {"content-type": "text/html"},
            "https://shop.example/",
        ),
        "https://shop.example/products/widget": (
            200,
            '<html><head><title>Widget</title><script type="application/ld+json">'
            + json.dumps(product)
            + '</script></head><body><h1>Widget</h1></body></html>',
            {"content-type": "text/html"},
            "https://shop.example/products/widget",
        ),
    }

    async def fake_safe_get(client, url, allowed_origin=None):
        if url in pages:
            return pages[url]
        if url in {
            "https://shop.example/robots.txt",
            "https://shop.example/llms.txt",
            "https://shop.example/sitemap.xml",
        }:
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/",
        outcome_records=outcomes,
    )

    product_outcomes = {
        item.check_id: item
        for item in outcomes
        if item.page_url == "https://shop.example/products/widget"
    }
    assert product_outcomes["structured_data.product_name"].outcome == "pass"
    assert product_outcomes["structured_data.product_description"].outcome == "pass"
    assert product_outcomes["structured_data.product_image"].outcome == "pass"
    assert product_outcomes["structured_data.product_identifiers"].outcome == "pass"
    assert product_outcomes["structured_data.offer_price"].outcome == "pass"
    assert product_outcomes["structured_data.offer_currency"].outcome == "pass"
    assert product_outcomes["structured_data.offer_availability"].outcome == "pass"


@pytest.mark.asyncio
async def test_crawl_records_visible_product_offer_consistency_per_product_url(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    pages = {
        "https://shop.example/": (
            200,
            '<html><head><title>Store</title></head><body><a href="/products/widget">Widget</a></body></html>',
            {"content-type": "text/html"},
            "https://shop.example/",
        ),
        "https://shop.example/products/widget": (
            200,
            """
            <html><head><title>Widget</title></head><body>
              <h1>Widget</h1>
              <span class="product-price" data-price="24.99">$24.99</span>
              <span class="currency-code" data-currency="EUR">EUR</span>
              <span class="stock-status">Out of stock</span>
              <script type="application/ld+json">
              {"@type":"Product","name":"Widget","offers":{"@type":"Offer",
               "price":"19.99","priceCurrency":"USD",
               "availability":"https://schema.org/InStock"}}
              </script>
            </body></html>
            """,
            {"content-type": "text/html"},
            "https://shop.example/products/widget",
        ),
    }

    async def fake_safe_get(client, url, allowed_origin=None):
        if url in pages:
            return pages[url]
        if url in {
            "https://shop.example/robots.txt",
            "https://shop.example/llms.txt",
            "https://shop.example/sitemap.xml",
        }:
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    findings, checked, _ = await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/", outcome_records=outcomes
    )

    product_outcomes = {
        item.check_id: item for item in outcomes
        if item.check_id.startswith("structured_data.visible_")
    }
    assert set(product_outcomes) == {
        "structured_data.visible_price_consistency",
        "structured_data.visible_currency_consistency",
        "structured_data.visible_availability_consistency",
        "structured_data.visible_name_consistency",
        "structured_data.visible_sku_consistency",
        "structured_data.visible_gtin_consistency",
    }
    assert all(item.page_url == "https://shop.example/products/widget" for item in product_outcomes.values())
    assert all(
        product_outcomes[check_id].outcome == "issue"
        for check_id in (
            "structured_data.visible_price_consistency",
            "structured_data.visible_currency_consistency",
            "structured_data.visible_availability_consistency",
        )
    )
    assert product_outcomes["structured_data.visible_name_consistency"].outcome == "pass"
    assert product_outcomes["structured_data.visible_sku_consistency"].outcome == "not_assessed"
    assert product_outcomes["structured_data.visible_gtin_consistency"].outcome == "not_assessed"
    assert len([item for item in findings if item.title in {
        "Visible product price differs from structured offer price",
        "Visible product currency differs from structured offer currency",
        "Visible stock status differs from structured offer availability",
    }]) == 3



def test_catalog_query_parameter_signature_classifies_only_value_free_ecommerce_parameters():
    signature = crawl_checks._catalog_query_parameter_signature(
        "https://shop.example/collections/shoes?"
        "filter.v.option.color=red&page=2&sort_by=price-ascending&variant=sku-123&utm_source=ads"
    )

    assert signature is not None
    path, parameters = signature
    assert path == "/collections/shoes"
    assert dict(parameters) == {
        "filter.v.option.color": "filtering",
        "page": "pagination",
        "sort_by": "sorting",
        "variant": "variant",
    }
    assert "red" not in repr(signature)
    assert "sku-123" not in repr(signature)
    assert "price-ascending" not in repr(signature)
    assert "ads" not in repr(signature)
    assert crawl_checks._catalog_query_parameter_signature(
        "https://shop.example/?utm_source=campaign&gclid=tracking"
    ) is None
    assert crawl_checks._catalog_query_parameter_signature(
        "https://shop.example/blog?page=2&sort_by=recent"
    ) is None
    assert crawl_checks._catalog_query_parameter_signature(
        "https://shop.example/collections/shoes?page=2&sort_by=price"
    ) == (
        "/collections/shoes",
        (("page", "pagination"), ("sort_by", "sorting")),
    )


@pytest.mark.asyncio
async def test_bounded_crawl_reports_parameterized_catalog_links_without_persisting_values(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == "https://shop.example/":
            return 200, (
                '<html><head><title>Store</title></head><body>'
                '<a href="/collections/shoes?filter.v.option.color=red&page=2&sort_by=price-ascending&variant=sku-123&utm_source=ads">Filtered shoes</a>'
                '<a href="/?utm_campaign=fall">Tracking only</a>'
                '</body></html>'
            ), {"content-type": "text/html"}, url
        if url == "https://shop.example/collections/shoes":
            return 200, (
                '<html><head><title>Shoes</title></head><body><h1>Shoes</h1></body></html>'
            ), {"content-type": "text/html"}, url
        if url in {
            "https://shop.example/robots.txt",
            "https://shop.example/llms.txt",
            "https://shop.example/sitemap.xml",
        }:
            return 404, "", {"content-type": "text/plain"}, url
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    findings, checked, limitations = await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/", outcome_records=outcomes
    )

    finding = next(item for item in findings if item.title == "Parameterized internal catalog URLs detected")
    assert finding.category == "ecommerce_catalog"
    assert "filter.v.option.color" in finding.evidence
    assert "pagination, sorting, variant" in finding.evidence
    assert "red" not in finding.evidence
    assert "sku-123" not in finding.evidence
    assert "price-ascending" not in finding.evidence
    assert "utm_source" not in finding.evidence
    assert "https://shop.example/collections/shoes" in checked
    assert "https://shop.example/collections/shoes?filter.v.option.color=red" not in requested
    outcome = next(item for item in outcomes if item.check_id == "ecommerce_catalog.parameterized_internal_urls")
    assert outcome.outcome == "warning"
    assert "Query values are intentionally omitted" in outcome.evidence
    assert any("Query values were omitted" in item for item in limitations)


@pytest.mark.asyncio
async def test_bounded_crawl_does_not_flag_tracking_only_query_links(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return 200, '<html><head><title>Store</title></head><body><a href="/?utm_source=newsletter&gclid=abc">Home</a></body></html>', {"content-type": "text/html"}, url
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    findings, _, _ = await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/", outcome_records=outcomes
    )

    assert not any(item.title == "Parameterized internal catalog URLs detected" for item in findings)
    outcome = next(item for item in outcomes if item.check_id == "ecommerce_catalog.parameterized_internal_urls")
    assert outcome.outcome == "not_assessed"
    assert "No product, category, collection, catalog or search page" in outcome.evidence


@pytest.mark.asyncio
async def test_bounded_crawl_passes_query_inventory_only_after_sampling_catalog_page(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)

    async def fake_safe_get(client, url, allowed_origin=None):
        if url == "https://shop.example/":
            return 200, '<html><head><title>Store</title></head><body><a href="/collections/shoes">Shoes</a></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/collections/shoes":
            return 200, '<html><head><title>Shoes</title></head><body><h1>Shoes</h1></body></html>', {"content-type": "text/html"}, url
        return 404, "", {"content-type": "text/plain"}, url

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    outcomes = []
    await crawl_checks.run_bounded_site_crawl(
        "https://shop.example/", outcome_records=outcomes
    )

    outcome = next(item for item in outcomes if item.check_id == "ecommerce_catalog.parameterized_internal_urls")
    assert outcome.outcome == "pass"
    assert "No recognized variant, filter, pagination, sorting or search query patterns" in outcome.evidence

@pytest.mark.asyncio
async def test_sitemap_index_global_duplicates_do_not_consume_child_candidate_limit(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    sitemap = "https://shop.example/sitemap.xml"
    children = [
        "https://shop.example/sitemaps/a.xml",
        "https://shop.example/sitemaps/b.xml",
        "https://shop.example/sitemaps/c.xml",
    ]
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/robots.txt":
            return 404, "", {"content-type": "text/plain"}, url
        if url == sitemap:
            entries = f'<sitemap><loc>{sitemap}</loc></sitemap>' + ''.join(f'<sitemap><loc>{child}</loc></sitemap>' for child in children)
            return 200, '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + entries + '</sitemapindex>', {"content-type": "application/xml"}, url
        if url in children:
            return 200, '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>', {"content-type": "application/xml"}, url
        if url == "https://shop.example/llms.txt":
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    await crawl_checks.run_bounded_site_crawl(homepage)

    assert all(requested.count(child) == 1 for child in children)

@pytest.mark.asyncio
async def test_sitemap_redirect_final_url_is_deduplicated_across_robots_seeds(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    requested_seed = "https://shop.example/legacy/sitemap.xml"
    redirected_final = "https://shop.example/catalog/sitemap.xml"
    product = "https://shop.example/products/from-sitemap"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/robots.txt":
            return 200, f"User-agent: *\nSitemap: {requested_seed}\nSitemap: {redirected_final}\n", {"content-type": "text/plain"}, url
        if url == requested_seed:
            return 200, (
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<url><loc>{product}</loc></url></urlset>'
            ), {"content-type": "application/xml"}, redirected_final
        if url == product:
            return 200, '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/llms.txt":
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl(homepage)

    assert requested.count(requested_seed) == 1
    assert redirected_final not in requested
    assert product in checked

@pytest.mark.asyncio
async def test_sitemap_duplicate_page_urls_do_not_consume_discovery_budget(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    duplicate = "https://shop.example/products/repeated"
    unique = "https://shop.example/products/unique"
    sitemap_entries = (
        ("<url><loc>" + duplicate + "</loc></url>") * 100
        + f"<url><loc>{unique}</loc></url>"
    )
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == "https://shop.example/":
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/sitemap.xml":
            return 200, (
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                + sitemap_entries + '</urlset>'
            ), {"content-type": "application/xml"}, url
        if url in {duplicate, unique}:
            return 200, '<html><head><title>Product</title></head><body><h1>Product</h1></body></html>', {"content-type": "text/html"}, url
        if url in {"https://shop.example/robots.txt", "https://shop.example/llms.txt"}:
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    _, checked, _ = await crawl_checks.run_bounded_site_crawl("https://shop.example/")

    assert duplicate in checked
    assert unique in checked
    assert requested.count(duplicate) == 1
    assert requested.count(unique) == 1


@pytest.mark.asyncio
async def test_redirected_primary_sitemap_alias_does_not_consume_additional_seed_limit(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    primary = "https://shop.example/legacy/sitemap.xml"
    redirected_final = "https://shop.example/catalog/sitemap.xml"
    extra_a = "https://shop.example/sitemaps/a.xml"
    extra_b = "https://shop.example/sitemaps/b.xml"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/robots.txt":
            return 200, (
                f"User-agent: *\nSitemap: {primary}\nSitemap: {redirected_final}\n"
                f"Sitemap: {extra_a}\nSitemap: {extra_b}\n"
            ), {"content-type": "text/plain"}, url
        if url == primary:
            return 200, '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>', {"content-type": "application/xml"}, redirected_final
        if url in {extra_a, extra_b}:
            return 200, '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>', {"content-type": "application/xml"}, url
        if url == "https://shop.example/llms.txt":
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    await crawl_checks.run_bounded_site_crawl(homepage)

    assert requested.count(primary) == 1
    assert redirected_final not in requested
    assert requested.count(extra_a) == 1
    assert requested.count(extra_b) == 1



@pytest.mark.asyncio
async def test_redirected_secondary_sitemap_aliases_do_not_consume_unique_seed_limit(monkeypatch):
    monkeypatch.setattr(crawl_checks.aiohttp, "ClientSession", FakeClientSession)
    monkeypatch.setattr(crawl_checks, "probe_common_exposure_paths", _empty_exposure)
    monkeypatch.setattr(crawl_checks, "inspect_transport_security", _empty_transport)
    homepage = "https://shop.example/"
    primary = "https://shop.example/legacy/sitemap.xml"
    redirected_final = "https://shop.example/catalog/sitemap.xml"
    alias_a = "https://shop.example/legacy/alias-a.xml"
    alias_b = "https://shop.example/legacy/alias-b.xml"
    extra_a = "https://shop.example/sitemaps/a.xml"
    extra_b = "https://shop.example/sitemaps/b.xml"
    requested = []

    async def fake_safe_get(client, url, allowed_origin=None):
        requested.append(url)
        if url == homepage:
            return 200, '<html><head><title>Store</title></head><body></body></html>', {"content-type": "text/html"}, url
        if url == "https://shop.example/robots.txt":
            return 200, (
                f"User-agent: *\\nSitemap: {primary}\\nSitemap: {redirected_final}\\n"
                f"Sitemap: {alias_a}\\nSitemap: {alias_b}\\n"
                f"Sitemap: {extra_a}\\nSitemap: {extra_b}\\n"
            ), {"content-type": "text/plain"}, url
        empty_sitemap = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>'
        if url == primary:
            return 200, empty_sitemap, {"content-type": "application/xml"}, redirected_final
        if url in {alias_a, alias_b}:
            return 200, empty_sitemap, {"content-type": "application/xml"}, redirected_final
        if url in {extra_a, extra_b}:
            return 200, empty_sitemap, {"content-type": "application/xml"}, url
        if url == "https://shop.example/llms.txt":
            return 404, "", {"content-type": "text/plain"}, url
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(crawl_checks, "_safe_get", fake_safe_get)
    await crawl_checks.run_bounded_site_crawl(homepage)

    assert requested.count(primary) == 1
    assert redirected_final not in requested
    assert requested.count(alias_a) == 1
    assert requested.count(alias_b) == 1
    assert requested.count(extra_a) == 1
    assert requested.count(extra_b) == 1
