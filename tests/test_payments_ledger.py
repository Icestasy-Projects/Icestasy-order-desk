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
