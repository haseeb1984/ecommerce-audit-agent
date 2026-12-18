"""Bounded detection of versioned frontend CDN dependencies and OSV advisories.

This is not a complete software composition analysis: it only sees package versions
explicitly visible in supported script, stylesheet and module-preload URL patterns
on the initial HTML response.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import aiohttp

from audit_checks import AuditFinding, _finding


MAX_DEPENDENCIES = 20
MAX_OSV_RESPONSE_BYTES = 1_000_000
OSV_QUERY_URL = "https://api.osv.dev/v1/querybatch"
_VERSION = r"(?P<version>\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?)"


async def _read_limited_response(response, limit: int) -> bytes:
    """Read an HTTP response incrementally and stop as soon as its byte budget is exceeded."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.content.iter_chunked(65536):
        total += len(chunk)
        if total > limit:
            raise ValueError("OSV response exceeded the configured size limit")
        chunks.append(chunk)
    return b"".join(chunks)


class _ScriptSourceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: list[str] = []
        self.resources: list[dict[str, str]] = []
        self.resource_sample_capped = False

    def handle_starttag(self, tag: str, attrs) -> None:
        tag_name = tag.lower()
        values = {key.lower(): value or "" for key, value in attrs}
        resource_kind = ""
        if tag_name == "script":
            source = values.get("src", "").strip()
            resource_kind = "script"
        elif tag_name == "link":
            rel_tokens = {token.lower() for token in values.get("rel", "").split()}
            asset_type = values.get("as", "").lower()
            is_stylesheet = "stylesheet" in rel_tokens
            is_style_preload = "preload" in rel_tokens and asset_type == "style"
            is_script_preload = (
                "modulepreload" in rel_tokens
                or ("preload" in rel_tokens and asset_type == "script")
            )
            source = values.get("href", "").strip() if is_stylesheet or is_style_preload or is_script_preload else ""
            resource_kind = "style" if is_stylesheet or is_style_preload else "script"
        else:
            source = ""
        if source:
            if len(self.sources) >= 200:
                self.resource_sample_capped = True
            else:
                self.sources.append(source)
                self.resources.append({
                    "url": source,
                    "kind": resource_kind,
                    "integrity": values.get("integrity", "").strip(),
                    "crossorigin": values.get("crossorigin", "").strip().lower(),
                })


def extract_versioned_dependencies(html: str, page_url: str) -> list[dict[str, str]]:
    """Recognize common versioned CDN script, stylesheet and module-preload URL forms."""
    parser = _ScriptSourceParser()
    parser.feed(html)
    found: dict[tuple[str, str], dict[str, str]] = {}
    for source in parser.sources:
        try:
            parsed = urlsplit(urljoin(page_url, source))
            host = (parsed.hostname or "").lower()
            path = parsed.path
        except (ValueError, UnicodeError):
            continue

        package = version = ""
        if host in {"cdn.jsdelivr.net", "unpkg.com"}:
            # npm URLs: /npm/jquery@3.7.1/dist/jquery.min.js and
            # /npm/@scope/package@1.2.3/file.js
            match = re.search(
                r"/npm/(?P<package>@[^/]+/[^/@]+|[^/@]+)@" + _VERSION + r"(?:/|$)",
                path,
            )
            if not match:
                match = re.search(r"/(?P<package>@[^/]+/[^/@]+|[^/@]+)@" + _VERSION + r"(?:/|$)", path)
            if match:
                package, version = match.group("package"), match.group("version")
        elif host in {"cdnjs.cloudflare.com", "ajax.googleapis.com"}:
            match = re.search(r"/ajax/libs/(?P<package>[A-Za-z0-9_.-]+)/" + _VERSION + r"(?:/|$)", path)
            if match:
                package, version = match.group("package"), match.group("version")
        elif host == "code.jquery.com":
            match = re.search(r"/jquery-" + _VERSION + r"(?:\.min)?\.js$", path, re.I)
            if match:
                package, version = "jquery", match.group("version")
            else:
                match = re.search(r"/ui/" + _VERSION + r"/", path, re.I)
                if match and path.lower().endswith((".js", ".css")):
                    package, version = "jquery-ui", match.group("version")

        if package and version:
            key = (package.lower(), version)
            found[key] = {"name": package, "version": version, "ecosystem": "npm"}
        if len(found) >= MAX_DEPENDENCIES:
            break
    return list(found.values())


