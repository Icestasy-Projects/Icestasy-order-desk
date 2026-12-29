"""Tally vouchers read back: parsing a Tally export, matching to orders, duplicates, mismatches, who may call what."""
import io
import os
import sys
from decimal import Decimal as D
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import app as appmod  # noqa: E402
import tally_sync  # noqa: E402
from tally_agent.tally_register import parse_register_xml  # noqa: E402

NARR = "Order Desk DEL/26/01/0001 (id 101)"
EXPORT = f"""<?xml version="1.0" encoding="UTF-8"?>
<ENVELOPE><BODY><DATA><TALLYMESSAGE xmlns:UDF="TallyUDF">
<VOUCHER VCHTYPE="Icecream Sale - Rest of India" ACTION="Create">
 <DATE>20260105</DATE><VOUCHERTYPENAME>Icecream Sale - Rest of India</VOUCHERTYPENAME>
 <VOUCHERNUMBER>DEL12/TEST/0101</VOUCHERNUMBER><PARTYLEDGERNAME>Test Cafe - Sample Place</PARTYLEDGERNAME>
 <NARRATION>{NARR}</NARRATION><GUID>g-1</GUID>
 <ALLLEDGERENTRIES.LIST><LEDGERNAME>Test Cafe - Sample Place</LEDGERNAME><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>-1050.00</AMOUNT></ALLLEDGERENTRIES.LIST>
 <ALLLEDGERENTRIES.LIST><LEDGERNAME>CGST - Sale 5%</LEDGERNAME><AMOUNT>213.67</AMOUNT></ALLLEDGERENTRIES.LIST>
</VOUCHER>
<VOUCHER VCHTYPE="Receipt"><DATE>20260105</DATE><VOUCHERNUMBER>R-9</VOUCHERNUMBER><NARRATION>cash &#4; received</NARRATION></VOUCHER>
<VOUCHER VCHTYPE="Icecream Sale - Rest of India"><DATE>20260106</DATE><VOUCHERNUMBER>DEL12/TEST/0102</VOUCHERNUMBER>
 <ISCANCELLED>Yes</ISCANCELLED><NARRATION>{NARR}</NARRATION></VOUCHER>
</TALLYMESSAGE></DATA></BODY></ENVELOPE>"""


def test_parse_reads_number_date_party_amount_and_cancelled():
    rows = parse_register_xml(EXPORT)
    assert [r["voucher_no"] for r in rows] == ["DEL12/TEST/0101", "R-9", "DEL12/TEST/0102"]
    first = rows[0]
    assert first["date"] == "2026-01-05" and first["amount"] == D("1050.00") and first["narration"] == NARR
    assert first["voucher_type"] == "Icecream Sale - Rest of India" and not first["cancelled"]
    assert rows[2]["cancelled"] is True


def test_parse_refuses_entity_tricks():
    with pytest.raises(ValueError):
        parse_register_xml('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><ENVELOPE/>')


def test_order_reference_from_narration():
    assert tally_sync.order_reference(NARR) == ("DEL/26/01/0001", 101)
    assert tally_sync.order_reference("sales to someone") == (None, None)


ORDERS = {101: {"id": 101, "order_no": "DEL/26/01/0001"}}
TOTALS = {101: D("1050.00")}


def _row(no, date="2026-01-05", amount="1050.00", narration=NARR, cancelled=False):
    c = tally_sync.clean_row({"voucher_no": no, "date": date, "amount": amount, "narration": narration,
                              "cancelled": cancelled, "voucher_type": "Sale"}, "Test Co")
    return c


def test_status_matched_mismatch_duplicate_unmatched_cancelled():
    ok, dup = _row("A1"), _row("A2", date="2026-01-06")
    wrong = _row("B1", amount="900.00", narration="Order Desk DEL/26/01/0002 (id 99)")
    other = _row("C1", narration="Order Desk DEL/26/01/0001 (id 5)")  # id does not belong to that order number
    gone = _row("D1", cancelled=True)
    tally_sync.decide_status([ok, dup, wrong, other, gone], ORDERS, TOTALS)
    assert (ok["status"], ok["order_id"]) == ("matched", 101)
    assert dup["status"] == "duplicate"
    assert wrong["status"] == "unmatched" and wrong["order_id"] is None
    assert other["status"] == "unmatched"
    assert gone["status"] == "cancelled"
    off = _row("E1", amount="900.00")
    tally_sync.decide_status([off], ORDERS, TOTALS)
    assert off["status"] == "amount_mismatch" and off["expected_amount"] == "1050.00"


