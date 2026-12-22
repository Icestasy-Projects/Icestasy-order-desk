"""Prompt-payment scheme. The rates below are INVENTED for the tests: real rates live in
sales.scheme_rules and never in this public repo."""
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import order_engine  # noqa: E402
import scheme  # noqa: E402

MONTH = date(2030, 1, 1)
TODAY_BEFORE = date(2030, 2, 5)    # inside every window
TODAY_AFTER = date(2030, 2, 20)    # after every deadline

# Invented: early 6% if paid by the 8th, advance 4%, volume slabs paid by the 12th.
RULES = [
    {"kind": "early_payment", "min_billing": 0, "pct": 6, "pay_by_day": 8, "effective_from": "2030-01-01"},
    {"kind": "advance", "min_billing": 0, "pct": 4, "pay_by_day": None, "effective_from": "2030-01-01"},
    {"kind": "volume", "min_billing": 5000, "pct": 2, "pay_by_day": 12, "effective_from": "2030-01-01"},
    {"kind": "volume", "min_billing": 8000, "pct": 9, "pay_by_day": 12, "effective_from": "2030-01-01"},
]


def rule_set(rules=RULES, month=MONTH):
    return scheme.rules_in_force(rules, month)


def o(i, billing, paid_on, mode="invoice"):
    return {"id": i, "order_no": f"X/{i}", "payment_mode": mode, "billing": Decimal(str(billing)), "paid_on": paid_on}


def run(orders, today=TODAY_AFTER, rules=RULES):
    return scheme.compute_outlet_month(orders, rule_set(rules), MONTH, today)


def test_early_payment_wins_when_it_is_the_higher():
    r = run([o(1, 6000, date(2030, 2, 7)), o(2, 4000, date(2030, 2, 6))])   # 10,000 paid by the 8th
    assert r["early_amount"] == Decimal("600.00") and r["volume_amount"] == Decimal("900.00")
    assert r["amount"] == Decimal("900.00") and r["basis"] == "volume"      # 9% slab (8,000+) beats 6%


def test_early_payment_applies_when_slab_is_lower():
    r = run([o(1, 6000, date(2030, 2, 7))])      # slab 2% of 6,000 = 120, early 6% = 360
    assert r["amount"] == Decimal("360.00") and r["basis"] == "early_payment"
    assert r["reason"].startswith("Prompt-payment scheme, January 2030: early payment 6% on 6,000.00")


def test_never_both_only_the_higher_applies():
    r = run([o(1, 10000, date(2030, 2, 1))])
    assert r["amount"] == max(r["early_amount"], r["volume_amount"])


def test_paid_after_the_early_deadline_leaves_only_volume():
    r = run([o(1, 10000, date(2030, 2, 11))])    # after the 8th, before the 12th
    assert r["early_amount"] == 0 and r["amount"] == Decimal("900.00") and r["basis"] == "volume"


def test_paid_after_every_deadline_earns_nothing():
    r = run([o(1, 10000, date(2030, 2, 13))])
    assert r["amount"] == 0 and r["status"] == "none" and "after the deadline" in " ".join(r["notes"])


def test_one_unpaid_invoice_forfeits_the_credit_part():
    r = run([o(1, 6000, date(2030, 2, 3)), o(2, 4000, None)])
    assert r["amount"] == 0 and r["status"] == "none"


def test_bank_credit_on_the_deadline_day_counts():
    r = run([o(1, 1000, date(2030, 2, 8))])
    assert r["early_amount"] == Decimal("60.00")


def test_slab_is_picked_by_billing_total():
    assert run([o(1, 4999, date(2030, 2, 1))])["volume_amount"] == 0
    assert run([o(1, 5000, date(2030, 2, 1))])["volume_amount"] == Decimal("100.00")
    assert run([o(1, 8000, date(2030, 2, 1))])["volume_amount"] == Decimal("720.00")


def test_waiting_until_the_last_deadline_then_ready():
    paid = [o(1, 1000, date(2030, 2, 3))]
    assert run(paid, today=TODAY_BEFORE)["status"] == "waiting"
    assert run(paid, today=TODAY_AFTER)["status"] == "ready"
    unpaid = [o(1, 1000, None)]
    assert run(unpaid, today=TODAY_BEFORE)["status"] == "waiting"     # could still be paid in time
    assert run(unpaid, today=TODAY_AFTER)["status"] == "none"


