"""Cleaning raw Tally reports (tally_reports.py). Invented data only."""
import io
import os
import sys
from datetime import datetime
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import openpyxl  # noqa: E402
import pytest  # noqa: E402

import sales_history as sh  # noqa: E402
import tally_reports as tr  # noqa: E402

HEAD = ["Date", "Particulars", "Consignee", "Consignee Address", "Voucher Type", "Voucher No.", "Voucher Ref. No.",
        "Quantity", "Alt. Units", "Rate", "Value", "Gross Total", "GST SALES"]
D = datetime(2026, 12, 3)


def book(title, vouchers, total, period="1-Dec-26 to 31-Dec-26"):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Test Company Private Limited - Testville"])
    ws.append(["Some address"])
    ws.append([title])
    ws.append([period])
    ws.append(HEAD)
    for v in vouchers:
        ws.append([v["date"], v["party"], v.get("cons", v["party"]), "addr", v.get("type", "GST SALES"), v["no"], v["no"],
                   v.get("qty"), None, None, v.get("value"), v.get("gross"), v.get("value")])
        for it, q, rate, val in v.get("lines", []):
            ws.append([None, it, "", "", "", "", "", q, None, rate, val])
    ws.append([None, "Grand Total", "", "", "", "", "", 0, None, None, total, None, total])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


SALES = [
    {"date": D, "party": "Test Cafe - North", "no": "T/1", "qty": 3, "value": 1000.0, "gross": 1050,
     "lines": [("Vanilla - Bulk", 2, 400, 800.0), ("Mango  -  Bulk", 1, 200, 200.0)]},
    {"date": D, "party": "Unknown Dhaba", "no": "T/2", "qty": 1, "value": 500.0, "gross": 525, "lines": [("Mango - Bulk", 1, 500, 500.0)]},
    {"date": D, "party": "Cancelled", "no": "T/3"},
    {"date": D, "party": "Test Hotel Pvt Ltd", "no": "T/4", "qty": 1, "value": 100.0, "gross": 105, "lines": [("Vanilla - 12 Square", 1, 100, 100.0)]},
]
CLIENTS = [{"id": 1, "business_name": "test cafe - north", "business_unit": "Testville - B2B"},
           {"id": 2, "business_name": "Test Hotel Pvt Ltd", "business_unit": "Testville - B2B"}]


def sales_report(vouchers=SALES, total=1600.0):
    return tr.read_report(book("Sales Register", vouchers, total), "s.xlsx")


def test_reads_vouchers_and_items():
    r = sales_report()
    assert r["kind"] == "sales" and r["start"].isoformat() == "2026-12-01" and r["end"].isoformat() == "2026-12-31"
    assert len(r["vouchers"]) == 4 and len(r["vouchers"][0]["lines"]) == 2
    assert r["grand_total"]["value"] == 1600.0


def test_cleaning_matches_client_splits_item_and_ties_out():
    r = sales_report()
    out = tr.sales_history_rows(r, CLIENTS, first_id=10)
    inv = [x for x in out["rows"] if x[0] == "i"]
    assert [i[1] for i in inv] == [10, 11, 12]          # the cancelled voucher is dropped
    assert inv[0][3] == "Testville - B2B" and inv[1][3] is None
    assert inv[0][8] == "Test Company"                    # who billed, tidied
    lines = [x for x in out["rows"] if x[0] == "l" and x[1] == 10]
    assert [(l[2], l[3]) for l in lines] == [("Vanilla", "4L Bulk"), ("Mango", "4L Bulk")]
    assert out["summary"]["cancelled"] == 1 and out["summary"]["tie_out"]["matches"]
    assert [u["name"] for u in out["unmatched"]] == ["Unknown Dhaba"]
    sh.parse_rows(out["rows"])                              # the importer accepts exactly this


def test_wrong_grand_total_is_flagged():
    out = tr.sales_history_rows(sales_report(total=9999.0), CLIENTS)
    assert not out["summary"]["tie_out"]["matches"]


