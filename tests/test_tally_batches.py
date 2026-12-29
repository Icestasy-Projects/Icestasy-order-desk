"""Daily Tally export batches: nothing is sent twice, old orders stay out, who may do what, the daily job's key."""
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
import mailer  # noqa: E402
import order_engine  # noqa: E402
import tally_batches as tb  # noqa: E402


class Q:
    def __init__(self, db, table):
        self.db, self.t, self.op, self.payload, self.flt, self.opts = db, table, "select", None, [], {}
    def select(self, *a, **k): return self
    def eq(self, c, v): self.flt.append(lambda r: r.get(c) == v); return self
    def in_(self, c, vs): self.flt.append(lambda r: r.get(c) in vs); return self
    def gte(self, c, v): self.flt.append(lambda r: str(r.get(c)) >= str(v)); return self
    def order(self, *a, **k): return self
    def limit(self, *a): return self
    def insert(self, row): self.op, self.payload = "insert", row; return self
    def upsert(self, rows, on_conflict=None, ignore_duplicates=False):
        self.op, self.payload, self.opts = "upsert", rows, {"key": on_conflict, "ignore": ignore_duplicates}; return self
    def update(self, row): self.op, self.payload = "update", row; return self
    def delete(self): self.op = "delete"; return self
    def execute(self):
        class R: data = []
        r, rows = R(), self.db.setdefault(self.t, [])
        match = lambda x: all(f(x) for f in self.flt)
        if self.op == "select":
            r.data = [dict(x) for x in rows if match(x)]
        elif self.op == "insert":
            row = {**self.payload, "id": len(rows) + 1}; rows.append(row); r.data = [dict(row)]
        elif self.op == "upsert":
            key = self.opts["key"]
            for new in self.payload:
                hit = next((x for x in rows if x.get(key) == new.get(key)), None)
                if hit is None:
                    rows.append(dict(new)); r.data.append(dict(new))
                elif not self.opts["ignore"]:
                    hit.update(new); r.data.append(dict(hit))
        elif self.op == "update":
            for x in rows:
                if match(x): x.update(self.payload)
        elif self.op == "delete":
            gone = [x for x in rows if match(x)]
            self.db[self.t] = [x for x in rows if x not in gone]
            if self.t == "tally_export_batches":
                ids = {x["id"] for x in gone}
                for child in ("tally_export_orders", "tally_export_files"):
                    self.db[child] = [x for x in self.db.get(child, []) if x["batch_id"] not in ids]
        return r


class FakeSb:
    def __init__(self, db): self.db = db
    def schema(self, name): return self
    def from_(self, t): return Q(self.db, t)


def _order(oid, created="2026-12-28T07:00:00+00:00", status="approved", source="whatsapp_ai"):
    return {"id": oid, "order_no": f"DEL/26/12/{oid:04d}", "status": status, "created_at": created, "city": "Delhi",
            "client_name": "Test Cafe", "has_lines": True, "source": source, "total_amount": 100}


@pytest.fixture
def world(monkeypatch):
    db = {"company_settings": [{"key": tb.SINCE_KEY, "value": "2026-12-27"}], "tally_export_batches": [],
          "tally_export_orders": [], "tally_export_files": [], "orders": []}
    orders = [_order(1), _order(2), _order(3, created="2026-12-20T07:00:00+00:00"), _order(4, status="draft"),
              _order(5, source="historical_import")]
    monkeypatch.setattr(tb, "_sb", lambda: FakeSb(db))
    monkeypatch.setattr(order_engine, "_sb", lambda: FakeSb(db))
    monkeypatch.setattr(order_engine, "list_dashboard_orders", lambda user_id, role, region="": [dict(o) for o in orders])
    monkeypatch.setattr(tb, "_build_files", lambda claimed, stamp: [("a.xml", b"<x/>", len(claimed))] if claimed else [])
    db["orders"] = [{"id": o["id"], "order_no": o["order_no"], "updated_at": "2026-12-28T08:00:00+00:00"} for o in orders]
    return db, orders


def test_only_new_billable_orders_after_the_start_date_are_waiting(world):
    assert [o["id"] for o in tb.pending_orders(date(2026, 12, 27))] == [1, 2]