def test_advance_orders_earn_their_own_rate_and_stay_out_of_credit_billing():
    r = run([o(1, 2000, date(2030, 1, 5), mode="advance"), o(2, 1000, date(2030, 2, 2))])
    assert r["advance_amount"] == Decimal("80.00")           # 4% of 2,000
    assert r["billing_credit"] == Decimal("1000.00") and r["early_amount"] == Decimal("60.00")
    assert r["amount"] == Decimal("140.00") and r["basis"] == "advance+early_payment"
    assert {i for i, _b in r["orders"]} == {1, 2}


def test_unpaid_advance_order_earns_nothing():
    r = run([o(1, 2000, None, mode="advance")])
    assert r["amount"] == 0 and r["notes"]


def test_amounts_round_half_up_to_paise():
    r = run([o(1, "333.33", date(2030, 2, 1))])
    assert r["early_amount"] == Decimal("20.00")    # 19.9998


def test_rates_apply_only_from_their_effective_date():
    assert scheme.rules_in_force(RULES, date(2029, 12, 1)) == {"early": None, "advance": None, "slabs": []}
    ended = [{**RULES[0], "effective_to": "2030-01-31"}]
    assert scheme.rules_in_force(ended, date(2030, 1, 1))["early"] is not None
    assert scheme.rules_in_force(ended, date(2030, 2, 1))["early"] is None
    assert scheme.rules_in_force([{**RULES[0], "active": False}], MONTH)["early"] is None


def test_deadlines_fall_in_the_next_month():
    assert scheme.deadline(date(2030, 1, 1), 10) == date(2030, 2, 10)
    assert scheme.deadline(date(2030, 12, 1), 15) == date(2031, 1, 15)
    assert scheme.last_deadline(rule_set(), MONTH) == date(2030, 2, 12)


def test_month_parsing():
    assert scheme.parse_month("2030-01") == date(2030, 1, 1)
    for bad in ("", "2030", "January", "2030-13"):
        with pytest.raises(ValueError, match="Month"):
            scheme.parse_month(bad)


# ── Database layer, against a fake ──────────────────────────────────────────

class Res:
    def __init__(self, data): self.data = data


class Q:
    def __init__(self, db, table):
        self.db, self.table, self.f, self.lo, self.hi = db, table, [], None, None
    def select(self, *_a, **_k): return self
    def order(self, *_a, **_k): return self
    def limit(self, *_a): return self
    def range(self, a, b): self.lo, self.hi = a, b; return self
    def eq(self, c, v): self.f.append(lambda r: r.get(c) == v); return self
    def in_(self, c, vs): vs = set(vs); self.f.append(lambda r: r.get(c) in vs); return self
    def gte(self, c, v): self.f.append(lambda r: r.get(c) >= v); return self
    def lt(self, c, v): self.f.append(lambda r: r.get(c) < v); return self
    def execute(self):
        hit = [dict(r) for r in self.db.tables.get(self.table, []) if all(f(r) for f in self.f)]
        if self.lo is not None: hit = hit[self.lo:self.hi + 1]
        return Res(hit)


class RPC:
    def __init__(self, db, name, args): self.db, self.name, self.args = db, name, args
    def execute(self):
        self.db.rpc_calls.append((self.name, self.args))
        if self.args["p_client_id"] in self.db.rpc_fail: raise Exception("A scheme credit note for this outlet and month already exists")
        return Res([{"id": len(self.db.rpc_calls), "cn_no": f"CN/29-30/{len(self.db.rpc_calls):04d}", "amount": self.args["p_amount"]}])


class FakeSB:
    def __init__(self): self.tables, self.rpc_calls, self.rpc_fail = {}, [], set()
    def schema(self, _s): return self
    def from_(self, t): return Q(self, t)
    def rpc(self, name, args): return RPC(self, name, args)


