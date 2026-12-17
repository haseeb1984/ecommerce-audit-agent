import hashlib
from pathlib import Path
import pytest
from fastapi import HTTPException

from hostinger_models import WordPressInstallation, WordPressSiteLinkChallenge
from wordpress_identity_api import _normalize_site_url, _token_digest, WordPressLinkClaim


PORTAL = Path(__file__).resolve().parents[1] / "customer_portal.html"


def _portal():
    return PORTAL.read_text(encoding="utf-8")


def _handler(source, start_marker, end_marker):
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def test_wordpress_link_challenge_schema_is_license_scoped_and_single_use():
    columns = set(WordPressSiteLinkChallenge.__table__.columns.keys())
    assert {"id", "license_key", "token_hash", "expires_at", "consumed_at", "created_at"} <= columns
    assert WordPressSiteLinkChallenge.__table__.c.token_hash.unique


def test_wordpress_installation_records_linked_wp_user_identity():
    columns = set(WordPressInstallation.__table__.columns.keys())
    assert {"license_key", "site_host", "wordpress_user_id", "wordpress_user_login"} <= columns


def test_wordpress_site_url_is_normalized_to_https_origin_and_path():
    assert _normalize_site_url("https://Shop.Example.com/store/") == (
        "https://shop.example.com/store/", "shop.example.com"
    )


@pytest.mark.parametrize("url", [
    "http://shop.example.com/",
    "https://user:pass@shop.example.com/",
    "https://shop.example.com/?token=secret",
    "https://shop.example.com/#fragment",
    "https://shop.example.com:8443/",
])
def test_wordpress_link_rejects_unsafe_site_urls(url):
    with pytest.raises(HTTPException):
        _normalize_site_url(url)


@pytest.mark.parametrize("url", [
    "https://-example.com/",
    "https://example-.com/",
    "https://example..com/",
    "https://example.com../",
    "https://exa_mple.com/",
    "https://" + ("a" * 64) + ".com/",
])
def test_wordpress_link_rejects_invalid_dns_hostnames(url):
    with pytest.raises(HTTPException):
        _normalize_site_url(url)


def test_wordpress_link_accepts_valid_hyphenated_multilabel_hostname():
    assert _normalize_site_url("https://Shop-2.Example.co.uk/") == (
        "https://shop-2.example.co.uk/", "shop-2.example.co.uk"
    )


def test_wordpress_link_token_is_stored_as_sha256_digest():
    token = "a" * 48
    assert _token_digest(token) == hashlib.sha256(token.encode("utf-8")).hexdigest()
    assert _token_digest(token) != token


def test_wordpress_link_claim_requires_positive_wp_user_id():
    with pytest.raises(Exception):
        WordPressLinkClaim(
            token="t" * 48,
            site_url="https://shop.example.com/",
            wp_user_id=0,
            wp_user_login="storeadmin",
            wp_user_email="admin@example.com",
        )


def test_wordpress_identity_routes_are_registered_in_the_saas_application():
    import main

    paths = set(main.app.openapi()["paths"])
    assert "/api/v1/account/wordpress-link/challenges" in paths
    assert "/api/v1/integrations/wordpress/sites/claim" in paths


def test_wordpress_identity_forward_migration_matches_model_contract():
    from pathlib import Path

    migration = Path("migrations/20261103_wordpress_identity_linking.sql").read_text()
    assert "wordpress_user_id" in migration
    assert "wordpress_user_login" in migration
    assert "wordpress_site_link_challenges" in migration


def test_wordpress_plugin_uses_admin_nonce_for_identity_claim():
    from pathlib import Path

    plugin = Path("wordpress-plugin/ecommerce-audit-agent/ecommerce-audit-agent.php").read_text()
    assert "admin_post_eaa_link_customer_identity" in plugin
    assert "wp_verify_nonce($nonce, 'eaa_link_customer_identity')" in plugin
    assert "eaa_wp_dashboard_capability()" in plugin
    assert "/api/v1/integrations/wordpress/sites/claim" in plugin


