"""Saving Tally opening balances: who may, what a check does, what a save does."""
import os
import sys
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import app as appmod  # noqa: E402
import payments_ledger as pl  # noqa: E402


class Q:
    """Just enough of the Supabase query builder: records writes, answers reads from fixed rows."""
    def __init__(self, db, table):
        self.db, self.table, self.op, self.payload, self.filters = db, table, "select", None, {}

    def select(self, *a, **k): return self
    def eq(self, col, val): self.filters[col] = val; return self
    def neq(self, *a): return self
    def lt(self, *a): return self
    def in_(self, *a): return self
    def order(self, *a, **k): return self
    def limit(self, *a): return self
    def range(self, a, b): self.lo = a; return self
    def update(self, row): self.op, self.payload = "update", row; return self
    def upsert(self, row, **k): self.op, self.payload = "upsert", row; return self

    def execute(self):
        class R: data, count = [], 0
        r = R()
        if self.op == "select":
            if self.table == "clients":
                r.data = self.db["clients"] if getattr(self, "lo", 0) == 0 else []
            elif self.table == "orders":
                r.count = self.db["early_orders"]
        else:
            self.db["writes"].append((self.table, self.op, self.payload, dict(self.filters)))
        return r


class FakeSB:
    def __init__(self, db): self.db = db
    def schema(self, _): return self
    def from_(self, table): return Q(self.db, table)


@pytest.fixture
def db(monkeypatch):
    d = {"clients": [{"id": 1, "business_name": "Alpha", "opening_balance": 0},
                     {"id": 2, "business_name": "Beta", "opening_balance": 500}],
         "early_orders": 3, "writes": []}
    monkeypatch.setattr(pl, "_sb", lambda: FakeSB(d))
    return d


ROWS = [{"name": "Alpha", "balance": "1,000 Dr"}, {"name": "Missing", "balance": "5"}]


def test_a_check_changes_nothing_and_reports_early_invoices(db):
    r = pl.apply_opening_balances(ROWS, "2026-12-20")
    assert r["committed"] is False and db["writes"] == []
    assert r["changes"] == [{"id": 1, "name": "Alpha", "old": 0.0, "new": 1000.0}]
    assert r["not_found"] == ["Missing"] and r["invoices_before_as_on"] == 3
    assert r["total_after"] == 1500.0 and r["not_listed_with_balance"][0]["id"] == 2


def test_a_save_updates_changed_clients_and_sets_the_go_live_day(db):
    r = pl.apply_opening_balances(ROWS, "2026-12-20", commit=True)
    assert r["committed"] is True and r["failed"] == []
    assert ("clients", "update", {"opening_balance": "1000.00"}, {"id": 1}) in db["writes"]
    assert ("company_settings", "upsert", {"key": "ledger_as_on", "value": "2026-12-20"}, {}) in db["writes"]
    assert len(db["writes"]) == 2


def test_the_go_live_day_is_required_and_cannot_be_in_the_future(db):
    for bad in (None, "", "2999-01-01", "not a date"):
        with pytest.raises(ValueError):
            pl.apply_opening_balances(ROWS, bad)


def _client(role):
    appmod.app.config["TESTING"] = True
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "login_at": 9e12, "revalidated_at": 9e12, "user_email": "t@example.com"})
    return c


@pytest.mark.parametrize("role", ["salesperson", "accounts", "mumbai_head", "manager"])
def test_only_an_admin_can_read_or_set_opening_balances(role):
    c = _client(role)
    assert c.get("/api/payments/opening-balances").status_code == 403
    assert c.post("/api/payments/opening-balances", json={"rows": ROWS, "as_on": "2026-12-20"}).status_code == 403


def test_the_route_rejects_a_missing_or_malformed_list():
    c = _client("admin")
    for body in ({}, {"rows": []}, {"rows": "x"}, {"rows": [1, 2]}):
        assert c.post("/api/payments/opening-balances", json=body).status_code == 400


def test_the_route_checks_then_saves(db):
    c = _client("admin")
    body = {"rows": ROWS, "as_on": "2026-12-20"}
    r = c.post("/api/payments/opening-balances", json=body).get_json()
    assert r["ok"] and not r["committed"] and db["writes"] == []
    r = c.post("/api/payments/opening-balances", json={**body, "commit": True}).get_json()
    assert r["ok"] and r["committed"] and len(db["writes"]) == 2


def test_a_bad_date_comes_back_as_a_readable_error(db):
    r = _client("admin").post("/api/payments/opening-balances", json={"rows": ROWS, "as_on": "2999-01-01"})
    assert r.status_code == 409 and "future" in r.get_json()["error"]
