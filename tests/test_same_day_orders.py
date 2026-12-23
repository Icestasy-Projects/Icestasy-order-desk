import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import order_engine  # noqa: E402
from test_credit_notes import FakeSB, Q  # noqa: E402


def _now():
    return datetime.now(timezone.utc)


def _order(i, **kw):
    row = {"id": i, "order_no": f"MUM/26/12/{i:04d}", "client_id": 5, "status": "approved",
           "order_type": "commercial", "total_amount": "1000", "created_at": _now().isoformat(),
           "shipping_address_id": None, "billing_address_id": None, "notes": "",
           "salesperson_id": 1, "created_by_user_id": 1, "updated_at": "v1"}
    row.update(kw)
    return row


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    fake.tables["users"] = [{"id": 1, "full_name": "Priya"}, {"id": 2, "full_name": "Rahul"}]
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    return fake


def test_todays_order_for_same_client_is_offered_with_who_placed_it(sb):
    sb.tables["orders"] = [_order(1)]
    out = order_engine.todays_orders_for_client(5)
    assert [o["order_no"] for o in out] == ["MUM/26/12/0001"]
    assert out[0]["placed_by"] == "Priya"


def test_other_clients_and_other_days_are_not_offered(sb):
    sb.tables["orders"] = [
        _order(1, client_id=6),
        _order(2, created_at=(_now() - timedelta(days=2)).isoformat()),
    ]
    assert order_engine.todays_orders_for_client(5) == []


@pytest.mark.parametrize("status", ["cancelled", "rejected", "dispatched", "delivered", "paid"])
def test_orders_past_the_edit_window_are_not_offered(sb, status):
    sb.tables["orders"] = [_order(1, status=status)]
    assert order_engine.todays_orders_for_client(5) == []


def test_order_with_payment_received_is_not_offered(sb):
    sb.tables["orders"] = [_order(1)]
    sb.tables["payments"] = [{"id": 1, "order_id": 1, "status": "received"}]
    assert order_engine.todays_orders_for_client(5) == []


def test_region_head_only_sees_own_region(sb):
    sb.tables["orders"] = [_order(1), _order(2, order_no="DEL/26/12/0001")]
    assert [o["id"] for o in order_engine.todays_orders_for_client(5, "mumbai_head")] == [1]
    assert [o["id"] for o in order_engine.todays_orders_for_client(5, "delhi_head")] == [2]
    assert len(order_engine.todays_orders_for_client(5, "salesperson")) == 2


def test_edit_replaces_lines_and_records_who_edited(sb, monkeypatch):
    sb.tables["orders"] = [_order(1, notes="first note")]
    calls = []
    monkeypatch.setattr(order_engine, "update_order",
                        lambda oid, lines, uid, **kw: calls.append((oid, lines, uid, kw)))
    order_engine.edit_todays_order(1, [{"sku_id": 3, "quantity": 2, "unit_price": 0.0}], user_id=2,
                                   user_name="Rahul", comment="added mango", expected_updated_at="v1")
    assert calls and calls[0][0] == 1 and calls[0][3]["discount_pct"] == 0.0
    notes = sb.tables["orders"][0]["notes"]
    assert notes.startswith("first note\n") and "Edited by Rahul" in notes and "added mango" in notes


def _line(sku, qty):
    return {"id": sku, "order_id": 1, "sku_id": sku, "quantity": str(qty), "unit_price": "10",
            "line_discount_amount": "0", "line_total": "10", "status": "active"}


def test_google_sheet_gets_only_what_was_added(sb, monkeypatch):
    sb.tables["orders"] = [_order(1)]
    sb.tables["order_lines"] = [_line(3, 2), _line(4, 5)]

    def fake_update(oid, lines, uid, **kw):   # mango 2 -> 5, vanilla 5 -> 5, new sku 7 x 1
        sb.tables["order_lines"] = [_line(3, 5), _line(4, 5), _line(7, 1)]
    monkeypatch.setattr(order_engine, "update_order", fake_update)
    out = order_engine.edit_todays_order(1, [{"sku_id": 3, "quantity": 5}], user_id=2)
    assert sorted((d["quantity"]) for d in out["sheet_delta"]) == [1.0, 3.0]
    assert out["sheet_reduced"] is False


