import pytest
from fastapi import HTTPException

from main import _ensure_wordpress_site_capacity


def test_first_wordpress_site_can_be_connected():
    _ensure_wordpress_site_capacity(active_count=0, existing_is_active=False)


def test_same_active_wordpress_site_can_refresh_registration():
    _ensure_wordpress_site_capacity(active_count=1, existing_is_active=True)


def test_disconnected_site_can_be_reactivated_when_no_other_site_is_active():
    _ensure_wordpress_site_capacity(active_count=0, existing_is_active=False)


def test_second_active_wordpress_site_is_rejected():
    with pytest.raises(HTTPException) as exc:
        _ensure_wordpress_site_capacity(active_count=1, existing_is_active=False)
    assert exc.value.status_code == 409
    assert "Disconnect it before connecting another site" in exc.value.detail


import pytest
from fastapi import HTTPException

from main import _normalize_wordpress_registration_url


def test_wordpress_registration_url_rejects_non_numeric_port():
    with pytest.raises(HTTPException) as exc:
        _normalize_wordpress_registration_url("https://example.com:notaport/")
    assert exc.value.status_code == 422


def test_wordpress_registration_url_rejects_nonstandard_https_port():
    with pytest.raises(HTTPException) as exc:
        _normalize_wordpress_registration_url("https://example.com:8443/")
    assert exc.value.status_code == 422


def test_wordpress_registration_url_accepts_and_normalizes_standard_https_port():
    assert _normalize_wordpress_registration_url("https://EXAMPLE.com:443/store/") == (
        "https://example.com/store/",
        "example.com",
    )


def test_wordpress_registration_url_rejects_invalid_dns_label_boundaries():
    for value in (
        "https://-example.com/",
        "https://example-.com/",
        "https://example..com/",
        "https://exa_mple.com/",
        "https://" + ("a" * 64) + ".com/",
    ):
        with pytest.raises(HTTPException) as exc:
            _normalize_wordpress_registration_url(value)
        assert exc.value.status_code == 422


def test_wordpress_registration_url_accepts_valid_multi_label_hostname():
    assert _normalize_wordpress_registration_url("https://shop-2.example.co.uk/") == (
        "https://shop-2.example.co.uk/",
        "shop-2.example.co.uk",
    )


def test_wordpress_registration_url_rejects_non_https_and_credentials():
    for value in (
        "http://example.com/",
        "https://user:password@example.com/",
    ):
        with pytest.raises(HTTPException) as exc:
            _normalize_wordpress_registration_url(value)
        assert exc.value.status_code == 422


def test_wordpress_registration_url_rejects_query_and_fragment():
    for value in (
        "https://example.com/?token=value",
        "https://example.com/#section",
    ):
        with pytest.raises(HTTPException) as exc:
            _normalize_wordpress_registration_url(value)
        assert exc.value.status_code == 422


def test_standard_and_agency_registration_share_url_validation():
    import inspect
    import main

    assert "_normalize_wordpress_registration_url(payload.site_url)" in inspect.getsource(main.register_wordpress_site)
    assert "_normalize_wordpress_registration_url(payload.site_url)" in inspect.getsource(main.register_agency_wordpress_site)