def order_row(i, client, total, mode="invoice", discount=0, status="delivered", day=10):
    return {"id": i, "order_no": f"MUM/30/01/{i:04d}", "client_id": client, "status": status, "payment_mode": mode,
            "total_amount": str(total), "discount_amount": str(discount), "created_at": f"2030-01-{day:02d}T05:00:00+00:00"}


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    monkeypatch.setattr(scheme, "_sb", lambda: fake)
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    fake.tables["scheme_rules"] = [dict(r, id=i) for i, r in enumerate(RULES)]
    fake.tables["clients"] = [
        {"id": 1, "business_name": "Alpha Cafe", "city": "Mumbai", "special_price": False, "fssai_no": ""},
        {"id": 2, "business_name": "Beta Hotel", "city": "Pune", "special_price": True, "fssai_no": ""},
        {"id": 3, "business_name": "Gamma Foods", "city": "Delhi", "special_price": False, "fssai_no": ""},
    ]
    fake.tables["orders"] = [
        order_row(1, 1, 6000), order_row(2, 1, 4000),             # Alpha: 10,000, both paid in time
        order_row(3, 2, 9000),                                     # Beta: special price
        order_row(4, 3, 9000, discount=500),                       # Gamma: only order has a manual discount
        order_row(5, 3, 1000, status="cancelled"),                 # cancelled: never billed
    ]
    fake.tables["payments"] = [
        {"order_id": 1, "amount": "6000", "status": "received", "received_at": "2030-02-03T05:00:00+00:00", "bank_credit_date": None},
        {"order_id": 2, "amount": "4000", "status": "received", "received_at": "2030-02-15T05:00:00+00:00", "bank_credit_date": "2030-02-04"},
        {"order_id": 3, "amount": "9000", "status": "received", "received_at": "2030-02-03T05:00:00+00:00", "bank_credit_date": None},
    ]
    fake.tables["credit_notes"] = []
    return fake


def test_preview_uses_the_bank_credit_date_not_the_recorded_date(sb):
    pv = scheme.preview_month("2030-01", today=TODAY_AFTER)
    alpha = next(r for r in pv["rows"] if r["client_id"] == 1)
    assert alpha["status"] == "ready" and alpha["amount"] == 900.0    # order 2 recorded on the 15th, credited on the 4th


def test_special_price_outlets_and_discounted_orders_are_left_out(sb):
    pv = scheme.preview_month("2030-01", today=TODAY_AFTER)
    by = {r["client_id"]: r for r in pv["rows"]}
    assert by[2]["status"] == "special_price" and by[2]["amount"] == 0
    assert 3 not in by                          # its only billable order carried a manual discount
    assert pv["totals"]["ready"] == 1 and pv["totals"]["ready_amount"] == 900.0


def test_a_late_recorded_payment_without_a_bank_date_is_late(sb):
    sb.tables["payments"][1]["bank_credit_date"] = None     # recorded on the 15th
    alpha = next(r for r in scheme.preview_month("2030-01", today=TODAY_AFTER)["rows"] if r["client_id"] == 1)
    assert alpha["status"] == "none" and alpha["amount"] == 0


def test_correction_credit_notes_reduce_the_billing(sb):
    sb.tables["credit_notes"] = [{"order_id": 1, "amount": "1000", "status": "issued", "cn_type": "correction", "client_id": 1}]
    sb.tables["payments"][0]["amount"] = "5000"
    alpha = next(r for r in scheme.preview_month("2030-01", today=TODAY_AFTER)["rows"] if r["client_id"] == 1)
    assert alpha["billing_credit"] == 9000.0 and alpha["amount"] == 810.0      # 9% of 9,000


def test_cannot_issue_before_the_last_deadline(sb):
    with pytest.raises(ValueError, match="2030-02-12"):
        scheme.issue_month("2030-01", user_id=9, today=TODAY_BEFORE)
    assert sb.rpc_calls == []


def test_issue_creates_one_scheme_credit_note_per_outlet_with_its_invoices(sb):
    out = scheme.issue_month("2030-01", user_id=9, today=TODAY_AFTER)
    assert [i["business_name"] for i in out["issued"]] == ["Alpha Cafe"] and out["total"] == 900.0
    name, a = sb.rpc_calls[0]
    assert name == "issue_scheme_credit_note" and a["p_client_id"] == 1 and a["p_month"] == "2030-01-01"
    assert a["p_amount"] == "900.00" and a["p_base"] == "10000.00" and a["p_pct"] == "9.000"
    assert a["p_order_ids"] == [1, 2] and a["p_order_bases"] == ["6000.00", "4000.00"] and a["p_user"] == 9
    assert a["p_fy"] == "29-30"          # Feb 2030 is financial year 29-30


def test_an_outlet_already_credited_for_the_month_is_not_issued_again(sb):
    sb.tables["credit_notes"] = [{"id": 5, "cn_no": "CN/29-30/0001", "client_id": 1, "amount": "900", "status": "issued",
                                  "cn_type": "scheme", "scheme_month": "2030-01-01", "order_id": None}]
    pv = scheme.preview_month("2030-01", today=TODAY_AFTER)
    assert next(r for r in pv["rows"] if r["client_id"] == 1)["status"] == "issued"
    assert scheme.issue_month("2030-01", user_id=9, today=TODAY_AFTER)["issued"] == []
    assert sb.rpc_calls == []


