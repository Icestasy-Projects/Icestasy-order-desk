"""Sales MIS analysis (insights.py). Invented data only: this repo is public."""
import os
import sys
from datetime import date
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import io  # noqa: E402

import pytest  # noqa: E402

import app as appmod  # noqa: E402
import insights  # noqa: E402

appmod.app.config["TESTING"] = True
START, END = date(2026, 12, 8), date(2026, 12, 14)   # Tuesday to Monday


def _order(i, day, client, amount, bu="Mumbai - B2B", src="manual", rep="Test Rep", city="Mumbai"):
    return {"order_id": i, "order_date": day, "client_id": client, "client_name": f"Test Cafe {client}", "client_city": city,
            "business_unit": bu, "business_unit_source": src, "salesperson_name": rep, "total_amount": amount}


def _line(i, order, flavour, pack, qty, total, per=1, ml=4000):
    return {"line_id": i, "order_id": order, "flavour": flavour, "pack": pack, "units_per_pack": per, "unit_volume_ml": ml,
            "quantity": qty, "line_total": total}


ORDERS = [
    _order(1, "2026-12-08", 1, 1000), _order(2, "2026-12-09", 2, 600, bu="Pune - B2B", city="Pune", rep="Test Rep 2"),
    _order(3, "2026-12-14", 1, 400), _order(4, "2026-12-01", 1, 500),            # 1 Dec: in the previous period
    _order(5, "2026-12-02", 3, 300, bu=None, src=None, city="Goa"),
    _order(6, "2025-12-09", 1, 250),                                              # last year's same week
]
LINES = [
    _line(1, 1, "Vanilla", "4L Bulk", 2, 800), _line(2, 1, "Signature Mango", "12 Cups", 1, 150),   # 50 not explained
    _line(3, 2, "Vanilla", "4L Bulk", 3, 600), _line(4, 3, "Vanilla", "4L Bulk", 1, 400),
]


def _facts():
    return insights.build_facts(ORDERS, LINES)


def _run(**kw):
    args = {"start": START, "end": END, "compare": "prev", "group": "bu"}
    args.update(kw)
    return insights.analyse(_facts(), args.pop("cns", []), args.pop("start"), args.pop("end"),
                            args.pop("compare"), args.pop("group"), **args)


def test_every_split_adds_up_to_the_same_total():
    for dim in insights.DIMENSIONS:
        r = _run(group=dim)
        assert r["kpis"]["sales"]["cur"] == 2000.0
        assert round(sum(x["sales"] for x in r["breakdown"]["rows"]), 2) == 2000.0, dim


def test_what_the_lines_do_not_explain_becomes_no_item_detail():
    r = _run(group="product")
    rows = {x["key"]: x["sales"] for x in r["breakdown"]["rows"]}
    assert rows["No item detail"] == 50.0 and rows["Bulk 4L"] == 1800.0 and rows["Signature"] == 150.0
    assert r["quality"]["no_item_detail_pct"] == 2.5


def test_period_comparison_and_percent_change():
    r = _run()
    assert r["compare"]["start"] == "2026-12-01" and r["compare"]["end"] == "2026-12-07"
    k = r["kpis"]["sales"]
    assert (k["cur"], k["prev"], k["delta"], k["pct"]) == (2000.0, 800.0, 1200.0, 150.0)
    unit = {x["key"]: x for x in r["breakdown"]["rows"]}
    assert unit["Mumbai Clients"]["prev_sales"] == 500.0 and unit["Not assigned"]["prev_sales"] == 300.0


def test_same_period_last_year():
    r = _run(compare="yoy")
    assert r["compare"]["start"] == "2025-12-08" and r["kpis"]["sales"]["prev"] == 250.0


def test_no_comparison():
    r = _run(compare="none")
    assert r["compare"] is None and r["kpis"]["sales"]["prev"] is None
    assert "prev_sales" not in r["breakdown"]["rows"][0]


