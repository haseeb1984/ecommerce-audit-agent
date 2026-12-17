"""Regression tests for customer device-session UI race protection."""

from pathlib import Path


PORTAL = Path(__file__).resolve().parents[1] / "customer_portal.html"


def _portal():
    return PORTAL.read_text(encoding="utf-8")


def _device_loader(source):
    start = source.index("  async function loadDeviceSessions() {")
    end = source.index("  async function loadWordPressSites(", start)
    return source[start:end]


def _handler(source, start_marker, end_marker):
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def test_copy_wordpress_code_does_not_update_status_after_account_switch():
    source = _portal()
    handler = _handler(source, '  $("copyWordPressLinkCode").addEventListener', '  $("hideWordPressLinkCode").addEventListener')
    assert "const operationSessionVersion = accountSessionVersion;" in handler
    assert handler.count("if (operationSessionVersion === accountSessionVersion) setStatus") == 2
