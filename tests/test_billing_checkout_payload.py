from pathlib import Path

import pytest
from fastapi import Response

import main


class EmptyRows:
    def scalars(self):
        return self

    def all(self):
        return []


class CheckoutSession:
    async def scalar(self, _query):
        return None

    async def execute(self, _query):
        return EmptyRows()


@pytest.mark.asyncio
async def test_checkout_explicitly_enables_paddle_hosted_checkout(monkeypatch):
    captured = {}

    async def fake_to_thread(function, *args):
        captured["function"] = function
        captured["args"] = args
        return {
            "data": {
                "id": "txn_checkout123",
                "checkout": {"url": "https://pay.paddle.com/checkout/session"},
            }
        }

    async def fake_plans(_db, active_only=True):
        assert active_only is True
        return [{
            "tier": "starter",
            "price_id": "pri_starter_123",
        }]

    async def no_op_lock(_db, _resource_id, _parameter_name="subscription_id"):
        return None

    monkeypatch.setenv("PADDLE_API_KEY", "configured-test-key")
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "configured-test-secret")
    monkeypatch.delenv("PADDLE_CHECKOUT_URL", raising=False)
    monkeypatch.setattr(main, "_smtp_configuration_status", lambda: {"configured": True, "issues": []})
    monkeypatch.setattr(main, "_db_payment_plans", fake_plans)
    monkeypatch.setattr(main, "_lock_paddle_webhook_resource", no_op_lock)
    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    response = Response()
    result = await main.create_paddle_checkout(
        main.PaddleCheckoutRequest(tier="starter", email="buyer@example.com"),
        response,
        CheckoutSession(),
    )

    assert result["checkout_url"] == "https://pay.paddle.com/checkout/session"
    assert captured["function"] is main._paddle_api_request
    transaction = captured["args"][2]
    assert transaction["enable_checkout"] is True
    assert transaction["items"] == [{"price_id": "pri_starter_123", "quantity": 1}]


def test_checkout_ui_serializes_plan_attempts_and_uses_validated_email_snapshot():
    portal = (Path(__file__).resolve().parents[1] / "customer_portal.html").read_text(encoding="utf-8")
    start = portal.index('link.addEventListener("click", async () => {')
    end = portal.index("card.append(meta, link)", start)
    handler = portal[start:end]

    assert "let checkoutInProgress = false;" in portal
    assert handler.index("if (checkoutInProgress) return;") < handler.index('fetch("/api/v1/billing/checkout"')
    assert 'body: JSON.stringify({tier: plan.tier, email: checkoutEmail})' in handler
    assert "checkoutButtons.forEach(button => { button.disabled = true; });" in handler
    assert "checkoutInProgress = false;" in handler
