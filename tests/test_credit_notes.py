import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import order_engine  # noqa: E402


class Res:
    def __init__(self, data): self.data = data


class Q:
    def __init__(self, db, table):
        self.db, self.table, self.f, self.upd, self.ins = db, table, [], None, None
        self.lo = self.hi = None
    def select(self, *_a, **_k): return self
    def order(self, *_a, **_k): return self
    def limit(self, *_a): return self
    def range(self, a, b): self.lo, self.hi = a, b; return self
    def eq(self, c, v): self.f.append(lambda r: r.get(c) == v); return self
    def in_(self, c, vs): vs = set(vs); self.f.append(lambda r: r.get(c) in vs); return self
    def gte(self, c, v): self.f.append(lambda r: r.get(c) >= v); return self
    def lt(self, c, v): self.f.append(lambda r: r.get(c) < v); return self
    def update(self, v): self.upd = v; return self
    def insert(self, v): self.ins = v; return self
    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.ins is not None:
            new = dict(self.ins, id=len(rows) + 1); rows.append(new); return Res([new])
        hit = [r for r in rows if all(f(r) for f in self.f)]
        if self.upd is not None:
            for r in hit: r.update(self.upd)
            return Res(hit)
        if self.lo is not None: hit = hit[self.lo:self.hi + 1]
        return Res([dict(r) for r in hit])


class RPC:
    def __init__(self, db, name, args): self.db, self.name, self.args = db, name, args
    def execute(self):
        self.db.rpc_calls.append((self.name, self.args))
        if self.db.rpc_error: raise Exception(self.db.rpc_error)
        return Res([{"id": 1, "cn_no": "CN/26-27/0001", "amount": self.args["p_amount"], "discount_pct": self.args["p_pct"]}])


class FakeSB:
    def __init__(self): self.tables, self.rpc_calls, self.rpc_error = {}, [], None
    def schema(self, _s): return self
    def from_(self, t): return Q(self, t)
    def rpc(self, name, args): return RPC(self, name, args)


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    monkeypatch.setattr(order_engine, "_require_order_in_region", lambda *_a, **_k: None)
    fake.tables["orders"] = [
        {"id": 1, "order_no": "MUM/26/12/0001", "total_amount": "20000.00", "status": "delivered", "shipping_address_id": None},
        {"id": 2, "order_no": "MUM/26/12/0002", "total_amount": "5000.00", "status": "draft", "shipping_address_id": None},
    ]
    return fake


def test_percentage_credit_is_computed_on_invoice_value(sb):
    cn = order_engine.issue_credit_note(1, "Chain deal", user_id=9, pct=10)
    name, args = sb.rpc_calls[0]
    assert name == "issue_credit_note" and args["p_amount"] == "2000.00" and args["p_pct"] == "10"
    assert args["p_reason"] == "Chain deal" and args["p_user"] == 9
    assert cn["order_no"] == "MUM/26/12/0001"


def test_fixed_amount_records_the_implied_percentage(sb):
    order_engine.issue_credit_note(1, "Settlement", user_id=9, amount=500)
    _n, args = sb.rpc_calls[0]
    assert args["p_amount"] == "500.00" and args["p_pct"] == "2.500"


@pytest.mark.parametrize("kw,msg", [
    (dict(reason=" ", pct=10), "reason"),
    (dict(reason="x", pct=10, amount=5), "either"),
    (dict(reason="x"), "either"),
    (dict(reason="x", pct=0), "above 0"),
    (dict(reason="x", pct=101), "at most 100"),
    (dict(reason="x", amount=0), "positive"),
])
def test_bad_input_is_rejected_before_touching_the_database(sb, kw, msg):
    with pytest.raises(ValueError, match=msg):
        order_engine.issue_credit_note(1, user_id=9, **kw)
    assert sb.rpc_calls == []


def test_only_billable_orders_can_be_credited(sb):
    with pytest.raises(ValueError, match="approved or completed"):
        order_engine.issue_credit_note(2, "x", user_id=9, pct=10)


def test_database_cap_error_is_surfaced(sb):
    sb.rpc_error = "Credit notes would exceed the invoice value"
    with pytest.raises(ValueError, match="exceed"):
        order_engine.issue_credit_note(1, "x", user_id=9, pct=10)