def inspect_subresource_integrity(html: str, page_url: str) -> tuple[list[AuditFinding], str, str]:
    """Review SRI metadata on cross-origin scripts/styles in the initial HTML."""
    parser = _ScriptSourceParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception as exc:
        return [], "not_assessed", f"External resource integrity metadata could not be parsed ({type(exc).__name__})."

    def normalized_host(host: str) -> str:
        return host.encode("idna").decode("ascii").lower().rstrip(".")

    try:
        page = urlsplit(page_url)
        page_explicit_port = page.port
        if page_explicit_port is not None and not 1 <= page_explicit_port <= 65535:
            raise ValueError("Invalid audited page port")
        page_port = page_explicit_port if page_explicit_port is not None else (443 if page.scheme.lower() == "https" else 80)
        page_origin = (page.scheme.lower(), normalized_host(page.hostname or ""), page_port)
    except (ValueError, UnicodeError):
        return [], "not_assessed", "The audited page origin was invalid; external resource integrity could not be assessed."

    external_resources: list[dict[str, str]] = []
    for resource in parser.resources:
        try:
            parts = urlsplit(urljoin(page_url, resource["url"]))
            if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
                continue
            if parts.username is not None or parts.password is not None:
                continue
            explicit_port = parts.port
            if explicit_port is not None and not 1 <= explicit_port <= 65535:
                continue
            port = explicit_port if explicit_port is not None else (443 if parts.scheme.lower() == "https" else 80)
            origin = (parts.scheme.lower(), normalized_host(parts.hostname), port)
        except (ValueError, UnicodeError):
            continue
        if origin != page_origin:
            external_resources.append(resource)

    if not external_resources:
        cap_note = " The parser reached its 200-resource limit, so additional references may exist." if parser.resource_sample_capped else ""
        return [], "not_assessed", "No cross-origin script or stylesheet references were detected in the bounded initial-HTML resource sample; runtime-loaded resources were not inspected." + cap_note

    missing: list[str] = []
    malformed: list[str] = []
    missing_cors: list[str] = []
    for resource in external_resources[:MAX_DEPENDENCIES]:
        tokens = resource["integrity"].split()
        valid_integrity = False
        for token in tokens:
            match = re.fullmatch(r"(sha256|sha384|sha512)-([A-Za-z0-9+/]+={0,2})(?:\?.*)?", token)
            if not match:
                continue
            try:
                digest = base64.b64decode(match.group(2), validate=True)
            except (ValueError, binascii.Error):
                continue
            expected_length = {"sha256": 32, "sha384": 48, "sha512": 64}[match.group(1)]
            if len(digest) == expected_length:
                valid_integrity = True
                break
        if not tokens:
            missing.append(resource["kind"])
        elif not valid_integrity:
            malformed.append(resource["kind"])
        elif resource["crossorigin"] not in {"anonymous", "use-credentials"}:
            missing_cors.append(resource["kind"])

    inspected = min(len(external_resources), MAX_DEPENDENCIES)
    omitted = max(0, len(external_resources) - inspected)
    if missing or malformed or missing_cors or omitted or parser.resource_sample_capped:
        evidence = (
            f"Cross-origin script/stylesheet references inspected: {inspected} of {len(external_resources)}; "
            f"missing integrity metadata: {len(missing)}; malformed/unusable integrity metadata: {len(malformed)}; "
            f"valid integrity without an explicit crossorigin mode: {len(missing_cors)}; "
            f"additional references beyond the cap: {omitted}; HTML parser cap reached: {parser.resource_sample_capped}. This is a source-level review signal; "
            "the remote response's CORS behavior and actual downloaded bytes were not verified."
        )
        finding = _finding(
            "security_dependency",
            "Cross-origin frontend assets need subresource-integrity review",
            "manual_review_required",
            "low",
            evidence,
            "Subresource Integrity can let browsers verify that a fetched cross-origin script or stylesheet matches an expected cryptographic digest. Missing or unusable metadata increases reliance on the third-party host and does not by itself prove that an asset was tampered with.",
            "For stable third-party assets, pin an immutable version and add a valid sha256/sha384/sha512 integrity value with an appropriate crossorigin mode. For frequently changing assets, consider self-hosting and an explicit update process.",
            ["Review each cross-origin script and stylesheet in the rendered page source.", "Generate SRI hashes from the exact approved asset bytes.", "Confirm the provider returns compatible CORS headers and that the page still loads after enabling SRI."],
            page_url,
        )
        return [finding], "warning", evidence

    evidence = (
        f"All {inspected} sampled cross-origin script/stylesheet references included a syntactically valid SRI digest "
        "and an explicit crossorigin mode. The remote bytes and CORS response were not independently verified."
    )
    return [], "pass", evidence


