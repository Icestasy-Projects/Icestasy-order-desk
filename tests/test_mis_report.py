"""The downloadable MIS report (mis_report.py). Invented figures only."""
import io
import os
import sys
from datetime import date, datetime
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import openpyxl  # noqa: E402
import pytest  # noqa: E402

import app as appmod  # noqa: E402
import mis_report as mr  # noqa: E402

appmod.app.config["TESTING"] = True
M = date(2026, 12, 1)
ASOF = date(2026, 12, 14)          # 14 days, two Sundays (6th, 13th) -> 12 working days; Dec has 27


def base(**kw):
    a = dict(
        month=M, as_of=ASOF, updated_at=datetime(2026, 12, 14, 16, 0),
        monthly=[(date(2026, 9, 1), "Mumbai - B2B", 100.0), (date(2026, 10, 1), "Mumbai - B2B", 300.0),
                 (date(2026, 11, 1), "Mumbai - B2B", 200.0), (date(2026, 12, 1), "Mumbai - B2B", 1200.0),
                 (date(2026, 12, 1), "Mumbai - B2C", 50.0), (date(2026, 10, 1), "Mumbai - B2C", 70.0),
                 (date(2026, 12, 1), "Pune - Agent", 999.0), (date(2026, 12, 1), "Bengaluru - B2B", 400.0)],
        daily=[(date(2026, 12, 14), "Mumbai - B2B", 90.0), (date(2026, 12, 13), "Mumbai - B2B", 10.0),
               (date(2026, 12, 14), "Bengaluru - B2B", 20.0)],
        products=[(date(2026, 12, 1), "Mumbai - B2B", "happy_cloud", 300.0), (date(2026, 11, 1), "Mumbai - B2B", "happy_cloud", 500.0),
                  (date(2026, 12, 1), "Mumbai - B2C", "signature", 40.0)],
        pending=[("Test Cafe", 600.0), ("Test Bistro", 90.0), ("Stranger Ltd", 5.0), ("Test Agent", 70.0)],
        party_bu={"test cafe": "Mumbai - B2B", "test bistro": "Mumbai - B2C", "test agent": "Pune - Agent"},
        inputs={"pune_distributor_market_b2b": 10, "pune_distributor_market_b2c": 2, "bengaluru_distributor_market_b2b": 20,
                "bengaluru_distributor_market_b2c": 3, "bengaluru_distributor_bad_debts": 7},
        pkg_misc=25.0, os_daily=[{"day": "2026-12-14", "secondary": 777.0}, {"day": "2026-11-01", "secondary": 1.0}],
        lists={"freezer_scheme": ["Test Cafe", "Nobody"], "cloud_kitchen": ["Test Bistro"],
               "external_names": ["Test Distributor One", "Test Distributor Two", "Test Branches"]},
        client_sales={"test cafe": 123.5}, intercompany_sales=65.0, pending_as_on={"Testville": "2027-01-02"})
    a.update(kw)
    return a


def row(rep, label):
    return next(r for r in rep["rows"] if r["label"] == label)


def test_row_figures_and_projection():
    rep = mr.compute(**base())
    m = row(rep, "Mumbai Clients")
    assert m["mtd"] == 1200 and m["today"] == 90
    assert m["projection"] == pytest.approx(1200 * 27 / 12)
    assert (m["best_month"], m["best_sales"]) == ("Dec-26", 1200)
    assert row(rep, "B2C Customers")["mtd"] == 50
    assert rep["total"]["mtd"] == 1650 and rep["total"]["today"] == 110     # Pune - Agent is not a report row


def test_days_use_three_completed_months_times_1_05():
    rep = mr.compute(**base())
    m = row(rep, "Mumbai Clients")
    assert m["os"] == 600
    assert m["days"] == pytest.approx(600 * 30 / (((100 + 300 + 200) / 3) * 1.05))
    assert row(rep, "B2C Customers")["os"] == 90
    assert rep["total"]["os"] == 690 and rep["total"]["avg3"] == pytest.approx((100 + 300 + 70 + 200) / 3)


def test_primary_secondary_and_external():
    rep = mr.compute(**base())
    p, s = rep["summary"]
    assert p["mtd"] == 1650 + 25 and s["mtd"] == 1650 + 25
    assert p["os"] == 600 + 70 + 0 + 90                 # first seven rows + Pune agent (To IPPL) + Bengaluru agent + B2C
    assert s["os"] == 690 + 10 + 20                     # Total + the two distributors' market B2B
    ext = {e["name"]: e for e in rep["external"]}
    assert ext["Test Distributor One"]["to_ippl"] == 70 and ext["Test Distributor One"]["from_mkt"] == 12
    assert ext["Test Distributor Two"]["from_mkt"] == 23 and ext["Test Distributor Two"]["bad_debts"] == 7
    assert ext["Test Branches"]["to_ippl"] == 65.0


