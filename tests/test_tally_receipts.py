"""Receipt vouchers from Tally become client receipts. Invented names, numbers and amounts only."""
import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import app as appmod  # noqa: E402
import order_engine  # noqa: E402
import payments_ledger  # noqa: E402
import tally_receipts as tr  # noqa: E402
from tally_agent.tally_register import parse_register_xml  # noqa: E402

appmod.app.config["TESTING"] = True
CO = "Test Company"
AS_ON = date(2026, 12, 1)


# ── a small stand-in for the database ───────────────────────────────────────────────────────────
class Res:
    def __init__(self, data): self.data = data


class Q:
    def __init__(self, db, table):
        self.db, self.table, self.f, self.upd, self.ins, self.ups, self.lo, self.hi, self.n = db, table, [], None, None, None, None, None, None

    def select(self, *_a, **_k): return self
    def order(self, *_a, **_k): return self
    def limit(self, n): self.n = n; return self
    def range(self, a, b): self.lo, self.hi = a, b; return self
    def eq(self, c, v): self.f.append(lambda r: r.get(c) == v); return self
    def neq(self, c, v): self.f.append(lambda r: r.get(c) != v); return self
    def in_(self, c, vs): vs = set(vs); self.f.append(lambda r: r.get(c) in vs); return self
    def is_(self, c, v): self.f.append(lambda r: r.get(c) is None); return self
    def update(self, v): self.upd = v; return self
    def insert(self, v): self.ins = v; return self
    def upsert(self, v, on_conflict=None): self.ups = (v, on_conflict.split(",")); return self

    def _store(self, row):
        rows = self.db.tables.setdefault(self.table, [])
        new = dict(row, id=len(rows) + 1)
        if self.table == "receipts":
            new = {"source": "manual", "tally_company": None, "tally_voucher_no": None, "tally_voucher_date": None, "reference": None,
                   "bank_credit_date": None, "status": "collected", **new}
            if new["tally_voucher_no"] is not None and any(
                    (r["tally_company"], r["tally_voucher_no"], r["tally_voucher_date"]) == (new["tally_company"], new["tally_voucher_no"], new["tally_voucher_date"])
                    for r in rows):
                raise Exception("duplicate key value violates unique constraint")
        rows.append(new)
        return new

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.ins is not None:
            batch = self.ins if isinstance(self.ins, list) else [self.ins]
            return Res([dict(self._store(b)) for b in batch])
        if self.ups is not None:
            payload, keys = self.ups
            for p in payload:
                hit = [r for r in rows if all(r.get(k) == p.get(k) for k in keys)]
                if hit: hit[0].update(p)
                else: self._store(p)
            return Res([])
        hit = [r for r in rows if all(f(r) for f in self.f)]
        if self.upd is not None:
            for r in hit: r.update(self.upd)
            return Res([dict(r) for r in hit])
        if self.lo is not None: hit = hit[self.lo:self.hi + 1]
        if self.n: hit = hit[:self.n]
        return Res([dict(r) for r in hit])


class FakeSB:
    def __init__(self): self.tables = {}
    def schema(self, _s): return self
    def from_(self, t): return Q(self, t)


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    fake.tables["clients"] = [{"id": 1, "business_name": "Test Cafe", "status": "active"},
                              {"id": 2, "business_name": "Demo Dhaba", "status": "active"},
                              {"id": 3, "business_name": "Twin Name", "status": "active"},
                              {"id": 4, "business_name": "twin  name", "status": "active"}]
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    monkeypatch.setattr(payments_ledger, "ledger_as_on", lambda: AS_ON)
    return fake


def _v(no="R-1", day="2026-12-10", party="Test Cafe", amount="1000", **kw):
    row = {"voucher_type": "Receipt", "voucher_no": no, "date": day, "party": party, "amount": amount, "narration": "",
           "guid": f"guid-{no}", "cancelled": False, "deposit_ledger": "Test Bank", "reference": "UTR123", "mode_hint": "", "bank_date": None}
    row.update(kw)
    return row


def _receipts(sb): return sb.tables.get("receipts", [])