def test_totals_ignore_cancelled_notes(sb):
    sb.tables["credit_notes"] = [
        {"order_id": 1, "amount": "2000", "status": "issued"},
        {"order_id": 1, "amount": "500", "status": "cancelled"},
        {"order_id": 3, "amount": "100", "status": "issued"},
    ]
    assert order_engine.credit_totals_by_order([1]) == {1: 2000.0}
    assert order_engine.credit_totals_by_order() == {1: 2000.0, 3: 100.0}


def test_mark_paid_collects_invoice_less_credit(sb):
    sb.tables["credit_notes"] = [{"order_id": 1, "amount": "2000", "status": "issued"}]
    pay = order_engine.mark_payment_received(1, received_by=9)
    assert float(pay["amount"]) == 18000.0


def test_mark_paid_refuses_when_credit_covers_everything(sb):
    sb.tables["credit_notes"] = [{"order_id": 1, "amount": "20000", "status": "issued"}]
    with pytest.raises(ValueError, match="nothing left"):
        order_engine.mark_payment_received(1, received_by=9)


def test_cancel_needs_reason_and_only_cancels_issued(sb):
    sb.tables["credit_notes"] = [{"id": 1, "status": "issued"}, {"id": 2, "status": "cancelled"}]
    with pytest.raises(ValueError, match="reason"):
        order_engine.cancel_credit_note(1, "", 9)
    assert order_engine.cancel_credit_note(1, "Raised in error", 9)["status"] == "cancelled"
    with pytest.raises(ValueError, match="already cancelled"):
        order_engine.cancel_credit_note(2, "again", 9)


def test_tally_feed_shape(sb):
    sb.tables["credit_notes"] = [{
        "id": 1, "cn_no": "CN/26-27/0001", "amount": "2000.00", "discount_pct": "10.000", "reason": "Chain deal",
        "status": "issued", "created_at": "2026-12-20T05:00:00+00:00",
        "orders": {"order_no": "MUM/26/12/0001", "created_at": "2026-12-10T05:00:00+00:00", "billing_address_id": 7},
        "clients": {"business_name": "Banana Leaf", "gstin": "27AAAAA0000A1Z5"},
    }]
    sb.tables["addresses"] = [{"id": 7, "gstin": "27BBBBB1111B1Z5"}]
    out = order_engine.list_tally_credit_notes()
    assert out == [{
        "creditNoteNo": "CN/26-27/0001", "creditNoteDate": "2026-12-20", "partyName": "Banana Leaf",
        "partyGstin": "27BBBBB1111B1Z5", "originalInvoiceNo": "MUM/26/12/0001", "originalInvoiceDate": "2026-12-10",
        "ledger": "Discount Allowed", "amount": 2000.0, "discountPct": 10.0,
        "narration": "Discount on invoice MUM/26/12/0001 - Chain deal", "gstAdjustment": False, "status": "issued",
    }]


def test_credit_notes_workbook_totals_only_issued():
    import openpyxl
    from reports import build_credit_notes_workbook
    notes = [
        {"cn_no": "CN/26-27/0001", "created_at": "2026-12-17T05:00:00+00:00", "status": "issued", "client_name": "A", "city": "",
         "order_no": "ORD1", "invoice_date": None, "discount_pct": 10.0, "amount": 100.0, "reason": "=SUM(1)", "issued_by": "x"},
        {"cn_no": "CN/26-27/0002", "created_at": "2026-12-17T05:00:00+00:00", "status": "cancelled", "client_name": "B", "city": "",
         "order_no": "ORD2", "invoice_date": None, "discount_pct": None, "amount": 50.0, "reason": "r", "issued_by": "x"},
    ]
    ws = openpyxl.load_workbook(build_credit_notes_workbook(notes)).active
    vals = [[c.value for c in r] for r in ws.iter_rows()]
    assert 100.0 in [v for r in vals for v in r]
    assert not any(c.data_type == "f" for r in ws.iter_rows() for c in r)   # no live formulas
    totals = [r[8] for r in vals if r[7] == 'Total issued']
    assert totals == [100.0]
