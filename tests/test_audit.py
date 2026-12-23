import os
import sys
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as appmod  # noqa: E402
import audit  # noqa: E402


class FakeSB:
    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    def schema(self, name):
        assert name == "public"
        return self

    def table(self, name):
        assert name == "audit_log"
        return self

    def insert(self, row):
        if self.fail:
            raise RuntimeError("db down")
        self.rows.append(row)
        return self

    def execute(self):
        return self


def _calls(monkeypatch):
    calls = []
    monkeypatch.setattr(appmod, "log_audit", lambda action, **kw: calls.append((action, kw)))
    return calls


def test_log_audit_writes_one_row(monkeypatch):
    import order_engine
    fake = FakeSB()
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    audit.log_audit("api_request", actor_auth_id="u1", actor_role="admin", entity="/api/x",
                    detail={"method": "POST"}, ip="1.2.3.4")
    assert fake.rows == [{"app": "order_desk", "action": "api_request", "actor_auth_id": "u1",
                          "actor_role": "admin", "entity": "/api/x", "entity_id": None,
                          "detail": {"method": "POST"}, "ip": "1.2.3.4"}]


def test_log_audit_never_raises(monkeypatch):
    import order_engine
    monkeypatch.setattr(order_engine, "_sb", lambda: FakeSB(fail=True))
    audit.log_audit("api_request", entity="/api/x")  # must not raise


def test_client_ip_prefers_first_forwarded_address():
    assert audit.client_ip({"X-Forwarded-For": "9.9.9.9, 10.0.0.1"}, "127.0.0.1") == "9.9.9.9"
    assert audit.client_ip({}, "127.0.0.1") == "127.0.0.1"


def test_state_changing_request_is_logged_without_body(monkeypatch):
    calls = _calls(monkeypatch)
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = 7
        s["role"] = "admin"
        s["auth_user_id"] = "auth-7"
        s["login_at"] = __import__("time").time()
        s["revalidated_at"] = __import__("time").time()
    c.post("/api/does-not-exist", json={"password": "secret-value"})
    acts = [(a, kw) for a, kw in calls if a == "api_request"]
    assert len(acts) == 1
    kw = acts[0][1]
    assert kw["entity"] == "/api/does-not-exist"
    assert kw["detail"]["method"] == "POST"
    assert kw["actor_auth_id"] == "auth-7" and kw["actor_role"] == "admin"
    assert "secret-value" not in repr(calls)


def test_get_requests_are_not_logged(monkeypatch):
    calls = _calls(monkeypatch)
    appmod.app.test_client().get("/healthz")
    assert calls == []


def test_failed_login_is_logged_with_email_not_password(monkeypatch):
    calls = _calls(monkeypatch)

    class Boom:
        class auth:
            @staticmethod
            def sign_in_with_password(_):
                raise RuntimeError("bad credentials")
    monkeypatch.setattr(appmod, "_auth_client", lambda: Boom)
    r = appmod.app.test_client().post("/login", data={"email": "Someone@Example.com", "password": "hunter2"})
    assert r.status_code == 302
    failed = [kw for a, kw in calls if a == "login_failed"]
    assert len(failed) == 1 and failed[0]["detail"] == {"email": "someone@example.com"}
    assert "hunter2" not in repr(calls)
    assert not [a for a, _ in calls if a == "api_request"]  # login is logged by its own event