def test_a_cancelled_voucher_does_not_make_the_next_one_a_duplicate():
    gone, redo = _row("D1", cancelled=True), _row("D2", date="2026-01-06")
    tally_sync.decide_status([gone, redo], ORDERS, TOTALS)
    assert redo["status"] == "matched"


class Q:
    def __init__(self, db, table): self.db, self.table, self.op, self.payload = db, table, "select", None
    def select(self, *a, **k): return self
    def eq(self, *a): return self
    def neq(self, *a): return self
    def in_(self, *a): return self
    def order(self, *a, **k): return self
    def limit(self, *a): return self
    def upsert(self, rows, **k): self.op, self.payload = "upsert", rows; return self
    def update(self, row): self.op, self.payload = "update", row; return self
    def execute(self):
        class R: data = []
        r = R()
        if self.op == "select":
            r.data = self.db.get(self.table, [])
        else:
            self.db.setdefault("writes", []).append((self.table, self.op, self.payload))
        return r


class FakeSb:
    def __init__(self, db): self.db = db
    def schema(self, name): return self
    def from_(self, table): return Q(self.db, table)


def test_sync_stores_nothing_on_a_check_and_stores_on_commit(monkeypatch):
    db = {"orders": [{"id": 101, "order_no": "DEL/26/01/0001"}],
          "v_order_invoice_totals": [{"order_id": 101, "invoice_total": "1050"}], "tally_vouchers": []}
    monkeypatch.setattr(tally_sync, "_sb", lambda: FakeSb(db))
    rows = [{"voucher_no": "A1", "date": "2026-01-05", "amount": "1050.00", "narration": NARR, "voucher_type": "Sale"},
            {"voucher_no": "", "date": "2026-01-05", "narration": NARR}]
    check = tally_sync.sync_vouchers(rows, "Test Co", commit=False)
    assert check["summary"]["matched"] == 1 and check["summary"]["skipped"] == 1 and "writes" not in db
    done = tally_sync.sync_vouchers(rows, "Test Co", commit=True)
    table, op, payload = db["writes"][0]
    assert table == "tally_vouchers" and op == "upsert" and payload[0]["order_id"] == 101 and payload[0]["status"] == "matched"
    assert all(not k.startswith("_") for k in payload[0]) and done["committed"]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(appmod, "TALLY_API_KEY", "agent-key")
    appmod.app.config["TESTING"] = True
    return appmod.app.test_client()


def test_agent_endpoint_needs_the_key(client, monkeypatch):
    body = {"company": "Test Co", "vouchers": []}
    assert client.post("/api/tally/vouchers", json=body).status_code == 401
    assert client.post("/api/tally/vouchers", json=body, headers={"X-API-Key": "wrong"}).status_code == 401
    seen = {}
    monkeypatch.setattr(tally_sync, "sync_vouchers", lambda rows, company, commit: seen.update(company=company, commit=commit) or {"ok": True})
    assert client.post("/api/tally/vouchers", json=body, headers={"X-API-Key": "agent-key"}).status_code == 200
    assert seen == {"company": "Test Co", "commit": True}
    assert client.post("/api/tally/vouchers", json={"vouchers": []}, headers={"X-API-Key": "agent-key"}).status_code == 400


def test_agent_endpoint_without_a_configured_key_is_closed(client, monkeypatch):
    monkeypatch.setattr(appmod, "TALLY_API_KEY", None)
    assert client.post("/api/tally/vouchers", json={}, headers={"X-API-Key": ""}).status_code == 401


def _login(client, role):
    with client.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})


def test_upload_and_report_are_closed_to_the_sales_side(client):
    data = {"file": (io.BytesIO(EXPORT.encode()), "dayBook.xml"), "company": "Test Co"}
    _login(client, "mumbai_head")
    assert client.post("/api/admin/tally/match-upload", data=data, content_type="multipart/form-data").status_code == 403
    _login(client, "salesperson")
    assert client.get("/api/tally/match-report").status_code == 403