async def inspect_client_dependency_versions(html: str, page_url: str) -> tuple[list[AuditFinding], list[str]]:
    """Query OSV for a capped set of versioned frontend assets visible in HTML URLs."""
    dependencies = extract_versioned_dependencies(html, page_url)
    if not dependencies:
        finding = _finding(
            "security_dependency",
            "Frontend dependency vulnerabilities not assessed",
            "not_tested",
            "info",
            "No supported, explicitly versioned frontend CDN script, stylesheet or module-preload URL was detected in the initial HTML.",
            "This does not mean the site has no dependencies or vulnerabilities. Bundled/minified assets, self-hosted scripts, dynamic imports, package manifests, and dependencies loaded after interaction are outside this narrow detector.",
            "For meaningful dependency coverage, review the site's package manifest and lockfile with a software composition analysis tool, then verify findings against the deployed asset versions.",
            ["Review package.json and the corresponding lockfile where available.", "Run a dependency scanner such as OSV-Scanner or the package manager's audit command.", "Confirm deployed production assets match the reviewed dependency versions."],
            page_url,
        )
        return [finding], [
            "Target-site dependency vulnerability coverage is limited to explicitly versioned frontend CDN script, stylesheet and module-preload URLs in the initial HTML; bundled and self-hosted dependencies are not inventoried."
        ]

    try:
        timeout = aiohttp.ClientTimeout(total=5.0)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            async with session.post(
                OSV_QUERY_URL,
                json={
                    "queries": [
                        {"package": {"name": item["name"], "ecosystem": item["ecosystem"]}, "version": item["version"]}
                        for item in dependencies
                    ]
                },
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise RuntimeError(f"OSV returned HTTP {response.status}")
                raw_payload = await _read_limited_response(response, MAX_OSV_RESPONSE_BYTES)
                payload = json.loads(raw_payload)
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list) or len(results) != len(dependencies):
            raise ValueError("OSV response did not match the submitted dependency list")
        # A malformed per-item response must never be interpreted as a clean scan.
        for result in results:
            if not isinstance(result, dict):
                raise ValueError("OSV response contained a malformed result")
            vulnerabilities = result.get("vulns", [])
            if not isinstance(vulnerabilities, list) or any(
                not isinstance(vulnerability, dict)
                or not isinstance(vulnerability.get("id"), str)
                or not vulnerability.get("id", "").strip()
                for vulnerability in vulnerabilities
            ):
                raise ValueError("OSV response contained malformed advisory data")
    except Exception as exc:
        return [
            _finding(
                "security_dependency",
                "Frontend dependency vulnerability lookup incomplete",
                "not_tested",
                "info",
                f"Detected {len(dependencies)} versioned frontend CDN asset reference(s), but the OSV lookup did not complete ({type(exc).__name__}).",
                "No conclusion about known vulnerabilities can be drawn when the advisory lookup is unavailable or malformed.",
                "Retry the lookup and separately run a package-manifest/lockfile scan. This limited CDN check is not a substitute for full dependency inventory.",
                ["Retry the audit when the OSV service is reachable.", "Review the detected versions in a package-aware vulnerability scanner."],
                page_url,
            )
        ], [
            "The OSV dependency-advisory lookup was unavailable or returned an unusable response; detected versions remain unverified."
        ]

    findings: list[AuditFinding] = []
    matched_count = 0
    checked_without_match = 0
    for dependency, result in zip(dependencies, results):
        vulnerabilities = result.get("vulns", []) if isinstance(result, dict) else []
        if not isinstance(vulnerabilities, list):
            vulnerabilities = []
        ids = []
        for vuln in vulnerabilities[:10]:
            if isinstance(vuln, dict):
                vuln_id = str(vuln.get("id") or "").strip()
                if vuln_id:
                    ids.append(vuln_id[:80])
        ids = list(dict.fromkeys(ids))
        if ids:
            matched_count += 1
            findings.append(_finding(
                "security_dependency",
                "Versioned frontend dependency has matching OSV advisories",
                "manual_review_required",
                "medium",
                f"Detected {dependency['name']} {dependency['version']} in a public frontend asset URL; OSV returned {len(ids)} advisory ID(s): {', '.join(ids)}. The asset contents were not downloaded or independently verified.",
                "The advisory service associates this declared package/version with known vulnerability records. Confirm the served asset really corresponds to that package and version and review each advisory's affected-version range and conditions before treating it as exploitable.",
                "Upgrade to a supported, patched release after checking compatibility, then retest storefront behavior and rerun the advisory scan. Do not rely on URL version strings alone as proof of the exact served code.",
                ["Verify the script URL and deployed asset provenance.", "Review each advisory and its affected-version conditions.", "Update the dependency through the site's normal release process and rerun checks."],
                page_url,
            ))
        else:
            checked_without_match += 1

    if not findings:
        findings.append(_finding(
            "security_dependency",
            "No matching OSV advisories returned for detected frontend CDN versions",
            "verified",
            "info",
            f"OSV returned no matching advisory records for {checked_without_match} detected versioned frontend CDN asset reference(s): "
            + ", ".join(f"{item['name']} {item['version']}" for item in dependencies[:10])
            + ("; additional detected references are omitted." if len(dependencies) > 10 else "."),
            "No matching OSV records were returned for these detected references at check time. This is not proof that the site is free of vulnerabilities or that the inventory is complete.",
            "Keep dependencies updated and scan the complete package manifest/lockfile, bundled assets, and server-side components with a software composition analysis tool.",
            ["Review the package manifest and lockfile.", "Check the current OSV advisory results and run a full dependency scanner.", "Confirm production assets match the detected versions."],
            page_url,
        ))
    limitations = [
        f"Target dependency scan queried OSV for {len(dependencies)} explicitly versioned frontend CDN asset reference(s); it does not inventory server-side packages, lockfiles, bundled/self-hosted assets, or runtime-loaded dependencies."
    ]
    return findings, limitations
