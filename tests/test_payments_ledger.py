import sys
from datetime import date
from decimal import Decimal as Dm
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import payments_ledger as pl  # noqa: E402

TODAY = date(2026, 12, 24)


def inv(oid, day, total, credit=0, paid=0):
    return {"order_id": oid, "order_no": f"N{oid}", "date": day, "total": total, "credit": credit, "paid": paid}


def test_oldest_invoice_is_settled_first():
    invs = [inv(2, date(2026, 12, 20), 500), inv(1, date(2026, 11, 1), 1000)]
    r = pl.allocate_ledger(0, invs, 1200, 0, TODAY)
    by = {i["order_id"]: i for i in r["items"]}
    assert by[1]["outstanding"] == 0 and by[2]["outstanding"] == Dm("300")
    assert r["balance"] == Dm("300") and r["advance"] == 0
    assert r["ageing"]["0-15"] == Dm("300") and r["ageing"]["61+"] == 0


def test_opening_balance_is_settled_before_any_invoice():
    r = pl.allocate_ledger(700, [inv(1, date(2026, 12, 1), 1000)], 700, 0, TODAY)
    assert r["items"][0]["order_no"] == "Opening balance" and r["items"][0]["outstanding"] == 0
    assert r["balance"] == Dm("1000")


def test_one_payment_covers_several_invoices_and_overpayment_is_advance():
    invs = [inv(1, date(2026, 12, 1), 100), inv(2, date(2026, 12, 2), 100)]
    r = pl.allocate_ledger(0, invs, 250, 0, TODAY)
    assert r["balance"] == Dm("-50") and r["advance"] == Dm("50") and r["outstanding"] == 0


def test_credit_notes_and_old_style_payments_reduce_the_invoice_and_scheme_credit_reduces_the_balance():
    r = pl.allocate_ledger(0, [inv(1, date(2026, 12, 1), 1000, credit=100, paid=400)], 0, 50, TODAY)
    assert r["items"][0]["due"] == Dm("500") and r["balance"] == Dm("450")


def test_settled_more_than_invoice_is_not_negative_due():
    r = pl.allocate_ledger(0, [inv(1, date(2026, 12, 1), 100, paid=150), inv(2, date(2026, 12, 2), 100)], 0, 0, TODAY)
    assert r["balance"] == Dm("50")      # 150 paid on the first covers 50 of the second


def test_ageing_buckets():
    assert [pl.bucket_for(n) for n in (0, 15, 16, 30, 31, 60, 61)] == ["0-15", "0-15", "16-30", "16-30", "31-60", "31-60", "61+"]


def good(**kw):
    d = {"amount": "1500.50", "mode": "upi", "reference": "UTR123", "received_on": "2026-12-20"}
    d.update(kw)
    return d


def test_receipt_validation():
    ok = pl.validate_receipt(good())
    assert ok["amount"] == Dm("1500.50") and ok["mode"] == "upi"
    for bad in ({"amount": "0"}, {"amount": "-5"}, {"amount": "abc"}, {"amount": None}, {"amount": "10.123"},
                {"amount": "1000000000"}, {"mode": "bitcoin"}, {"reference": ""}, {"received_on": "2999-01-01"},
                {"received_on": "not a date"}, {"bank_credit_date": "2026-12-19"}):
        with pytest.raises(ValueError):
            pl.validate_receipt(good(**bad))
    pl.validate_receipt(good(mode="cash", reference=""))          # cash needs no reference
    assert pl.validate_receipt(good(bank_credit_date="2026-12-21"))["bank_credit_date"] == date(2026, 12, 21)


# ── Opening balances, go-live day and overdue ────────────────────────────

def test_invoices_before_the_go_live_day_are_inside_the_opening_balance():
    invs = [inv(1, date(2026, 12, 1), 400), inv(2, date(2026, 12, 10), 300)]
    r = pl.allocate_ledger(1000, invs, 0, 0, TODAY, as_on=date(2026, 12, 10))
    assert [i["order_no"] for i in r["items"]] == ["Opening balance", "N2"]
    assert r["balance"] == Dm("1300")


