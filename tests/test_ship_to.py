import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import order_engine  # noqa: E402
from test_order_idempotency import FakeSB, Q, Res  # noqa: E402


class QIn(Q):
    def __init__(self, db, table):
        super().__init__(db, table); self._in = None
    def in_(self, col, vals): self._in = (col, set(vals)); return self
    def execute(self):
        if self._in:
            col, vals = self._in
            return Res([r for r in self.db.tables.get(self.table, []) if r.get(col) in vals])
        return super().execute()


class FakeSB2(FakeSB):
    def from_(self, t): return QIn(self, t)


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB2()
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    monkeypatch.setattr(order_engine, "_apply_catalog_prices", lambda *_a, **_k: None)
    monkeypatch.setattr(order_engine, "_next_order_no", lambda _sb, _c: "MUM/26/12/0001")
    monkeypatch.setattr(order_engine, "_order_city_code", lambda _p: "MUM")
    fake.tables["addresses"] = [
        {"id": 10, "client_id": 5, "consignee_name": "Banana Leaf - Ghatkopar", "city": "Mumbai", "locality": "Ghatkopar", "state": "Maharashtra"},
        {"id": 11, "client_id": 6, "consignee_name": "Someone Else", "city": "Pune", "locality": "Kothrud", "state": "Maharashtra"},
    ]
    return fake


def _place(**kw):
    lines = [{"sku_id": 1, "quantity": 1, "unit_price": 100.0, "sku_code": "X", "flavour_name": "Mango", "format_name": "4L Bulk"}]
    return order_engine.create_order(client_id=5, payment_mode="invoice", lines=lines, user_id=1, **kw)


def test_site_name_becomes_the_orders_consignee(sb):
    _place(shipping_address_id=10, billing_address_id=10)
    assert sb.tables["orders"][0]["consignee_name"] == "Banana Leaf - Ghatkopar"


def test_explicit_consignee_wins_over_site(sb):
    _place(shipping_address_id=10, consignee_name="Typed Outlet")
    assert sb.tables["orders"][0]["consignee_name"] == "Typed Outlet"


def test_site_of_another_client_is_not_used(sb):
    _place(shipping_address_id=11)
    assert "consignee_name" not in sb.tables["orders"][0]


def test_export_uses_order_consignee_then_site_name(sb):
    sb.tables["orders"] = [
        {"id": 1, "shipping_address_id": 10, "consignee_name": "Typed Outlet"},
        {"id": 2, "shipping_address_id": 10, "consignee_name": None},
        {"id": 3, "shipping_address_id": None, "consignee_name": "Only On Order"},
        {"id": 4, "shipping_address_id": None, "consignee_name": None},
    ]
    out = order_engine.fetch_report_order_shipping([1, 2, 3, 4])
    assert out[1]["consignee_name"] == "Typed Outlet"
    assert out[2]["consignee_name"] == "Banana Leaf - Ghatkopar"
    assert out[3]["consignee_name"] == "Only On Order"
    assert out[4]["consignee_name"] == ""      # export then falls back to the billing name


def test_no_igst_by_default_even_for_other_states():
    assert order_engine.IGST_ENABLED is False
    assert order_engine.is_interstate_supply("Karnataka") is False
    assert order_engine.is_interstate_supply("Delhi") is False


def test_igst_can_be_switched_back_on(monkeypatch):
    monkeypatch.setattr(order_engine, "IGST_ENABLED", True)
    assert order_engine.is_interstate_supply("Karnataka") is True
    assert order_engine.is_interstate_supply("Maharashtra") is False


def test_site_label_leads_with_outlet_name():
    a = {"id": 1, "line1": "12 MG Road", "locality": "Ghatkopar", "consignee_name": "Banana Leaf - Ghatkopar"}
    assert order_engine.addr_label(a).startswith("Banana Leaf - Ghatkopar · 12 MG Road")
    assert " · " not in order_engine.addr_label({"id": 2, "line1": "12 MG Road", "locality": "Ghatkopar"})


def test_workbook_has_consignee_and_cgst_sgst_for_out_of_state_ship_to():
    import io
    from openpyxl import load_workbook
    from reports import build_orders_workbook
    order = {"id": 1, "created_at": "2026-12-10T10:00:00+00:00", "client_name": "Malgudi Foods Pvt Ltd",
             "consignee_name": "Banana Leaf - Koramangala", "shipping_state": "Karnataka", "place": "Bengaluru",
             "total_amount": 1050.0, "status": "approved", "order_no": "BLR/26/12/0001", "amount_paid": 0.0,
             "lines": [{"flavour_name": "Mango", "format_name": "4L Bulk", "quantity": 1, "unit_price": 1000.0, "line_total": 1000.0}]}
    buf = build_orders_workbook([order], role_label="Admin", full_name="T", report_type="all", date_from=None, date_to=None)
    ws = load_workbook(io.BytesIO(buf.getvalue() if hasattr(buf, "getvalue") else buf)).active
    rows = [[c.value for c in r] for r in ws.iter_rows()]
    hdr_i = next(i for i, r in enumerate(rows) if "Billing Name" in r)
    hdr, data = rows[hdr_i], rows[hdr_i + 1]
    assert data[hdr.index("Billing Name")] == "Malgudi Foods Pvt Ltd"
    assert data[hdr.index("Consignee Name")] == "Banana Leaf - Koramangala"
    assert data[hdr.index("CGST %")] == 2.5 and data[hdr.index("SGST %")] == 2.5
    assert data[hdr.index("CGST 2.5% - Sale")] == 25.0 and data[hdr.index("SGST 2.5% - Sale")] == 25.0
    assert not data[hdr.index("IGST %")] and not data[hdr.index("IGST Amt")]