# ── reading the Tally file ──────────────────────────────────────────────────────────────────────
RECEIPT_XML = """<ENVELOPE><BODY><DATA><TALLYMESSAGE><VOUCHER VCHTYPE="Receipt">
<DATE>20261210</DATE><VOUCHERTYPENAME>Receipt</VOUCHERTYPENAME><VOUCHERNUMBER>R-7</VOUCHERNUMBER><GUID>g-7</GUID>
<NARRATION>Payment from Test Cafe</NARRATION><PARTYLEDGERNAME>Test Cafe</PARTYLEDGERNAME>
<ALLLEDGERENTRIES.LIST><LEDGERNAME>Test Cafe</LEDGERNAME><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>2500.00</AMOUNT></ALLLEDGERENTRIES.LIST>
<ALLLEDGERENTRIES.LIST><LEDGERNAME>Test Bank</LEDGERNAME><ISPARTYLEDGER>No</ISPARTYLEDGER><AMOUNT>-2500.00</AMOUNT>
<BANKALLOCATIONS.LIST><TRANSFERMODE>NEFT</TRANSFERMODE><UNIQUEREFERENCENUMBER>UTR999</UNIQUEREFERENCENUMBER><BANKERSDATE>20261211</BANKERSDATE></BANKALLOCATIONS.LIST>
</ALLLEDGERENTRIES.LIST></VOUCHER></TALLYMESSAGE></DATA></BODY></ENVELOPE>"""


def test_a_receipt_voucher_is_read_with_bank_details():
    [v] = parse_register_xml(RECEIPT_XML)
    assert (v["voucher_type"], v["voucher_no"], v["date"], v["party"], v["amount"]) == ("Receipt", "R-7", "2026-12-10", "Test Cafe", Decimal("2500.00"))
    assert (v["deposit_ledger"], v["reference"], v["mode_hint"], v["bank_date"]) == ("Test Bank", "UTR999", "NEFT", "2026-12-11")


def test_a_voucher_with_no_bank_details_reads_with_blanks():
    xml = RECEIPT_XML.replace("<BANKALLOCATIONS.LIST>", "<X>").replace("</BANKALLOCATIONS.LIST>", "</X>") \
        .replace("<TRANSFERMODE>NEFT</TRANSFERMODE><UNIQUEREFERENCENUMBER>UTR999</UNIQUEREFERENCENUMBER><BANKERSDATE>20261211</BANKERSDATE>", "")
    [v] = parse_register_xml(xml)
    assert (v["reference"], v["mode_hint"], v["bank_date"]) == ("", "", None)


def test_only_usable_receipts_are_kept():
    assert tr.clean_row(_v(voucher_type="Sales"), CO) is None
    assert tr.clean_row(_v(amount="0"), CO) is None
    assert tr.clean_row(_v(day="not a date"), CO) is None
    assert tr.clean_row(_v(no=""), CO) is None
    assert tr.clean_row(_v(amount=None, cancelled=True), CO)["cancelled"] is True
    assert tr.clean_row(_v(bank_date="2026-12-01"), CO)["bank_date"] is None      # before the voucher date: not believed


@pytest.mark.parametrize("deposit, hint, narration, mode", [
    ("Cash", "", "", "cash"), ("Test Bank", "NEFT", "", "neft"), ("Test Bank", "", "UPI from client", "upi"),
    ("Test Bank", "Cheque/DD", "", "cheque"), ("Test Bank", "e-Fund Transfer", "", "other"), ("Test Bank", "", "", "other")])
def test_how_it_was_paid_comes_from_what_tally_says(deposit, hint, narration, mode):
    assert tr.guess_mode(deposit, hint, narration) == mode


# ── storing them ────────────────────────────────────────────────────────────────────────────────
def test_receipts_wait_for_the_opening_balance_date(sb, monkeypatch):
    monkeypatch.setattr(payments_ledger, "ledger_as_on", lambda: None)
    with pytest.raises(ValueError, match="opening balances"):
        tr.sync_receipts([_v()], CO)


def test_a_receipt_is_added_for_the_client_with_the_name_matched_loosely(sb):
    out = tr.sync_receipts([_v(party="  test   CAFE ")], CO)
    assert out["summary"]["added"] == 1
    [r] = _receipts(sb)
    assert (r["client_id"], r["amount"], r["received_on"], r["source"], r["status"], r["bank_credit_date"]) == (1, "1000.00", "2026-12-10", "tally", "collected", None)
    assert r["tally_voucher_no"] == "R-1" and r["reference"] == "UTR123" and r["recorded_by"] is None