def test_outlet_and_rep_come_from_past_sales_unless_ambiguous():
    hist = [{"billing_party": "Test Hotel Pvt Ltd", "client_name": "Test Hotel - East", "rep": "Test Rep", "invoice_date": "2026-11-01"},
            {"billing_party": "Test Cafe - North", "client_name": "Test Cafe A", "rep": "Test Rep", "invoice_date": "2026-11-01"},
            {"billing_party": "Test Cafe - North", "client_name": "Test Cafe B", "rep": "Test Rep", "invoice_date": "2026-10-01"}]
    out = tr.sales_history_rows(sales_report(), CLIENTS, tr.outlet_lookup(hist))
    inv = {x[4]: x for x in out["rows"] if x[0] == "i"}
    assert inv["T/4"][6] == "Test Hotel - East" and inv["T/4"][7] == "Test Rep"
    assert inv["T/1"][6] == "Test Cafe - North"            # two outlets under one party: not guessed
    assert [s["name"] for s in out["several"]] == ["Test Cafe - North"]


def test_credit_notes_are_negative_and_flagged():
    cn = [{"date": D, "party": "Test Cafe - North", "no": "CN/1", "type": "Credit Note", "qty": 1, "value": 400.0, "gross": 420,
           "lines": [("Vanilla - Bulk", 1, 400, 400.0)]}]
    r = tr.read_report(book("Credit Note Register", cn, 400.0), "c.xlsx")
    out = tr.sales_history_rows(r, CLIENTS)
    i = out["rows"][0]
    assert r["kind"] == "credit" and i[9] == 1 and i[11] == -400.0 and out["rows"][1][6] == -400.0
    assert out["summary"]["tie_out"]["matches"]


def test_pending_bills_match_clients_by_name():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Group :", "Sundry Debtors", None, "1-Apr-26 to 30-Dec-26"])
    ws.append(["Details of:", "Pending Bills"])
    ws.append([""])
    ws.append(["Date", "Ref. No.", "Party's Name", "Opening", "Pending", "Due on", "Overdue"])
    ws.append(["", "", "", "Amount", "Amount", "", "by days"])
    ws.append([None, "", "Test Cafe - North", None, None, None, ""])
    ws.append([D, "BU12/26-27/1", "", 900, 900, D, "3"])
    ws.append([D, "BU12/26-27/9", "", "100.00 Dr", "100.00 Dr", D, "3"])
    ws.append([D, "BU12/26-27/10", "", "25.00 Cr", "25.00 Cr", D, "3"])
    ws.append([None, "", "", 1000, 975, None, ""])
    ws.append([None, "", "Nobody Ltd", None, None, None, ""])
    ws.append([D, "BU12/26-27/7", "", 50, 50, D, "1"])
    buf = io.BytesIO()
    wb.save(buf)
    r = tr.read_report(buf.getvalue())
    assert r["kind"] == "pending" and [(p["name"], p["pending"]) for p in r["parties"]] == [("Test Cafe - North", 975.0), ("Nobody Ltd", 50.0)]
    assert r["company"] == "Bengaluru" and len(r["bills"]) == 4 and r["bills"][2]["pending"] == -25.0
    res = tr.opening_rows(r, CLIENTS)
    assert res["rows"] == [{"client_id": 1, "name": "test cafe - north", "balance": 975.0, "side": "Dr"}]
    assert res["unmatched"][0]["name"] == "Nobody Ltd" and res["as_on_suggested"] == "2026-12-31"


def test_bad_files_are_refused_clearly():
    with pytest.raises(tr.ReportError):
        tr.read_report(b"not a spreadsheet")
    wb = openpyxl.Workbook()
    wb.active.append(["hello"])
    buf = io.BytesIO()
    wb.save(buf)
    with pytest.raises(tr.ReportError):
        tr.read_report(buf.getvalue())
    with pytest.raises(tr.ReportError):
        tr.read_report(b"x" * (tr.MAX_BYTES + 1))


def test_company_label():
    assert tr.company_label("Test Foods Private Limited - Testville") == "Test Foods"
    assert tr.company_label("Sample Treats Pvt Ltd") == "Sample Treats"


def test_flavour_spelling_follows_the_flavour_list():
    r = tr.read_report(book("Sales Register", [
        {"date": D, "party": "Test Cafe - North", "no": "T/1", "qty": 2, "value": 300.0, "gross": 315,
         "lines": [("Crumble and Dough - Bulk", 1, 100, 100.0), ("Chocolate (Frozen Dessert) - Bulk", 1, 100, 100.0), ("Mystery - Bulk", 1, 100, 100.0)]}], 300.0))
    out = tr.sales_history_rows(r, CLIENTS, flavours=["Crumble & Dough", "Chocolate (FD)"])
    assert [x[2] for x in out["rows"] if x[0] == "l"] == ["Crumble & Dough", "Chocolate (FD)", "Mystery"]
    assert [o["name"] for o in out["odd_items"]] == ["Mystery"]


