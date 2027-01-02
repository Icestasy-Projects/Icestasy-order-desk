"""MIS report data (mis_data.py): history, typed figures, lists, pending bills. Invented data only."""
import os
import sys
from datetime import date
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import app as appmod  # noqa: E402
import mis_data as md  # noqa: E402

appmod.app.config["TESTING"] = True

GOOD = {"os_daily": [{"day": "2026-12-01", "primary": 1000.5, "secondary": 1200, "days": {"mumbai": 40, "total": 41}},
                     {"day": "2026-12-02", "primary": 900, "secondary": None, "days": None}],
        "pkg_misc": [{"month": "2026-12-15", "pkg": 3300, "misc": 0}],
        "inputs": {"pune_distributor_market_b2b": 10, "not_a_key": 5},
        "lists": {"freezer_scheme": ["Test Cafe A", " Test Cafe B "], "cloud_kitchen": []}}


class Rec:
    def __init__(self): self.calls = []
    def schema(self, _): return self
    def from_(self, t): self.t = t; return self
    def upsert(self, rows, on_conflict=None): self.calls.append(("upsert", self.t, len(rows))); return self
    def insert(self, rows): self.calls.append(("insert", self.t, len(rows))); return self
    def delete(self): self.calls.append(("delete", self.t)); return self
    def select(self, *_): self.calls.append(("select", self.t)); return self
    def eq(self, *_): return self
    def gt(self, *_): return self
    def gte(self, *_): return self
    def lt(self, *_): return self
    def limit(self, *_): return self
    data = []
    def execute(self): return self


@pytest.fixture
def rec(monkeypatch):
    r = Rec()
    monkeypatch.setattr(md.oe, "_sb", lambda: r)
    return r


def test_parse_cleans_and_keeps_only_known_inputs():
    p = md.parse(GOOD)
    assert [d["day"] for d in p["daily"]] == ["2026-12-01", "2026-12-02"] and p["daily"][0]["days"]["total"] == 41.0
    assert p["pkg_misc"][0]["month"] == "2026-12-01"           # any day in a month becomes the 1st
    assert p["inputs"] == {"pune_distributor_market_b2b": 10.0}
    assert p["lists"] == {"freezer_scheme": ["Test Cafe A", "Test Cafe B"], "cloud_kitchen": []}


@pytest.mark.parametrize("bad", [None, [], {}, {"os_daily": [{"day": "soon"}]}, {"os_daily": [{"day": "2026-01-01", "primary": "x"}]},
                                 {"lists": {"freezer_scheme": "Test Cafe"}}, {"inputs": {"pune_distributor_market_b2b": ""}}])
def test_bad_files_are_refused(bad):
    with pytest.raises(md.MisDataError):
        md.parse(bad)


def test_import_replaces_lists_as_a_whole_and_upserts_the_rest(rec):
    out = md.import_data(GOOD)
    assert out == {"days": 2, "months": 1, "inputs": 1, "list_clients": 2}
    assert ("delete", "mis_client_lists") in rec.calls and ("insert", "mis_client_lists", 2) in rec.calls
    assert ("upsert", "mis_outstanding_daily", 2) in rec.calls


def test_pending_bills_replace_only_that_company(rec):
    out = md.save_pending("Bengaluru", [{"party": "Test Cafe", "ref_no": "BU12/26-27/1", "date": date(2026, 12, 2), "pending": 90.0}], date(2026, 12, 30))
    assert out == {"bills": 1, "company": "Bengaluru"}
    assert ("delete", "pending_bills") in rec.calls and rec.calls[-1] == ("insert", "pending_bills", 1)


def _post(role, url, body=None):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c.post(url, json=body or {})


@pytest.mark.parametrize("role", ["manager", "accounts", "mumbai_head", "salesperson"])
def test_only_an_admin_can_import(rec, role):
    assert _post(role, "/api/admin/mis-data/import", GOOD).status_code == 403
    assert rec.calls == []


def test_admin_import_route(rec):
    assert _post("admin", "/api/admin/mis-data/import", GOOD).get_json()["days"] == 2
    bad = _post("admin", "/api/admin/mis-data/import", {"os_daily": [{"day": "soon"}]})
    assert bad.status_code == 400 and "not a date" in bad.get_json()["error"]


def test_set_party_unit_validates_and_clears(rec):
    assert md.set_party_unit(" Walk  In ", "Mumbai - B2C") == {"party": "Walk In", "business_unit": "Mumbai - B2C"}
    assert rec.calls[0][:2] == ("upsert", "mis_party_units")
    with pytest.raises(md.MisDataError):
        md.set_party_unit("Walk In", "Nowhere - Big")
    with pytest.raises(md.MisDataError):
        md.set_party_unit("  ", "Mumbai - B2C")
    assert md.set_party_unit("Walk In", "")["business_unit"] is None and ("delete", "mis_party_units") in rec.calls


def test_unmatched_parties_route_is_admin_only(monkeypatch):
    monkeypatch.setattr(md, "unmatched_parties", lambda limit=60: {"total": 5.0, "count": 1, "parties": [], "choices": md.UNIT_CHOICES})
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": "manager", "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    assert c.get("/api/admin/mis-data/unmatched").status_code == 403
    with c.session_transaction() as s:
        s["role"] = "admin"
    assert c.get("/api/admin/mis-data/unmatched").get_json()["count"] == 1


def test_a_later_snapshot_of_the_same_month_is_kept(rec):
    rec.data = [{"id": 1}]
    out = md.save_pending("Testville", [{"party": "Test Cafe", "ref_no": "T1", "date": date(2026, 12, 2), "pending": 90.0}], date(2026, 12, 20))
    assert out["bills"] == 0 and "later snapshot" in out["skipped"]
    assert ("delete", "pending_bills") not in rec.calls and not any(c[0] == "insert" for c in rec.calls)
