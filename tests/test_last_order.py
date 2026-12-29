"""Repeat last order: the client's latest real order, never someone else's client or a cancelled or sample order."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import order_engine  # noqa: E402
from test_credit_notes import FakeSB  # noqa: E402


def _order(i, **kw):
    row = {"id": i, "order_no": f"MUM/26/12/{i:04d}", "client_id": 5, "status": "delivered", "order_type": "commercial",
           "created_at": f"2026-12-{10 + i:02d}T07:00:00+00:00", "shipping_address_id": None}
    row.update(kw)
    return row


def _line(order_id, sku_id, qty, status="active"):
    return {"order_id": order_id, "sku_id": sku_id, "quantity": qty, "status": status,
            "skus": {"flavours": {"name": "Test Flavour"}, "pack_formats": {"name": "Bulk 4L"}}}


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    return fake


def test_returns_the_latest_order_with_its_active_lines(sb):
    sb.tables["orders"] = [_order(2), _order(1)]  # newest first, as the database returns them
    sb.tables["order_lines"] = [_line(2, 11, 3), _line(2, 12, 1, status="cancelled"), _line(1, 99, 7)]
    out = order_engine.last_order_for_client(5)
    assert out["order_no"] == "MUM/26/12/0002"
    assert out["lines"] == [{"sku_id": 11, "quantity": 3.0, "flavour_name": "Test Flavour", "format_name": "Bulk 4L"}]


def test_cancelled_sample_and_other_clients_are_skipped(sb):
    sb.tables["orders"] = [_order(4, status="cancelled"), _order(3, order_type="sample"), _order(5, client_id=6), _order(1)]
    sb.tables["order_lines"] = [_line(1, 11, 2)]
    assert order_engine.last_order_for_client(5)["id"] == 1


def test_an_order_with_no_lines_falls_back_to_the_one_before(sb):
    sb.tables["orders"] = [_order(2), _order(1)]
    sb.tables["order_lines"] = [_line(1, 11, 2)]
    assert order_engine.last_order_for_client(5)["id"] == 1


def test_no_history_returns_none(sb):
    sb.tables["orders"] = []
    assert order_engine.last_order_for_client(5) is None


def test_region_head_only_repeats_orders_of_their_region(sb):
    sb.tables["orders"] = [_order(2, order_no="DEL/26/12/0002"), _order(1)]
    sb.tables["order_lines"] = [_line(2, 11, 2), _line(1, 12, 4)]
    assert order_engine.last_order_for_client(5, "mumbai_head")["id"] == 1
    assert order_engine.last_order_for_client(5, "delhi_head")["id"] == 2
    assert order_engine.last_order_for_client(5, "salesperson")["id"] == 2