def test_a_new_row_has_no_percent():
    r = _run(compare="yoy", group="city")
    pune = next(x for x in r["breakdown"]["rows"] if x["key"] == "Pune")
    assert pune["prev_sales"] == 0.0 and pune["pct"] is None


def test_filters_drill_down_and_stay_consistent():
    r = _run(filters={"bu": ["Mumbai Clients"]}, group="client")
    assert r["kpis"]["sales"]["cur"] == 1400.0 and r["kpis"]["orders"]["cur"] == 2
    assert r["kpis"]["sales"]["prev"] == 500.0
    r = _run(filters={"product": ["Signature"]})
    assert r["kpis"]["sales"]["cur"] == 150.0
    r = _run(filters={"weekday": ["Tuesday"]})
    assert r["kpis"]["sales"]["cur"] == 1000.0


def test_trend_buckets_line_up_with_the_comparison():
    r = _run()
    pts = r["trend"]["points"]
    assert r["trend"]["grain"] == "day" and len(pts) == 7
    assert pts[0]["sales"] == 1000.0 and pts[6]["sales"] == 400.0
    assert [p["prev"] for p in pts][:2] == [500.0, 300.0]   # 1 Dec and 2 Dec, laid over 8 and 9 Dec
    assert sum(p["sales"] for p in pts) == 2000.0


def test_grain_follows_the_length_of_the_period():
    assert insights.auto_grain(date(2026, 12, 1), date(2026, 12, 31)) == "day"
    assert insights.auto_grain(date(2026, 8, 1), date(2026, 12, 31)) == "week"
    assert insights.auto_grain(date(2025, 1, 1), date(2026, 12, 31)) == "month"
    r = insights.analyse(_facts(), [], date(2026, 12, 1), date(2026, 12, 31), "none", "bu", "week")
    assert r["trend"]["grain"] == "week" and len(r["trend"]["points"]) == 5


def test_a_region_head_sees_only_their_city_and_the_picker_narrows_for_others():
    r = _run(role="pune_head")
    assert r["kpis"]["sales"]["cur"] == 600.0 and r["scope"] == "Pune"
    r = _run(role="mumbai_head", picker="pune")          # the head's own city wins
    assert r["kpis"]["sales"]["cur"] == 1400.0
    r = _run(role="admin", picker="pune")
    assert r["kpis"]["sales"]["cur"] == 600.0
    assert _run(role="admin")["scope"] == "All regions"


def test_credit_notes_follow_client_filters_but_not_product_filters():
    cns = [{"client_id": 1, "amount": 100, "date": "2026-12-10", "bu_raw": "Mumbai - B2B", "client_city": "Mumbai", "client": "Test Cafe 1"},
           {"client_id": 2, "amount": 40, "date": "2026-12-10", "bu_raw": "Pune - B2B", "client_city": "Pune", "client": "Test Cafe 2"}]
    r = _run(cns=cns)
    assert r["kpis"]["credit_notes"]["cur"] == 140.0 and r["kpis"]["net"]["cur"] == 1860.0
    assert _run(cns=cns, filters={"bu": ["Pune Clients"]})["kpis"]["credit_notes"]["cur"] == 40.0
    assert _run(cns=cns, role="pune_head")["kpis"]["credit_notes"]["cur"] == 40.0
    assert _run(cns=cns, filters={"product": ["Signature"]})["kpis"]["credit_notes"] is None


def test_data_quality_flags():
    f = insights.build_facts([_order(1, "2026-12-08", 1, 600, src="city_default"), _order(2, "2026-12-08", 2, 400, bu=None, src=None, rep=None)], [])
    r = insights.analyse(f, [], START, END, "none")
    assert r["quality"]["guessed_business_unit_pct"] == 60.0 and r["quality"]["no_business_unit_pct"] == 40.0


