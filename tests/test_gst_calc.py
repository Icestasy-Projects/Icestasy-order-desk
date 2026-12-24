import io
import sys
from decimal import Decimal as Dm
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gst_calc import UnsupportedGstRate, compute_order_tax  # noqa: E402


def L(total, rate=5.0):
    return {"line_total": total, "gst_rate": rate}


def test_half_up_not_bankers():
    # 2.5% of 10.10 = 0.2525 -> 0.25 ; 2.5% of 10.30 = 0.2575 -> 0.26 (half-up)
    t = compute_order_tax([L(10.30)], interstate=False)
    assert t["cgst"] == Dm("0.26") and t["sgst"] == Dm("0.26")


def test_grand_total_half_up_rupee():
    # taxable 10.00 + 0.25 + 0.25 = 10.50 -> rounds to 11 (python round() gives 10)
    t = compute_order_tax([L(10.00)], interstate=False)
    assert t["raw_total"] == Dm("10.50")
    assert t["grand_total"] == Dm("11")
    assert t["round_off"] == Dm("0.50")


def test_tax_is_rounded_per_line_like_tally():
    # Three lines of 10.30: each rounds to 0.26, so 0.78 each side (a single 30.90 total
    # would give 0.77). Tally rounds per line, so the totals must too.
    t = compute_order_tax([L(10.30)] * 3, interstate=False)
    assert t["cgst"] == Dm("0.78") and t["sgst"] == Dm("0.78")
    assert sum(x["cgst"] for x in t["lines"]) == t["cgst"]


def test_matches_real_tally_invoice():
    # Tally invoice HYD12/26-27/0409: 3 x 1399 and 1 x 2299 at 5%.
    t = compute_order_tax([L(4197), L(2299)], interstate=False)
    assert t["taxable"] == Dm("6496.00")
    assert t["cgst"] == Dm("162.41") and t["sgst"] == Dm("162.41")
    assert t["round_off"] == Dm("0.18")
    assert t["grand_total"] == Dm("6821")


def test_lines_always_foot_to_order_totals():
    lines = [L(1266.52), L(333.33), L(0.07), L(999.99)]
    t = compute_order_tax(lines, interstate=False)
    assert sum(x["taxable"] for x in t["lines"]) == t["taxable"]
    assert sum(x["cgst"] for x in t["lines"]) == t["cgst"]
    assert t["grand_total"] == t["taxable"] + t["cgst"] + t["sgst"] + t["igst"] + t["round_off"]


def test_interstate_uses_igst_only():
    t = compute_order_tax([L(1000.00)], interstate=True)
    assert t["igst"] == Dm("50.00") and t["cgst"] == 0 and t["sgst"] == 0
    assert t["lines"][0]["igst"] == Dm("50.00")


def test_float_noise_does_not_leak():
    t = compute_order_tax([L(0.1 + 0.2)], interstate=False)   # 0.30000000000000004
    assert t["taxable"] == Dm("0.30")


def test_refuses_non_5_percent():
    with pytest.raises(UnsupportedGstRate):
        compute_order_tax([L(100.00, 12.0)], interstate=False)
    with pytest.raises(UnsupportedGstRate):
        compute_order_tax([L(100.00), L(100.00, 18.0)], interstate=False)


def test_missing_rate_defaults_to_5():
    t = compute_order_tax([{"line_total": 200}], interstate=False)
    assert t["cgst"] == Dm("5.00")


# ---- workbook level -------------------------------------------------------

def _order(oid, lines, **kw):
    base = {"id": oid, "created_at": "2026-11-05T10:00:00+00:00", "client_name": "Test Client",
            "consignee_name": "", "city": "Mumbai", "shipping_state": "Maharashtra", "lines": lines}
    base.update(kw)
    return base


def _line(total, qty=1, price=None):
    return {"quantity": qty, "unit_price": price if price is not None else total,
            "line_total": total, "gst_rate": 5.0, "flavour_name": "Mango", "format_name": "4L Bulk"}


def _rows(orders):
    from openpyxl import Workbook
    import reports
    wb = Workbook()
    ws = wb.active
    reports._write_orders_sheet(ws, orders, "test")
    return [[c.value for c in r] for r in ws.iter_rows(min_row=2)]


def test_sheet_skips_orders_without_lines():
    rows = _rows([_order(1, []), _order(2, [_line(100.00)])])
    ids = [r[1] for r in rows if r[1]]
    assert ids == [2]


def test_sheet_each_order_has_one_total_that_foots():
    rows = _rows([_order(7, [_line(10.30), _line(10.30), _line(10.30)]),
                  _order(8, [_line(500.00)])])
    by_order = {}
    for r in rows:
        if r[1]:
            by_order.setdefault(r[1], []).append(r)
    for oid, rs in by_order.items():
        totals = [r[16] for r in rs if r[16] not in ("", None)]
        assert len(totals) == 1
        taxable = sum(Dm(str(r[8])) for r in rs)
        tax = sum(Dm(str(r[10])) + Dm(str(r[12])) + Dm(str(r[14])) for r in rs)
        round_off = Dm(str(rs[0][15])) if rs[0][15] not in ("", None) else Dm("0")
        assert taxable + tax + round_off == Dm(str(totals[0]))


def test_sheet_totals_row_matches_orders():
    rows = _rows([_order(1, [_line(10.00)]), _order(2, [_line(20.00)])])
    total_row = rows[-1]
    assert total_row[5] == "Total"
    order_totals = sum(Dm(str(r[16])) for r in rows[:-1] if r[16] not in ("", None))
    assert Dm(str(total_row[16])) == order_totals


def test_sheet_refuses_non_5_percent():
    bad = _line(100.00)
    bad["gst_rate"] = 18.0
    with pytest.raises(UnsupportedGstRate):
        _rows([_order(1, [bad])])
