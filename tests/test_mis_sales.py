import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mis_sales  # noqa: E402

# Invented figures only: this repo is public.
DAY = date(2026, 12, 17)   # a Thursday; December 2026 has 27 working days, 15 of them elapsed by the 17th
BU = {1: "Mumbai - B2B", 2: "Mumbai - B2B", 3: "Pune - B2B", 4: "Mumbai - B2C", 5: None, 6: "Rest of India - Agent"}


def _o(i, client, amount, day, status="approved"):
    return {"id": i, "client_id": client, "status": status, "total_amount": str(amount),
            "created_at": f"{day}T06:00:00+00:00"}


def _build(orders, lines=(), cns=(), role=None, bu=BU):
    return mis_sales.build_sales_mis(DAY, [dict(o) for o in orders], list(lines), list(cns), bu, role)


def _row(rep, label):
    return next(r for r in rep["rows"] if r["label"] == label)


def test_working_days_exclude_sundays():
    assert mis_sales.working_days(2026, 12) == 27
    assert mis_sales.working_days(2026, 12, 17) == 15


def test_month_to_date_today_clients_and_projection():
    rep = _build([
        _o(1, 1, 1000, "2026-12-03"), _o(2, 1, 500, "2026-12-17"), _o(3, 2, 300, "2026-12-17"),
        _o(4, 1, 999, "2026-11-30"),                 # last month: not in this month
        _o(5, 1, 777, "2026-12-18"),                 # after the selected day
    ])
    m = _row(rep, "Mumbai Clients")
    assert (m["mtd"], m["today"], m["clients"]) == (1800.0, 800.0, 2)
    assert m["projection"] == round(1800 / 15 * 27, 2) == 3240.0
    assert rep["working_days"] == {"total": 27, "elapsed": 15}


def test_only_billable_orders_count():
    rep = _build([_o(1, 1, 100, "2026-12-10"), _o(2, 1, 50, "2026-12-10", "draft"),
                  _o(3, 1, 70, "2026-12-10", "cancelled"), _o(4, 1, 30, "2026-12-10", "hold"),
                  _o(5, 1, 20, "2026-12-10", "delivered"), _o(6, 1, 10, "2026-12-10", "paid")])
    assert _row(rep, "Mumbai Clients")["mtd"] == 130.0   # approved + delivered + legacy paid


def test_indian_day_boundary():
    # 20:00 UTC on the 16th is 01:30 IST on the 17th
    o = {"id": 1, "client_id": 1, "status": "approved", "total_amount": "100", "created_at": "2026-12-16T20:00:00+00:00"}
    assert _row(_build([o]), "Mumbai Clients")["today"] == 100.0


def test_rows_total_and_unassigned_never_disappear():
    rep = _build([_o(1, 1, 100, "2026-12-05"), _o(2, 3, 200, "2026-12-05"),
                  _o(3, 4, 40, "2026-12-05"), _o(4, 5, 10, "2026-12-05"), _o(5, 6, 5, "2026-12-05")])
    assert _row(rep, "B2C Customers")["mtd"] == 40.0
    assert _row(rep, "Not assigned")["mtd"] == 10.0
    assert _row(rep, "Rest of India Distributors")["mtd"] == 5.0
    assert rep["total"]["mtd"] == 355.0 == round(sum(r["mtd"] for r in rep["rows"]), 2)
    assert rep["rows"][-1]["label"] == "Not assigned"
    labels = [r["label"] for r in rep["rows"]]
    assert labels[:8] == [l for l, _ in mis_sales.STANDARD_ROWS]   # standard rows always shown, even at zero