def test_unmatched_and_missing_data_are_said_not_hidden():
    rep = mr.compute(**base())
    assert any("1 Pending Bills parties" in c and "Stranger Ltd ₹5" in c for c in rep["checks"])
    assert any("as on 2027-01-02" in c for c in rep["checks"])
    assert any("Pune - Agent" in c for c in rep["checks"])
    none = mr.compute(**base(pending=[], pkg_misc=0.0))
    assert none["total"]["os"] is None and none["rows"][0]["days"] is None
    assert any("No Pending Bills" in c for c in none["checks"]) and any("packaging" in c.lower() for c in none["checks"])


def test_products_clients_and_trends():
    rep = mr.compute(**base())
    t = next(x for x in rep["products"] if x["label"] == "Total")
    assert t["happy_cloud"] == {"mtd": 300, "best_month": "Nov-26", "best_sales": 500}
    assert next(x for x in rep["products"] if x["label"] == "B2C Customers")["signature"]["mtd"] == 40
    assert rep["freezer"] == [{"name": "Test Cafe", "amount": 123.5}, {"name": "Nobody", "amount": 0.0}]
    assert len(rep["sales_trend"]) == 25 and rep["sales_trend"][-1] == (ASOF, 110.0)
    assert rep["os_trend"] == [(ASOF, 777.0)]


def test_workbook_keeps_exact_amounts_with_indian_whole_rupee_format():
    rep = mr.compute(**base(monthly=[(M, "Mumbai - B2B", 1234567.891)]))
    wb = openpyxl.load_workbook(mr.build_workbook(rep))
    assert wb.sheetnames == ["MIS (1)", "MIS (2)", "Chart data", "Checks"]
    ws = wb["MIS (1)"]
    assert ws["A4"].value == "Mumbai Clients" and ws["B4"].value == 1234567.891          # not rounded
    assert ws["B4"].number_format == mr.INR and "0.0" not in ws["B4"].number_format
    labels = [ws.cell(row=r, column=1).value for r in range(3, 20)]
    assert labels[0] == "Business Unit" and "Total" in labels and "Packaging & Misc Exp" in labels
    assert "Primary Total" in labels and "Secondary Total" in labels
    assert len(ws._charts) == 2
    assert wb["MIS (2)"]["A3"].value == "Freezer Scheme - By Client"


@pytest.mark.parametrize("role,code", [("admin", 200), ("manager", 200), ("accounts", 403), ("mumbai_head", 403), ("salesperson", 403)])
def test_download_roles(monkeypatch, role, code):
    monkeypatch.setattr(mr, "generate", lambda month=None: (io.BytesIO(b"x"), date(2026, 12, 14)))
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    r = c.get("/api/mis-report")
    assert r.status_code == code
    if code == 200:
        assert "MIS-report-2026-12-14.xlsx" in r.headers["Content-Disposition"]


def test_branch_companies_owe_money_is_shown_apart_and_not_in_any_row():
    rep = mr.compute(**base(pending=[("Test Cafe", 600.0), ("Test Branch Co", 900.0)],
                            party_bu={"test cafe": "Mumbai - B2B", "test branch co": "Inter-company"}))
    assert rep["total"]["os"] == 600 and any("branch companies owe ₹900" in c for c in rep["checks"])


def test_b2c_ledger_placed_by_admin_counts_in_the_b2c_row():
    rep = mr.compute(**base(pending=[("Walk In", 44.0)], party_bu={"walk in": "Mumbai - B2C"}))
    assert row(rep, "B2C Customers")["os"] == 44 and rep["checks"][0].startswith("1 Pending") is False


def test_month_argument_is_validated(monkeypatch):
    monkeypatch.setattr(mr, "generate", lambda month=None: (io.BytesIO(b"x"), date(2026, 12, 30)))
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": "admin", "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    assert c.get("/api/mis-report?month=2026-12").status_code == 200
    assert c.get("/api/mis-report?month=soon").status_code == 400


def test_past_month_says_which_snapshot_it_used_and_missing_ones():
    rep = mr.compute(**base(pending_as_on={"Testville": "2026-11-30"}, no_snapshot=["Otherville"]))
    assert any("as on 2026-11-30 (no snapshot was saved in December 2026" in c for c in rep["checks"])
    assert any("No Pending Bills snapshot of Otherville" in c for c in rep["checks"])
    same = mr.compute(**base(pending_as_on={"Testville": "2026-12-31"}))
    assert any(c == "Pending Bills for Testville are as on 2026-12-31." for c in same["checks"])