# ── route ──────────────────────────────────────────────────────────
class _Q:
    def __init__(self, data): self._d = data
    def __getattr__(self, name):
        return lambda *a, **k: self
    def execute(self):
        class R: pass
        r = R(); r.data = self._d; r.count = len(self._d); return r


class _FakeDB:
    def schema(self, _): return self
    def from_(self, t):
        return _Q({"clients": CLIENTS, "flavours": [{"name": "Vanilla"}, {"name": "Mango"}], "history_invoices": []}.get(t, []))


def _upload(role, data, commit=False):
    import app as appmod
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    form = {"file": (io.BytesIO(data), "s.xlsx")}
    if commit:
        form["commit"] = "1"
    return c.post("/api/admin/tally-report", data=form, content_type="multipart/form-data")


@pytest.fixture
def db(monkeypatch):
    import order_engine as oe
    loaded = []
    monkeypatch.setattr(oe, "_sb", lambda: _FakeDB())
    monkeypatch.setattr(oe, "_fetch_all_pages", lambda build: build(0, 999).execute().data)
    monkeypatch.setattr(sh, "next_id", lambda: 500)
    monkeypatch.setattr(sh, "replace_period", lambda rows, a, b: loaded.append((rows, a, b)) or {"invoices": 3, "lines": 4, "replaced": 1})
    return loaded


@pytest.mark.parametrize("role", ["manager", "accounts", "mumbai_head", "salesperson"])
def test_only_an_admin_can_clean_a_report(db, role):
    assert _upload(role, book("Sales Register", SALES, 1600.0)).status_code == 403


def test_check_saves_nothing_and_load_needs_a_matching_total(db):
    r = _upload("admin", book("Sales Register", SALES, 1600.0))
    d = r.get_json()
    assert r.status_code == 200 and d["ok"] and not d["committed"] and d["summary"]["vouchers"] == 3 and db == []
    assert [u["name"] for u in d["unmatched"]] == ["Unknown Dhaba"]
    bad = _upload("admin", book("Sales Register", SALES, 9.0), commit=True)
    assert bad.status_code == 409 and db == []
    ok = _upload("admin", book("Sales Register", SALES, 1600.0), commit=True).get_json()
    assert ok["committed"] and ok["load"]["replaced"] == 1 and db[0][0][0][1] == 500 and db[0][1:] == ("2026-12-01", "2026-12-31")


def test_a_wrong_file_gets_a_plain_message(db):
    r = _upload("admin", b"nope")
    assert r.status_code == 400 and "Excel" in r.get_json()["error"]


class _RecSB:
    def __init__(self, old_ids): self.calls, self.old = [], old_ids
    def schema(self, _): return self
    def from_(self, t): self.t = t; return self
    def select(self, *_): return self
    def in_(self, col, vals): self.calls.append(("in", self.t, col)); return self
    def gte(self, *_): return self
    def lte(self, *_): return self
    def insert(self, rows): self.calls.append(("insert", self.t, len(rows))); return self
    def delete(self): self.calls.append(("delete", self.t)); return self
    def execute(self):
        class R: pass
        r = R(); r.data = [{"id": i} for i in self.old] if ("in", "history_invoices", "invoice_no") == self.calls[-1] else []
        return r


def test_loading_replaces_the_same_invoice_numbers_inside_the_report_dates(monkeypatch):
    rec = _RecSB([7, 8])
    monkeypatch.setattr(sh.oe, "_sb", lambda: rec)
    rows = tr.sales_history_rows(sales_report(), CLIENTS, first_id=100)["rows"]
    out = sh.replace_period(rows, "2026-12-01", "2026-12-31")
    assert out == {"invoices": 3, "lines": 4, "replaced": 2}
    kinds = [c[:2] for c in rec.calls]
    assert kinds.index(("delete", "history_invoices")) < kinds.index(("insert", "history_invoices"))
    with pytest.raises(sh.HistoryError):
        sh.replace_period(rows, "2026-12-10", "2026-12-31")     # vouchers dated outside the report's own period


