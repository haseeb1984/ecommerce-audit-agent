import main


def _capture_messages(monkeypatch):
    messages = []
    monkeypatch.setattr(main, "_send_email_message", messages.append)
    return messages


def test_customer_login_and_email_change_messages_are_single_use_challenges(monkeypatch):
    messages = _capture_messages(monkeypatch)

    main._send_account_login_code("customer@example.test", "login-code")
    main._send_account_email_change_code("new@example.test", "change-code")

    assert len(messages) == 2
    login, email_change = messages
    assert login["To"] == "customer@example.test"
    assert login["Subject"] == "Your E-commerce Audit Agent sign-in code"
    assert "login-code" in login.get_content()
    assert "expires in 10 minutes and can be used once" in login.get_content()
    assert email_change["To"] == "new@example.test"
    assert email_change["Subject"] == "Verify your new E-commerce Audit Agent account email"
    assert "change-code" in email_change.get_content()
    assert "existing account email remains active until this code is verified" in email_change.get_content()


def test_license_email_contains_provisioned_plan_and_private_key(monkeypatch):
    messages = _capture_messages(monkeypatch)

    main._send_license_email(
        "owner@example.test",
        "one-time-license-secret",
        "pro",
        250,
    )

    assert len(messages) == 1
    message = messages[0]
    assert message["To"] == "owner@example.test"
    assert "one-time-license-secret" in message.get_content()
    assert "Plan: pro" in message.get_content()
    assert "Monthly audit allowance: 250" in message.get_content()


def test_agency_invitation_email_uses_validated_https_single_use_link(monkeypatch):
    messages = _capture_messages(monkeypatch)
    monkeypatch.setenv("PUBLIC_APP_URL", "https://app.example.test/")

    main._send_agency_invitation_email(
        "teammate@example.test",
        "single-use-invite-token",
        "owner@example.test",
        "analyst",
    )

    assert len(messages) == 1
    message = messages[0]
    assert message["To"] == "teammate@example.test"
    assert "https://app.example.test/app?agency_invitation=single-use-invite-token" in message.get_content()
    assert "within 48 hours" in message.get_content()
    assert "single-use" in message.get_content()


def test_report_email_preserves_pdf_bytes_and_scope_disclaimer(monkeypatch):
    messages = _capture_messages(monkeypatch)
    pdf_bytes = b"%PDF-1.7\nmock-report\n"

    main._send_pdf_email(
        "recipient@example.test",
        "shop.example.test",
        481,
        pdf_bytes,
    )

    assert len(messages) == 1
    message = messages[0]
    assert message["To"] == "recipient@example.test"
    assert message["Subject"] == "Your e-commerce audit report for shop.example.test"
    body = message.get_body(preferencelist=("plain",))
    assert body is not None
    assert "does not claim complete security, WCAG conformance" in body.get_content()
    attachments = list(message.iter_attachments())
    assert len(attachments) == 1
    assert attachments[0].get_filename() == "ecommerce-audit-481.pdf"
    assert attachments[0].get_content_type() == "application/pdf"
    assert attachments[0].get_payload(decode=True) == pdf_bytes