def test_without_a_go_live_day_every_invoice_counts():
    r = pl.allocate_ledger(0, [inv(1, date(2026, 12, 1), 400)], 0, 0, TODAY)
    assert r["balance"] == Dm("400")


def test_overdue_is_past_invoice_date_plus_credit_days():
    invs = [inv(1, date(2026, 12, 1), 100), inv(2, date(2026, 12, 20), 200)]
    r = pl.allocate_ledger(0, invs, 0, 0, TODAY, terms_days=30)
    by = {i["order_id"]: i for i in r["items"]}
    assert by[1]["due_on"] == date(2026, 12, 31) and by[1]["overdue"] is False
    assert r["overdue"] == 0
    r = pl.allocate_ledger(0, invs, 0, 0, TODAY, terms_days=15)
    assert r["overdue"] == Dm("100")           # first invoice fell due on the 16th, the second on 4 Jan


def test_advance_clients_have_no_overdue_and_opening_balance_is_overdue_unless_paid():
    assert pl.allocate_ledger(500, [], 0, 0, TODAY)["overdue"] == Dm("500")
    assert pl.allocate_ledger(500, [], 500, 0, TODAY)["overdue"] == 0


def test_parse_balance():
    P = pl.parse_balance
    assert P("12,500.50 Dr") == Dm("12500.50") and P("₹ 300 Cr") == Dm("-300")
    assert P("-250") == Dm("-250") and P(1200, "Cr") == Dm("-1200") and P("90", "dr") == Dm("90")
    for bad in ("abc", "", "12.345", "-5 Dr", "100 Dr"):
        with pytest.raises(ValueError):
            P(bad, "Cr") if bad == "100 Dr" else P(bad)


CL = [{"id": 1, "business_name": "Alpha", "opening_balance": 0},
      {"id": 2, "business_name": "Beta", "opening_balance": 500},
      {"id": 3, "business_name": "Twin", "opening_balance": 0}, {"id": 4, "business_name": "Twin", "opening_balance": 0},
      {"id": 5, "business_name": "Gamma", "opening_balance": 70}]


def test_plan_matches_by_exact_ledger_name_and_reports_the_rest():
    rows = [{"name": "Alpha", "balance": "1,000 Dr"}, {"name": "Beta", "balance": "500"}, {"name": "Twin", "balance": "5"},
            {"name": "Nobody", "balance": "9"}, {"name": "alpha", "balance": "9"}, {"name": "Alpha", "balance": "2"},
            {"name": "Gamma", "balance": "x"}]
    p = pl.plan_opening_balances(rows, CL)
    assert p["changes"] == [{"id": 1, "name": "Alpha", "old": 0.0, "new": 1000.0}]
    assert p["unchanged"] == 1 and p["ambiguous"] == ["Twin"] and p["not_found"] == ["Nobody", "alpha"]
    assert [i["error"] for i in p["invalid"]] == ["Listed twice", "'x' is not an amount"]
    assert p["not_listed_with_balance"] == [{"id": 5, "name": "Gamma", "balance": 70.0}]


def test_zero_missing_clears_clients_tally_no_longer_lists():
    p = pl.plan_opening_balances([{"name": "Alpha", "balance": "10 Dr"}], CL, zero_missing=True)
    assert {"id": 2, "name": "Beta", "old": 500.0, "new": 0.0} in p["changes"] and p["not_listed_with_balance"] == []


def test_plan_can_match_by_client_id():
    p = pl.plan_opening_balances([{"client_id": 2, "balance": "20 Cr"}, {"client_id": 99, "balance": "1"}], CL)
    assert p["changes"] == [{"id": 2, "name": "Beta", "old": 500.0, "new": -20.0}] and p["not_found"] == ["99"]