def test_it_is_confirmed_only_when_tally_shows_a_bank_date(sb):
    tr.sync_receipts([_v(no="A", bank_date="2026-12-12"), _v(no="B", amount="500")], CO)
    a, b = _receipts(sb)
    assert (a["status"], a["bank_credit_date"]) == ("confirmed", "2026-12-12")
    assert (b["status"], b["bank_credit_date"]) == ("collected", None)


def test_receipts_before_the_opening_date_are_skipped(sb):
    out = tr.sync_receipts([_v(day="2026-11-30")], CO)
    assert out["summary"]["before_opening"] == 1 and _receipts(sb) == []


def test_reading_the_same_voucher_twice_adds_it_once(sb):
    tr.sync_receipts([_v()], CO)
    out = tr.sync_receipts([_v()], CO)
    assert out["summary"]["unchanged"] == 1 and out["summary"]["added"] == 0 and len(_receipts(sb)) == 1


def test_an_edit_in_tally_updates_and_a_cancellation_voids(sb):
    tr.sync_receipts([_v()], CO)
    assert tr.sync_receipts([_v(amount="1200")], CO)["summary"]["updated"] == 1
    assert _receipts(sb)[0]["amount"] == "1200.00"
    assert tr.sync_receipts([_v(cancelled=True, amount=None)], CO)["summary"]["voided"] == 1
    assert _receipts(sb)[0]["status"] == "bounced"
    assert tr.sync_receipts([_v()], CO)["summary"]["unchanged"] == 1            # stays voided


def test_a_bank_date_that_arrives_later_confirms_the_receipt(sb):
    tr.sync_receipts([_v()], CO)
    tr.sync_receipts([_v(bank_date="2026-12-11")], CO)
    assert (_receipts(sb)[0]["status"], _receipts(sb)[0]["bank_credit_date"]) == ("confirmed", "2026-12-11")


def test_nothing_is_written_without_commit(sb):
    out = tr.sync_receipts([_v(), _v(no="B", party="Nobody Known")], CO, commit=False)
    assert out["summary"]["added"] == 1 and out["summary"]["to_check"] == 1
    assert _receipts(sb) == [] and sb.tables.get("tally_receipt_review", []) == []


# ── names that do not match ─────────────────────────────────────────────────────────────────────
def test_an_unknown_or_ambiguous_name_is_held_for_a_person(sb):
    out = tr.sync_receipts([_v(no="A", party="Nobody Known"), _v(no="B", party="Twin Name")], CO)
    assert out["summary"]["to_check"] == 2 and _receipts(sb) == []
    reasons = {r["voucher_no"]: r["reason"] for r in sb.tables["tally_receipt_review"]}
    assert reasons == {"A": "party_not_found", "B": "party_ambiguous"}


def test_a_held_voucher_is_added_once_the_name_matches_and_the_hold_is_cleared(sb):
    tr.sync_receipts([_v(party="Test Cafe Pvt")], CO)
    sb.tables["clients"][0]["business_name"] = "Test Cafe Pvt"
    out = tr.sync_receipts([_v(party="Test Cafe Pvt")], CO)
    assert out["summary"]["added"] == 1 and sb.tables["tally_receipt_review"][0]["status"] == "resolved"


def test_a_dismissed_voucher_is_not_raised_again(sb):
    tr.sync_receipts([_v(party="Nobody Known")], CO)
    tr.resolve_review(1, "dismiss", user_id=9)
    out = tr.sync_receipts([_v(party="Nobody Known")], CO)
    assert out["summary"]["to_check"] == 0 and sb.tables["tally_receipt_review"][0]["status"] == "dismissed"


# ── the same payment entered by hand and in Tally ───────────────────────────────────────────────
def _manual(sb, rid=100, amount="1000.00", day="2026-12-08", client=1, **kw):
    sb.tables.setdefault("receipts", []).append({"id": rid, "client_id": client, "amount": amount, "received_on": day, "source": "manual",
                                                 "tally_voucher_no": None, "tally_company": None, "tally_voucher_date": None,
                                                 "status": "collected", "reference": None, "bank_credit_date": None, **kw})