def test_pending_file_is_saved_per_company_on_commit(monkeypatch):
    import mis_data
    saved = []
    monkeypatch.setattr(mis_data, "save_pending", lambda company, bills, as_on: saved.append((company, len(bills), as_on)) or {"bills": len(bills), "company": company})
    monkeypatch.setattr("order_engine._sb", lambda: _FakeDB())
    monkeypatch.setattr("order_engine._fetch_all_pages", lambda build: build(0, 999).execute().data)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Group :", "Sundry Debtors", None, "1-Apr-26 to 30-Dec-26"])
    ws.append(["Details of:", "Pending Bills"])
    ws.append([""])
    ws.append(["Date", "Ref. No.", "Party's Name", "Opening", "Pending", "Due on", "Overdue"])
    ws.append(["", "", "", "Amount", "Amount", "", "by days"])
    ws.append([None, "", "Test Cafe - North", None, None, None, ""])
    ws.append([D, "DEL12/26-27/5", "", 900, 900, D, "3"])
    buf = io.BytesIO()
    wb.save(buf)
    d = _upload("admin", buf.getvalue(), commit=True).get_json()
    assert d["committed"] and d["company"] == "Delhi" and saved == [("Delhi", 1, datetime(2026, 12, 30).date())]


def _pending_file(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Group :", "Sundry Debtors", None, "1-Apr-26 to 24-Mar-27"])
    ws.append(["Details of:", "Pending Bills"])
    ws.append([""])
    ws.append(["Date", "Ref. No.", "Party's Name", "Opening", "Pending", "Due on", "Overdue"])
    ws.append(["", "", "", "Amount", "Amount", "", "by days"])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return tr.read_report(buf.getvalue())


def test_party_total_wins_over_listed_bills_and_grand_total_is_checked():
    r = _pending_file([
        [None, "", "Test Cafe - North", None, None, None, ""],
        [D, "MU12/26-27/1", "", 500, 500, D, "3"],
        [D, "IP12/26-27/2", "", 300, 300, D, "3"],
        [None, "", "", 800, 700, None, ""],                      # 100 was paid on account and is not listed
        [None, "", "Test Bistro", None, None, None, ""],
        [D, "MU12/26-27/3", "", 200, 200, D, "3"],
        [None, "", "", 200, 200, None, ""],
        [None, "", "", 1000, 900, "", ""],                       # the report's Grand Total
    ])
    assert [(p["name"], p["pending"]) for p in r["parties"]] == [("Test Cafe - North", 700.0), ("Test Bistro", 200.0)]
    assert sum(b["pending"] for b in r["bills"]) == 900.0 and r["bills"][-1]["ref_no"] == "On account"
    assert r["company"] == "Maharashtra" and r["tie_out"] == {"report": 900.0, "cleaned": 900.0, "ok": True}
    bad = _pending_file([[None, "", "Test Cafe - North", None, None, None, ""], [D, "DEL12/26-27/1", "", 5, 5, D, "1"],
                         [None, "", "", 5, 5, None, ""], [None, "", "", 9, 9, "", ""]])
    assert bad["tie_out"]["ok"] is False and bad["company"] == "Delhi"


def test_flavour_short_names_bulk_typo_and_frozen_dessert_spelling():
    assert tr.split_item("Test Mango -Bulk") == ("Test Mango", "4L Bulk")
    assert tr.split_item("Test-Chip Mango - Bulk") == ("Test-Chip Mango", "4L Bulk")
    rep = {"kind": "sales", "company": "Test Foods", "start": D.date(), "end": D.date(), "grand_total": None, "filename": "x",
           "vouchers": [{"date": D.date(), "party": "Test Cafe - North", "consignee": "", "type": "Sales", "no": "T1", "ref": "", "qty": 3, "value": 30.0,
                         "gross": 31.0, "lines": [{"item": "Test Mango - Bulk", "qty": 1, "value": 10.0}, {"item": "Test Fudge (Frozen Dessert) - Bulk", "qty": 1, "value": 10.0},
                                                   {"item": "Mystery Flavour - Bulk", "qty": 1, "value": 10.0}]}]}
    res = tr.sales_history_rows(rep, CLIENTS, {}, 1, ["Test Mango (Guava/Peru)"])
    flavours = [r[2] for r in res["rows"] if r[0] == "l"]
    assert flavours == ["Test Mango", "Test Fudge (FD)", "Mystery Flavour"]
    assert [o["name"] for o in res["odd_items"]] == ["Mystery Flavour"]