def test_region_head_sees_only_own_city():
    orders = [_o(1, 1, 100, "2026-12-05"), _o(2, 3, 200, "2026-12-05"), _o(3, 4, 40, "2026-12-05"), _o(4, 5, 10, "2026-12-05")]
    rep = _build(orders, role="pune_head")
    assert [r["label"] for r in rep["rows"]] == ["Pune Clients"]
    assert rep["total"]["mtd"] == 200.0 and rep["scope"] == "Pune"
    rep = _build(orders, role="mumbai_head")
    assert [r["label"] for r in rep["rows"]] == ["Mumbai Clients", "B2C Customers"]   # that city's B2C too
    assert rep["total"]["mtd"] == 140.0


def test_credit_notes_by_unit_and_net():
    rep = _build([_o(1, 1, 1000, "2026-12-05")],
                 cns=[{"client_id": 2, "amount": "100", "created_at": "2026-12-09T06:00:00+00:00"},
                      {"client_id": 2, "amount": "50", "created_at": "2026-11-09T06:00:00+00:00"}])
    m = _row(rep, "Mumbai Clients")
    assert (m["credit_notes"], m["net"]) == (100.0, 900.0)


def test_trend_has_fourteen_days_ending_on_the_selected_day():
    rep = _build([_o(1, 1, 100, "2026-12-17"), _o(2, 1, 40, "2026-12-04"), _o(3, 1, 9, "2026-12-03")])
    assert len(rep["trend"]) == 14 and rep["trend"][-1] == {"date": "2026-12-17", "sales": 100.0}
    assert rep["trend"][0]["date"] == "2026-12-04" and rep["trend"][0]["sales"] == 40.0   # 3rd is outside the window


def test_product_mix_reconciles_with_sales():
    lines = [{"order_id": 1, "line_total": 600, "flavour": "Mango", "pack": "4L Bulk"},
             {"order_id": 1, "line_total": 250, "flavour": "Signature Chocolate (X)", "pack": "12 Cups"},
             {"order_id": 2, "line_total": 100, "flavour": "Vanilla", "pack": "12 Cups"}]
    rep = _build([_o(1, 1, 900, "2026-12-05"), _o(2, 1, 100, "2026-12-06"), _o(3, 1, 300, "2026-12-07")], lines)
    p = _row(rep, "Mumbai Clients")["products"]
    assert p == {"Bulk 4L": 600.0, "Signature": 250.0, "12 Cups": 100.0, "No item detail": 350.0}   # 50 + 300 unexplained
    assert round(sum(p.values()), 2) == _row(rep, "Mumbai Clients")["mtd"] == 1300.0


def test_quiet_day_and_empty_month_do_not_break():
    rep = _build([])
    assert rep["total"]["mtd"] == 0 and rep["total"]["projection"] == 0 and all(t["sales"] == 0 for t in rep["trend"])


def test_client_business_unit_is_validated_and_marked_manual(monkeypatch):
    import order_engine

    class Q:
        def __init__(self): self.upd = None
        def update(self, v): self.upd = v; Q.last = v; return self
        def eq(self, *a): return self
        def execute(self): return type("R", (), {"data": [dict(self.upd, id=1)]})()

    class SB:
        def schema(self, _): return self
        def from_(self, _): return Q()
    monkeypatch.setattr(order_engine, "_sb", lambda: SB())
    order_engine.update_client(1, {"business_unit": "Pune - Agent"})
    assert Q.last == {"business_unit": "Pune - Agent", "business_unit_source": "manual"}
    order_engine.update_client(1, {"business_unit": ""})
    assert Q.last == {"business_unit": None, "business_unit_source": None}
    for bad in ("Mumbai", "Mumbai - Retail", "Goa - B2B", "mumbai - b2b"):
        with pytest.raises(ValueError, match="Business unit"):
            order_engine.update_client(1, {"business_unit": bad})


class _Res:
    def __init__(self, data): self.data = data


