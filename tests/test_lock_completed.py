import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import order_engine  # noqa: E402
from test_credit_notes import FakeSB  # noqa: E402


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    return fake


@pytest.mark.parametrize("status", ["delivered", "unpaid", "partially_paid", "paid"])
def test_completed_orders_cannot_be_edited(sb, status):
    sb.tables["orders"] = [{"id": 1, "order_no": "X", "client_id": 1, "status": status,
                            "shipping_address_id": None, "billing_address_id": None}]
    with pytest.raises(ValueError, match="Completed orders can't be edited"):
        order_engine.update_order(1, [{"sku_id": 1, "quantity": 1, "unit_price": 1.0}], user_id=1)


def test_approved_orders_still_pass_the_status_check(sb):
    sb.tables["orders"] = [{"id": 1, "order_no": "X", "client_id": 1, "status": "approved",
                            "shipping_address_id": None, "billing_address_id": None}]
    # Fails later (empty lines), proving the status check let it through.
    with pytest.raises(ValueError, match="At least one order line"):
        order_engine.update_order(1, [], user_id=1)


def test_order_with_received_payment_cannot_be_edited(sb):
    sb.tables["orders"] = [{"id": 1, "order_no": "X", "client_id": 1, "status": "approved",
                            "shipping_address_id": None, "billing_address_id": None}]
    sb.tables["payments"] = [{"id": 1, "order_id": 1, "amount": 100, "status": "received"}]
    with pytest.raises(ValueError, match="payment recorded"):
        order_engine.update_order(1, [{"sku_id": 1, "quantity": 1, "unit_price": 1.0}], user_id=1)