@pytest.mark.parametrize("kw", [{"group": "nope"}, {"end": date(2026, 12, 1)}, {"grain": "hour"}, {"start": date(2020, 1, 1)}])
def test_bad_requests_are_refused(kw):
    with pytest.raises(ValueError):
        _run(**kw)


def test_29_february_has_a_last_year():
    assert insights.comparison_window(date(2028, 2, 29), date(2028, 2, 29), "yoy")[0] == date(2027, 2, 28)


def _history(n_months=6):
    """Client 1 orders every week; client 2 every 10 days then stops; client 3 is new in the last week."""
    orders, i = [], 100
    d = date(2026, 6, 1)
    while d <= date(2026, 12, 14):
        orders.append(_order(i, d.isoformat(), 1, 1000)); i += 1
        d = date.fromordinal(d.toordinal() + 7)
    d = date(2026, 6, 2)
    while d <= date(2026, 10, 1):
        orders.append(_order(i, d.isoformat(), 2, 800)); i += 1
        d = date.fromordinal(d.toordinal() + 10)
    orders.append(_order(i, "2026-12-10", 3, 500))
    return orders


def test_client_analysis_finds_quiet_and_new_clients():
    c = insights.client_analysis(_history(), START, END)
    assert c["history"]["enough_for_rhythm"] and c["history"]["enough_for_new"]
    assert [r["client"] for r in c["new"]] == ["Test Cafe 3"]
    assert [r["client"] for r in c["lost"]] == ["Test Cafe 2"] and not c["late"]
    assert c["top"][0]["client"] == "Test Cafe 1" and c["concentration"]["clients"] == 2
    assert 0 < c["value_at_risk"]


def test_client_analysis_stays_quiet_when_history_is_short():
    c = insights.client_analysis([o for o in _history() if o["order_date"] >= "2026-12-01"], START, END)
    assert not c["history"]["enough_for_rhythm"] and not c["history"]["enough_for_new"]
    assert c["new"] == [] and c["late"] == [] and c["lost"] == []


def test_concentration():
    c = insights.client_analysis([_order(1, "2026-12-08", 1, 900), _order(2, "2026-12-09", 2, 100)], START, END)
    assert c["concentration"]["top1"] == 90.0 and c["concentration"]["clients_for_80pct"] == 1


def test_workbook_has_the_sheets():
    from openpyxl import load_workbook
    r = _run()
    wb = load_workbook(io.BytesIO(insights.build_workbook(r, insights.client_analysis(_history(), START, END)).read()))
    assert wb.sheetnames[:3] == ["Summary", "By Business unit", "Trend"] and "Top clients" in wb.sheetnames
    assert wb["By Business unit"].max_row == len(r["breakdown"]["rows"]) + 1


# ── routes ─────────────────────────────────────────────────────────
@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(insights.sales_history, "history_through", lambda: None)
    monkeypatch.setattr(insights, "load_orders", lambda lo, hi: [dict(o) for o in ORDERS])
    monkeypatch.setattr(insights, "load_lines", lambda lo, hi: [dict(l) for l in LINES])
    monkeypatch.setattr(insights, "load_credit_notes", lambda lo, hi, info=None: [])


def _get(role, url):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c.get(url)


Q = "start=2026-12-08&end=2026-12-14"


def test_route_returns_the_analysis(patched):
    r = _get("admin", f"/api/insights?{Q}&f_bu=Mumbai%20Clients&group=client")
    j = r.get_json()
    assert r.status_code == 200 and j["ok"] and j["kpis"]["sales"]["cur"] == 1400.0 and j["filters"] == {"bu": ["Mumbai Clients"]}


@pytest.mark.parametrize("role,expected", [("admin", 200), ("manager", 200), ("pune_head", 200), ("accounts", 403)])
def test_who_may_open_it(patched, role, expected):
    assert _get(role, f"/api/insights?{Q}").status_code == expected
    assert _get("salesperson", f"/api/insights?{Q}").status_code == 403
    assert _get("salesperson", f"/api/insights/export?{Q}").status_code == 403