def test_one_outlet_failing_does_not_stop_the_others(sb):
    sb.tables["orders"].append(order_row(6, 3, 6000))
    sb.tables["payments"].append({"order_id": 6, "amount": "6000", "status": "received",
                                  "received_at": "2030-02-02T05:00:00+00:00", "bank_credit_date": None})
    sb.rpc_fail = {1}
    out = scheme.issue_month("2030-01", user_id=9, today=TODAY_AFTER)
    assert [f["client_id"] for f in out["failed"]] == [1] and [i["client_id"] for i in out["issued"]] == [3]


def test_issue_can_be_limited_to_chosen_outlets(sb):
    assert scheme.issue_month("2030-01", user_id=9, client_ids=[3], today=TODAY_AFTER)["issued"] == []
    assert sb.rpc_calls == []


def test_no_rates_in_force_is_an_error(sb):
    with pytest.raises(ValueError, match="No scheme rates"):
        scheme.preview_month("2029-06", today=TODAY_AFTER)


# ── Where scheme credit notes touch the rest of the system ──────────────────

def test_correction_totals_and_summary_ignore_scheme_notes(sb):
    sb.tables["credit_notes"] = [
        {"order_id": 1, "amount": "100", "status": "issued", "cn_type": "correction", "client_id": 1},
        {"order_id": None, "amount": "900", "status": "issued", "cn_type": "scheme", "client_id": 1},
    ]
    assert order_engine.credit_totals_by_order() == {1: 100.0}
    assert order_engine.credit_note_summary() == {1: {"count": 1, "total": 100.0}}
    assert order_engine.scheme_credit_by_client() == {1: 900.0}
    assert order_engine.scheme_credit_by_client([2]) == {}


def test_tally_feed_marks_scheme_notes_and_has_no_invoice(sb):
    sb.tables["credit_notes"] = [{
        "id": 1, "cn_no": "CN/29-30/0001", "cn_type": "scheme", "scheme_month": "2030-01-01", "amount": "900.00",
        "discount_pct": "9.000", "reason": "Prompt-payment scheme, January 2030: volume slab 9% on 10,000.00",
        "status": "issued", "created_at": "2030-02-20T05:00:00+00:00", "orders": None,
        "clients": {"business_name": "Alpha Cafe", "gstin": "27AAAAA0000A1Z5"},
    }]
    sb.tables["addresses"] = []
    row = order_engine.list_tally_credit_notes()[0]
    assert row["creditNoteType"] == "scheme" and row["schemeMonth"] == "2030-01"
    assert row["originalInvoiceNo"] == "" and row["gstAdjustment"] is False
    assert row["narration"].startswith("Prompt-payment scheme, January 2030")


def test_mark_paid_stores_the_bank_credit_date_and_rejects_the_future(sb, monkeypatch):
    sb.tables["orders"] = [{"id": 1, "total_amount": "20000.00", "status": "delivered", "order_no": "X", "shipping_address_id": None}]
    sb.tables["payments"] = []
    inserted = {}

    class Ins(Q):
        def insert(self, v): inserted.update(v); self.ins = v; return self
        def execute(self):
            return Res([inserted]) if getattr(self, "ins", None) else super().execute()
    sb.from_ = lambda t: Ins(sb, t)
    monkeypatch.setattr(order_engine, "_require_order_in_region", lambda *_a, **_k: None)
    with pytest.raises(ValueError, match="future"):
        order_engine.mark_payment_received(1, 9, bank_credit_date="2999-01-01")
    with pytest.raises(ValueError, match="valid date"):
        order_engine.mark_payment_received(1, 9, bank_credit_date="soon")
    order_engine.mark_payment_received(1, 9, bank_credit_date="2020-03-04")
    assert inserted["bank_credit_date"] == "2020-03-04"


def test_credit_note_queries_name_the_orders_link_explicitly(sb, monkeypatch):
    """credit_notes now links to orders two ways (directly and through credit_note_orders), so a bare
    orders(...) embed is ambiguous and the database refuses it. Every embed must name the direct key."""
    seen = []

    class Spy(Q):
        def select(self, cols="*", *_a, **_k):
            seen.append(cols)
            return self
    monkeypatch.setattr(sb, "from_", lambda t: Spy(sb, t))
    sb.tables["credit_notes"], sb.tables["addresses"] = [], []
    order_engine.list_credit_notes_all()
    order_engine.list_tally_credit_notes()
    embeds = [c for c in seen if "orders" in c and "order_no" in c]
    assert len(embeds) == 2 and all("orders!credit_notes_order_id_fkey(" in c for c in embeds)
