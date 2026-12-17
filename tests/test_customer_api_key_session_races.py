from pathlib import Path


def test_customer_api_key_clipboard_feedback_cannot_cross_account_switch():
    portal = Path("customer_portal.html").read_text(encoding="utf-8")
    start = portal.index('  $("copyApiKey").addEventListener')
    end = portal.index('  $("hideApiKey").addEventListener', start)
    source = portal[start:end]

    assert "const operationSessionVersion = accountSessionVersion;" in source
    assert "const keyToCopy = newlyCreatedApiKey;" in source
    assert "if (operationSessionVersion === accountSessionVersion)" in source