def test_reduction_or_removal_is_flagged_because_the_sheet_cannot_undo_it(sb, monkeypatch):
    sb.tables["orders"] = [_order(1)]
    sb.tables["order_lines"] = [_line(3, 2), _line(4, 5)]
    monkeypatch.setattr(order_engine, "update_order",
                        lambda *a, **k: sb.tables.__setitem__("order_lines", [_line(3, 2)]))
    out = order_engine.edit_todays_order(1, [{"sku_id": 3, "quantity": 2}], user_id=2)
    assert out["sheet_delta"] == [] and out["sheet_reduced"] is True


def test_edit_is_refused_when_someone_saved_in_between(sb, monkeypatch):
    sb.tables["orders"] = [_order(1, updated_at="v2")]
    monkeypatch.setattr(order_engine, "update_order", lambda *a, **k: pytest.fail("must not save"))
    with pytest.raises(ValueError, match="changed by someone else"):
        order_engine.edit_todays_order(1, [{"sku_id": 3, "quantity": 2}], user_id=2, expected_updated_at="v1")


def test_yesterdays_and_completed_orders_cannot_be_edited(sb, monkeypatch):
    monkeypatch.setattr(order_engine, "update_order", lambda *a, **k: pytest.fail("must not save"))
    sb.tables["orders"] = [_order(1, created_at=(_now() - timedelta(days=1)).isoformat()), _order(2, status="delivered")]
    with pytest.raises(ValueError, match="placed today"):
        order_engine.edit_todays_order(1, [{"sku_id": 3, "quantity": 1}], user_id=2)
    with pytest.raises(ValueError, match="can't be edited"):
        order_engine.edit_todays_order(2, [{"sku_id": 3, "quantity": 1}], user_id=2)


def test_region_head_cannot_edit_another_regions_order(sb, monkeypatch):
    monkeypatch.setattr(order_engine, "update_order", lambda *a, **k: pytest.fail("must not save"))
    sb.tables["orders"] = [_order(1, order_no="DEL/26/12/0001")]
    with pytest.raises(ValueError, match="another region"):
        order_engine.edit_todays_order(1, [{"sku_id": 3, "quantity": 1}], user_id=2, role="mumbai_head")


class _ListQ(Q):
    """Q that also accepts a list insert and can fail the first line insert."""
    def execute(self):
        if isinstance(self.ins, list):
            if self.db.fail_next_line_insert and self.table == "order_lines":
                self.db.fail_next_line_insert = False
                raise Exception("insert failed")
            rows = self.db.tables.setdefault(self.table, [])
            rows.extend(dict(r) for r in self.ins)
            return type("R", (), {"data": self.ins})()
        if getattr(self, "_delete", False):
            rows = self.db.tables.setdefault(self.table, [])
            keep = [r for r in rows if not all(f(r) for f in self.f)]
            gone = [r for r in rows if r not in keep]
            self.db.tables[self.table] = keep
            return type("R", (), {"data": gone})()
        return super().execute()
    def delete(self): self._delete = True; return self


def test_failed_line_insert_puts_the_old_lines_back(monkeypatch):
    fake = FakeSB()
    fake.fail_next_line_insert = True
    fake.from_ = lambda t: _ListQ(fake, t)
    fake.tables["orders"] = [_order(1)]
    fake.tables["order_lines"] = [{"order_id": 1, "sku_id": 9, "quantity": "4", "status": "active"}]
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    monkeypatch.setattr(order_engine, "_apply_catalog_prices", lambda sb, lines, place: None)
    with pytest.raises(Exception, match="insert failed"):
        order_engine.update_order(1, [{"sku_id": 3, "quantity": 1, "unit_price": 10.0}], user_id=1)
    assert [r["sku_id"] for r in fake.tables["order_lines"]] == [9]