def test_a_batch_never_repeats_an_order(world):
    db, _ = world
    first = tb.create_batch(7, "manual")
    assert first["ok"] and first["order_count"] == 2 and first["voucher_count"] == 2
    second = tb.create_batch(None, "auto")
    assert second["ok"] and second["order_count"] == 0
    assert len(db["tally_export_orders"]) == 2 and len(db["tally_export_files"]) == 1


def test_an_order_already_claimed_by_another_run_is_left_out(world):
    db, _ = world
    db["tally_export_orders"].append({"order_id": 1, "batch_id": 99})
    res = tb.create_batch(None, "auto")
    assert res["order_count"] == 1 and {r["order_id"] for r in db["tally_export_orders"]} == {1, 2}


def test_no_batch_until_a_start_date_is_set(world):
    db, _ = world
    db["company_settings"].clear()
    res = tb.create_batch(None, "auto")
    assert not res["ok"] and "start date" in res["error"] and db["tally_export_batches"] == []


def test_a_failed_build_gives_the_orders_back(world, monkeypatch):
    db, _ = world
    def boom(claimed, stamp): raise RuntimeError("x")
    monkeypatch.setattr(tb, "_build_files", boom)
    assert not tb.create_batch(None, "manual")["ok"]
    assert db["tally_export_orders"] == [] and db["tally_export_batches"] == []


def test_an_order_edited_after_export_is_listed(world):
    db, _ = world
    tb.create_batch(None, "manual")
    assert tb.changed_after_export() == []
    db["orders"][0]["updated_at"] = "2026-12-29T09:00:00+00:00"
    assert tb.changed_after_export() == ["DEL/26/12/0001"]


def test_notice_has_counts_and_a_link_but_no_file():
    subject, body = tb.notice_text({"ok": True, "order_count": 3, "by_file": [{"file": "f.xml", "vouchers": 3}]}, "https://app.example", [])
    assert "3 orders" in subject and "https://app.example/orders" in body and "<ENVELOPE" not in body
    assert "nothing new" in tb.notice_text({"ok": True, "order_count": 0, "by_file": []}, "", [])[0]
    assert "needs attention" in tb.notice_text({"ok": False, "error": "x"}, "", [])[0]


def test_mail_is_not_sent_without_settings(monkeypatch):
    for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "TALLY_MAIL_TO"):
        monkeypatch.delenv(k, raising=False)
    assert mailer.send_mail("s", "b") == "not configured"


def _client(role):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c


@pytest.mark.parametrize("role", ["manager", "mumbai_head", "delhi_head", "salesperson"])
def test_only_admin_and_accountant_can_make_a_batch_or_set_the_date(role, monkeypatch):
    appmod.app.config["TESTING"] = True
    c = _client(role)
    assert c.post("/api/tally/batches").status_code == 403
    assert c.post("/api/tally/export-since", json={"since": "2026-12-29"}).status_code == 403


@pytest.mark.parametrize("role,ok", [("admin", True), ("accounts", True), ("manager", True), ("mumbai_head", False), ("salesperson", False)])
def test_who_can_see_and_download_batches(role, ok, monkeypatch):
    appmod.app.config["TESTING"] = True
    monkeypatch.setattr(tb, "overview", lambda: {"ok": True})
    monkeypatch.setattr(tb, "batch_download", lambda i: ("a.xml", b"<x/>", "application/xml"))
    c = _client(role)
    assert (c.get("/api/tally/batches").status_code == 200) is ok
    assert (c.get("/api/tally/batches/1/download").status_code == 200) is ok


def test_the_daily_job_needs_its_secret(monkeypatch):
    appmod.app.config["TESTING"] = True
    c = appmod.app.test_client()
    monkeypatch.setattr(appmod, "CRON_SECRET", None)
    assert c.get("/api/cron/tally-batch", headers={"Authorization": "Bearer "}).status_code == 401
    monkeypatch.setattr(appmod, "CRON_SECRET", "s3cret")
    assert c.get("/api/cron/tally-batch").status_code == 401
    assert c.get("/api/cron/tally-batch", headers={"Authorization": "Bearer wrong"}).status_code == 401
    monkeypatch.setattr(tb, "create_batch", lambda by, trigger: {"ok": True, "batch_id": None, "order_count": 0, "by_file": []})
    monkeypatch.setattr(tb, "changed_after_export", lambda: [])
    monkeypatch.setattr(mailer, "send_mail", lambda s, b: "not configured")
    r = c.get("/api/cron/tally-batch", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 200 and r.get_json()["mail"] == "not configured"