def test_wordpress_disconnect_clears_license_scoped_identity_metadata():
    plugin = Path("wordpress-plugin/ecommerce-audit-agent/ecommerce-audit-agent.php").read_text(encoding="utf-8")
    start = plugin.index("function eaa_wp_clear_identity_link_settings")
    end = plugin.index("add_action('admin_menu'", start)
    lifecycle = plugin[start:end]

    assert "identity_site_id" in lifecycle
    assert "identity_wp_user_login" in lifecycle
    assert "identity_linked_at" in lifecycle
    assert lifecycle.count("eaa_wp_clear_identity_link_settings($settings);") == 3
    assert lifecycle.index("agency/sites/disconnect") < lifecycle.index("eaa_wp_clear_identity_link_settings($settings);")
    assert lifecycle.index("sites/disconnect") < lifecycle.rindex("eaa_wp_clear_identity_link_settings($settings);")


def test_wordpress_identity_claim_locks_canonical_license_before_operational_challenge():
    import inspect
    from wordpress_identity_api import claim_wordpress_site_identity

    source = inspect.getsource(claim_wordpress_site_identity)
    reference_read = source.index("challenge_reference = await operational_db.scalar")
    canonical_lock = source.index(".with_for_update()", reference_read)
    locked_challenge_read = source.index("challenge = await operational_db.scalar", canonical_lock)
    operational_lock = source.index(".with_for_update()", locked_challenge_read)

    assert reference_read < canonical_lock < locked_challenge_read < operational_lock
    assert "All identity mutations acquire the canonical PostgreSQL license lock" in source



def test_wordpress_identity_claim_rechecks_token_expiry_after_both_database_locks():
    import inspect
    from wordpress_identity_api import claim_wordpress_site_identity

    source = inspect.getsource(claim_wordpress_site_identity)
    license_lock = source.index(".with_for_update()")
    challenge_lock = source.index(".with_for_update()", license_lock + 1)
    expiry_check = source.index("expires_at <= now")
    refreshed_clock = source.rindex("now = datetime.now(timezone.utc)", 0, expiry_check)

    assert license_lock < challenge_lock < refreshed_clock < expiry_check


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://192.0.2.10/store/", ("https://192.0.2.10/store/", "192.0.2.10")),
        ("https://[2001:0db8::1]/", ("https://[2001:db8::1]/", "2001:db8::1")),
        ("https://[2001:db8::1]:443/shop", ("https://[2001:db8::1]/shop/", "2001:db8::1")),
    ],
)
def test_wordpress_site_url_normalizes_ipv4_and_ipv6_literals(url, expected):
    assert _normalize_site_url(url) == expected


@pytest.mark.parametrize("url", [
    "https://999.999.999.999/",
    "https://192.0.2.999/",
    "https://[2001:db8::gg]/",
    "https://[fe80::1%25eth0]/",
])
def test_wordpress_site_url_rejects_malformed_ip_literals(url):
    with pytest.raises(HTTPException):
        _normalize_site_url(url)


def test_remote_agency_disconnect_clears_identity_and_cached_status_metadata():
    from pathlib import Path

    plugin = Path("wordpress-plugin/ecommerce-audit-agent/ecommerce-audit-agent.php").read_text(encoding="utf-8")
    start = plugin.index("function eaa_wp_sync_site_status")
    end = plugin.index("if (empty($settings['license_key'])", start)
    agency_sync = plugin[start:end]

    assert "agency/sites/status" in agency_sync
    unset_start = agency_sync.index("unset(")
    unset_end = agency_sync.index(");", unset_start)
    assert "$settings['last_status']" in agency_sync[unset_start:unset_end]
    assert "eaa_wp_clear_identity_link_settings($settings);" in agency_sync


def test_remote_customer_disconnect_clears_linked_identity_metadata():
    from pathlib import Path

    plugin = Path("wordpress-plugin/ecommerce-audit-agent/ecommerce-audit-agent.php").read_text(encoding="utf-8")
    start = plugin.index("function eaa_wp_sync_site_status")
    end = plugin.index("update_option(EAA_WP_OPTION, $settings, false);", start)
    customer_sync = plugin[end:]
    remote_disconnect = customer_sync[customer_sync.index("This site was disconnected from your SaaS account") - 400:
                                     customer_sync.index("This site was disconnected from your SaaS account")]

    assert "eaa_wp_clear_identity_link_settings($settings);" in remote_disconnect

def test_copy_wordpress_code_does_not_update_status_after_account_switch():
    source = _portal()
    handler = _handler(source, '  $("copyWordPressLinkCode").addEventListener', '  $("hideWordPressLinkCode").addEventListener')
    assert "const operationSessionVersion = accountSessionVersion;" in handler
    assert handler.count("if (operationSessionVersion === accountSessionVersion) setStatus") == 2