def test_region_head_is_scoped_by_the_server(patched):
    j = _get("pune_head", f"/api/insights?{Q}&bu=mumbai").get_json()
    assert j["kpis"]["sales"]["cur"] == 600.0


def test_bad_input_is_a_400_not_a_500(patched):
    assert _get("admin", "/api/insights?start=nope").status_code == 400
    assert _get("admin", f"/api/insights?{Q}&group=zzz").status_code == 400


def test_export_downloads_a_workbook(patched):
    r = _get("admin", f"/api/insights/export?{Q}")
    assert r.status_code == 200 and "spreadsheetml" in r.mimetype and r.data[:2] == b"PK"
    assert "sales-analysis-2026-12-08-to-2026-12-14.xlsx" in r.headers["Content-Disposition"]


def test_clients_route(patched):
    j = _get("admin", f"/api/insights/clients?{Q}").get_json()
    assert j["ok"] and j["top"][0]["client"] == "Test Cafe 1"


# ── past sales blended with Order Desk's own ───────────────────────
def test_one_client_spelled_two_ways_is_one_client():
    a = _order(1, "2026-12-08", 1, 100); a["client_name"] = "Test  Cafe 9"
    b = _order(2, "2026-12-09", 2, 50); b["client_name"] = "test cafe 9"
    f = insights.build_facts([a, b], [])
    assert len({x["client_id"] for x in f}) == 1 and len({x["client"] for x in f}) == 1


def test_history_is_used_up_to_its_last_day_and_live_orders_after(monkeypatch):
    calls = []
    monkeypatch.setattr(insights.sales_history, "history_through", lambda: date(2026, 12, 30))
    monkeypatch.setattr(insights, "_fetch", lambda view, cols, lo, hi, col: calls.append((view, lo, hi)) or [])
    insights.load_orders(date(2026, 12, 20), date(2027, 1, 5))
    assert ("v_history_order_facts", date(2026, 12, 20), date(2026, 12, 30)) in calls
    assert ("v_order_facts", date(2026, 12, 31), date(2027, 1, 5)) in calls     # nothing counted twice
    calls.clear()
    insights.load_orders(date(2027, 1, 1), date(2027, 1, 5))
    assert [c[0] for c in calls] == ["v_order_facts"]
    calls.clear()
    insights.load_orders(date(2026, 1, 1), date(2026, 3, 1))
    assert [c[0] for c in calls] == ["v_history_order_facts"]


def test_without_history_only_live_orders_are_read(monkeypatch):
    calls = []
    monkeypatch.setattr(insights.sales_history, "history_through", lambda: None)
    monkeypatch.setattr(insights, "_fetch", lambda view, cols, lo, hi, col: calls.append((view, lo, hi)) or [])
    insights.load_orders(date(2026, 1, 1), date(2026, 3, 1))
    assert calls == [("v_order_facts", date(2026, 1, 1), date(2026, 3, 1))]


def test_history_lines_get_their_litres_from_the_pack(monkeypatch):
    monkeypatch.setattr(insights.sales_history, "history_through", lambda: date(2026, 12, 30))
    monkeypatch.setattr(insights, "_fetch", lambda view, cols, lo, hi, col: [
        {"line_id": 7, "order_id": 3, "flavour": "Vanilla", "pack": "12 Cups", "quantity": 2, "line_total": 100},
        {"line_id": 8, "order_id": 3, "flavour": "Vanilla", "pack": "18 Pack", "quantity": 1, "line_total": 50}])
    lines = insights.load_lines(date(2026, 1, 1), date(2026, 2, 1))
    assert [(l["order_id"], l["unit_volume_ml"], l["units_per_pack"]) for l in lines] == [("h3", 150, 12), ("h3", 0, 1)]
    facts = insights.build_facts([_order("h3", "2026-01-05", 1, 150)], lines)
    assert round(sum(f["litres"] for f in facts), 1) == 3.6