class _Q:
    def __init__(self, rows): self.rows, self.f, self.lo, self.hi = rows, [], None, None
    def select(self, *_): return self
    def order(self, *_a, **_k): return self
    def range(self, a, b): self.lo, self.hi = a, b; return self
    def eq(self, c, v): self.f.append(lambda r: r.get(c) == v); return self
    def neq(self, c, v): self.f.append(lambda r: r.get(c) != v); return self
    def in_(self, c, vs): vs = set(vs); self.f.append(lambda r: r.get(c) in vs); return self
    def gte(self, c, v): self.f.append(lambda r: _ts(r.get(c)) >= _ts(v)); return self
    def lte(self, c, v): self.f.append(lambda r: _ts(r.get(c)) <= _ts(v)); return self
    def execute(self):
        hit = [dict(r) for r in self.rows if all(f(r) for f in self.f)]
        if self.lo is not None: hit = hit[self.lo:self.hi + 1]
        return _Res(hit)


def _ts(v):
    from datetime import datetime
    return datetime.fromisoformat(v)


class _DB:
    def __init__(self, t): self.t = t
    def schema(self, _): return self
    def from_(self, name): return _Q(self.t[name])


def test_sales_mis_reads_orders_lines_credit_notes_and_clients(monkeypatch):
    import order_engine
    db = _DB({
        "orders": [_o(1, 1, 900, "2026-12-05"), _o(2, 3, 200, "2026-12-17"), _o(3, 1, 55, "2026-12-05", "cancelled"),
                   _o(4, 1, 10, "2026-11-01")],
        "order_lines": [{"order_id": 1, "line_total": "900", "status": "active",
                         "skus": {"pack_formats": {"name": "4L Bulk"}, "flavours": {"name": "Mango"}}}],
        "credit_notes": [{"client_id": 1, "amount": "90", "status": "issued", "created_at": "2026-12-09T06:00:00+00:00"},
                         {"client_id": 1, "amount": "40", "status": "cancelled", "created_at": "2026-12-09T06:00:00+00:00"}],
        "clients": [{"id": 1, "business_unit": "Mumbai - B2B"}, {"id": 3, "business_unit": "Pune - B2B"}],
    })
    monkeypatch.setattr(order_engine, "_sb", lambda: db)
    rep = mis_sales.sales_mis(DAY)
    assert _row(rep, "Mumbai Clients")["mtd"] == 900.0 and _row(rep, "Pune Clients")["today"] == 200.0
    assert _row(rep, "Mumbai Clients")["credit_notes"] == 90.0          # cancelled note ignored
    assert _row(rep, "Mumbai Clients")["products"] == {"Bulk 4L": 900.0}
    assert rep["total"]["mtd"] == 1100.0                                  # cancelled and November orders excluded
    head = mis_sales.sales_mis(DAY, "pune_head")
    assert [r["label"] for r in head["rows"]] == ["Pune Clients"] and head["total"]["mtd"] == 200.0


def test_a_chosen_location_narrows_every_row_and_the_total():
    orders = [_o(1, 1, 1000, "2026-12-03"), _o(2, 3, 400, "2026-12-03"), _o(3, 4, 50, "2026-12-03"), _o(4, 6, 70, "2026-12-03")]
    rep = mis_sales.build_sales_mis(DAY, [dict(o) for o in orders], [], [], BU, None, "pune")
    assert rep["scope"] == "Pune" and rep["total"]["mtd"] == 400.0
    assert [r["label"] for r in rep["rows"]] == ["Pune Clients"]
    rep = mis_sales.build_sales_mis(DAY, [dict(o) for o in orders], [], [], BU, None, "roi")
    assert rep["scope"] == "Rest of India" and rep["total"]["mtd"] == 70.0


def test_a_region_head_cannot_widen_their_view_with_the_location_picker():
    orders = [_o(1, 1, 1000, "2026-12-03"), _o(2, 3, 400, "2026-12-03")]
    rep = mis_sales.build_sales_mis(DAY, [dict(o) for o in orders], [], [], BU, "pune_head", "mumbai")
    assert rep["scope"] == "Pune" and rep["total"]["mtd"] == 400.0
