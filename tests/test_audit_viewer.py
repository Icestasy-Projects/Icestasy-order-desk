"""The Activity page: plain sentences for log rows, admin only, and nothing sensitive shown."""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import app as appmod  # noqa: E402
import audit_viewer as av  # noqa: E402


def row(**kw):
    return {"action": "api_request", "entity": "", "entity_id": None, "detail": {}, **kw}


def test_app_actions_read_as_sentences():
    r = av.describe(row(entity="/api/dashboard/orders/42/approve", detail={"method": "POST", "status": 200}))
    assert r["title"] == "Approved order #42" and r["detail"] == "" and r["kind"] == "action"
    assert av.describe(row(entity="/api/admin/orders/7", detail={"method": "PUT", "status": 200}))["title"] == "Edited order #7"
    assert av.describe(row(entity="/api/team/3", detail={"method": "DELETE", "status": 200}))["title"] == "Deactivated team member #3"
    assert av.describe(row(entity="/api/team/3", detail={"method": "PATCH", "status": 200}))["title"] == "Changed team member #3"


def test_a_refused_action_says_so_and_unknown_paths_stay_readable():
    r = av.describe(row(entity="/api/credit-notes/5/cancel", detail={"method": "POST", "status": 403}))
    assert r["title"] == "Cancelled credit note #5" and "refused (403)" in r["detail"]
    assert av.describe(row(entity="/api/something/new", detail={"method": "POST", "status": 200}))["title"] == "POST /api/something/new"


def test_database_changes_show_before_and_after():
    r = av.describe({"action": "update", "entity": "sales.clients", "entity_id": "9", "detail": {"changes": {"gstin": {"from": None, "to": "TESTGSTIN"}}}})
    assert r["title"] == "Changed a client #9" and r["detail"] == "gstin: — → TESTGSTIN" and r["kind"] == "change"


def test_secret_looking_fields_are_never_shown():
    r = av.describe({"action": "update", "entity": "sales.users", "entity_id": "1",
                     "detail": {"changes": {"password_hash": {"from": "aaa", "to": "bbb"}, "role": {"from": "a", "to": "b"}}}})
    assert "aaa" not in r["detail"] and "bbb" not in r["detail"] and "password_hash changed" in r["detail"]


def test_logins_and_account_events():
    assert av.describe(row(action="login_failed", detail={"email": "a@test.example"}))["detail"] == "a@test.example"
    assert av.describe(row(action="password_changed", entity="auth.users"))["kind"] == "people"
    assert av.describe(row(action="login"))["kind"] == "login"


def test_search_text_cannot_alter_the_filter():
    assert av._safe("1234),action.eq.x") == "1234action.eq.x"[:60].replace("(", "")
    assert "," not in av._safe("a,b") and "(" not in av._safe("a(b")


class Chain:
    def __init__(self, rows, log):
        self.rows, self.log = rows, log
    def __getattr__(self, name):
        if name == "not_":
            return self
        def call(*a, **k):
            self.log.append((name, a))
            return self
        return call
    def execute(self):
        return SimpleNamespace(data=self.rows, count=len(self.rows))


def test_list_audit_names_the_actor_and_filters(monkeypatch):
    log = []
    rows = [{"id": 1, "at": "2026-12-28T10:00:00+00:00", "app": "order_desk", "action": "api_request", "actor_auth_id": "u1",
             "actor_role": "admin", "entity": "/api/orders/5/cancel", "entity_id": None, "detail": {"method": "POST", "status": 200}, "ip": "1.2.3.4"}]
    users = [{"auth_user_id": "u1", "full_name": "Test Admin", "role": "admin"}]

    class SB:
        def schema(self, name): return self
        def table(self, name): return Chain(rows, log)
        def from_(self, name): return Chain(users, log)
    import order_engine
    monkeypatch.setattr(order_engine, "_sb", lambda: SB())
    out = av.list_audit(kind="activity", from_date="2026-12-01", to_date="2026-12-29", q="cancel", page=2)
    assert out["rows"][0]["title"] == "Cancelled order #5" and out["rows"][0]["who"] == "Test Admin" and out["page"] == 2
    names = [n for n, _ in log]
    assert "gte" in names and "lt" in names and "or_" in names and "in_" in names and ("range", (50, 99)) in log


def _client(role):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c


@pytest.mark.parametrize("role,ok", [("admin", True), ("accounts", False), ("manager", False), ("mumbai_head", False), ("salesperson", False)])
def test_only_the_admin_reads_the_log(role, ok, monkeypatch):
    monkeypatch.setattr(av, "list_audit", lambda **kw: {"ok": True, "rows": [], "total": 0, "page": 1, "page_size": 50})
    assert (_client(role).get("/api/admin/audit-log").status_code == 200) is ok


@pytest.mark.parametrize("role,ok", [("admin", True), ("accounts", False), ("manager", False), ("mumbai_head", False)])
def test_activity_tab_is_admin_only(role, ok):
    page = _client(role).get("/activity").data.decode()
    assert ('id="page-tab-activity"' in page) is ok and ('id="page-activity"' in page) is ok


def test_names_replace_ids_on_the_page(monkeypatch):
    class SB:
        def schema(self, n): return self
        def from_(self, t):
            data = {"clients": [{"id": 9, "business_name": "Test Cafe"}], "users": [{"auth_user_id": "u9", "full_name": "Test Person", "id": 3}]}[t]
            return Chain(data, [])
    rows = [{"entity": "sales.clients", "entity_id": "9"}, {"entity": "auth.users", "entity_id": "u9"}]
    names = av._names(SB(), rows)
    assert names[("sales.clients", "9")] == "Test Cafe" and names[("auth.users", "u9")] == "Test Person"