def test_a_payment_entered_by_hand_is_linked_not_added_twice(sb):
    _manual(sb)
    out = tr.sync_receipts([_v(bank_date="2026-12-11")], CO)
    assert out["summary"]["linked"] == 1 and out["summary"]["added"] == 0 and len(_receipts(sb)) == 1
    r = _receipts(sb)[0]
    assert (r["source"], r["tally_voucher_no"], r["status"], r["bank_credit_date"], r["reference"], r["received_on"]) == \
        ("tally", "R-1", "confirmed", "2026-12-11", "UTR123", "2026-12-08")


def test_a_different_amount_or_a_far_date_is_a_new_payment(sb):
    _manual(sb, 100, amount="900.00")
    _manual(sb, 101, day="2026-11-01")
    out = tr.sync_receipts([_v()], CO)
    assert out["summary"]["added"] == 1 and out["summary"]["linked"] == 0 and len(_receipts(sb)) == 3


def test_two_possible_matches_are_left_for_a_person(sb):
    _manual(sb, 100)
    _manual(sb, 101, day="2026-12-09")
    out = tr.sync_receipts([_v()], CO)
    assert out["summary"]["to_check"] == 1 and len(_receipts(sb)) == 2
    rv = sb.tables["tally_receipt_review"][0]
    assert rv["reason"] == "possible_duplicate" and rv["candidate_receipt_ids"] == [100, 101]


def test_one_manual_receipt_is_used_once(sb):
    _manual(sb)
    out = tr.sync_receipts([_v(no="A"), _v(no="B")], CO)
    assert out["summary"]["linked"] == 1 and out["summary"]["added"] == 1 and len(_receipts(sb)) == 2


def test_a_person_can_link_add_or_dismiss_a_possible_duplicate(sb):
    _manual(sb, 100); _manual(sb, 101, day="2026-12-09")
    tr.sync_receipts([_v(no="A"), _v(no="B", amount="1000")], CO)           # both held (two candidates each)
    assert [r["status"] for r in sb.tables["tally_receipt_review"]] == ["open", "open"]
    with pytest.raises(ValueError, match="Pick one"):
        tr.resolve_review(1, "link", 9, receipt_id=555)
    tr.resolve_review(1, "link", 9, receipt_id=101)
    assert [r for r in _receipts(sb) if r["id"] == 101][0]["tally_voucher_no"] == "A"
    tr.resolve_review(2, "add", 9)
    assert len(_receipts(sb)) == 3 and _receipts(sb)[-1]["tally_voucher_no"] == "B"
    with pytest.raises(ValueError, match="already resolved"):
        tr.resolve_review(1, "dismiss", 9)


def test_an_unknown_name_cannot_be_added_from_the_list(sb):
    tr.sync_receipts([_v(party="Nobody Known")], CO)
    with pytest.raises(ValueError, match="Fix the client name"):
        tr.resolve_review(1, "add", 9)


# ── who may do what ─────────────────────────────────────────────────────────────────────────────
def _status(role, method, url, **kw):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c.open(url, method=method, **kw).status_code


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(tr, "list_review", lambda status="open", limit=100: [])
    monkeypatch.setattr(tr, "resolve_review", lambda *a, **k: {"status": "dismissed"})
    monkeypatch.setattr(tr, "sync_receipts", lambda rows, company, commit=True: {"ok": True, "committed": commit, "summary": {}, "review": []})


@pytest.mark.parametrize("role", ["admin", "accounts"])
def test_admin_and_accountant_work_with_tally_receipts(stub, role):
    assert _status(role, "GET", "/api/payments/tally-review") == 200
    assert _status(role, "POST", "/api/payments/tally-review/1/resolve", json={"action": "dismiss"}) == 200


@pytest.mark.parametrize("role", ["salesperson", "mumbai_head"])
def test_sales_staff_cannot_see_or_settle_them(stub, role):
    assert _status(role, "GET", "/api/payments/tally-review") == 403
    assert _status(role, "POST", "/api/payments/tally-review/1/resolve", json={"action": "dismiss"}) == 403
    assert _status(role, "POST", "/api/admin/tally/receipts-upload") == 403


def test_sales_admin_can_look_but_not_change(stub):
    assert _status("manager", "GET", "/api/payments/tally-review") == 200
    assert _status("manager", "POST", "/api/payments/tally-review/1/resolve", json={"action": "dismiss"}) == 403


def test_the_agent_route_needs_the_key(stub):
    assert _status("salesperson", "POST", "/api/tally/receipts", json={"company": CO, "receipts": []}) == 401
