"""Tally agent heartbeat: what is stored, how long silence is shown, who sees it, and the agent's side. Invented data."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import app as appmod  # noqa: E402
import order_engine  # noqa: E402
import tally_agent_status as tas  # noqa: E402
from tally_agent import agent  # noqa: E402

KEY = "agent-key"
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


class Q:
    def __init__(self, db): self.db, self.op, self.payload = db, "select", None
    def select(self, *a, **k): return self
    def order(self, *a, **k): return self
    def limit(self, *a): return self
    def upsert(self, rows, on_conflict=None): self.op, self.payload, self.key = "upsert", rows, on_conflict; return self

    def execute(self):
        class R: data = []
        r = R()
        if self.op == "select":
            r.data = [dict(x) for x in self.db]
        else:
            for new in self.payload:
                hit = next((x for x in self.db if x.get(self.key) == new.get(self.key)), None)
                if hit is None:
                    self.db.append(dict(new))
                else:
                    hit.update(new)
        return r


class FakeSb:
    def __init__(self, db): self.db = db
    def schema(self, _s): return self
    def from_(self, _t): return Q(self.db)


@pytest.fixture
def db(monkeypatch):
    rows = []
    monkeypatch.setattr(order_engine, "_sb", lambda *a, **k: FakeSb(rows))
    monkeypatch.setattr(appmod, "TALLY_API_KEY", KEY)
    appmod.app.config["TESTING"] = True
    return rows


def _beat(c, body, key=KEY):
    return c.post("/api/tally/heartbeat", json=body, headers={"X-API-Key": key} if key else {})


def _session_client(role):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "Mumbai", "login_at": 9e12, "revalidated_at": 9e12,
                  "must_change_password": False})
    return c


GOOD = {"version": "1.1", "companies": [{"name": "Test Co", "ok": True, "error": None, "vouchers": 3, "receipts": 1}]}


def test_heartbeat_needs_the_agent_key(db, monkeypatch):
    c = appmod.app.test_client()
    assert _beat(c, GOOD, key=None).status_code == 401
    assert _beat(c, GOOD, key="wrong").status_code == 401
    monkeypatch.setattr(appmod, "TALLY_API_KEY", None)
    assert _beat(c, GOOD, key="anything").status_code == 401
    assert db == []


def test_good_report_is_stored_with_last_ok(db):
    r = _beat(appmod.app.test_client(), GOOD)
    assert r.status_code == 200 and r.get_json()["all_ok"] is True
    assert len(db) == 1 and db[0]["agent_id"] == "default" and db[0]["last_ok_at"] and db[0]["version"] == "1.1"
    assert db[0]["companies"][0]["vouchers"] == 3


def test_failed_run_keeps_the_last_ok_time(db):
    c = appmod.app.test_client()
    _beat(c, GOOD)
    first_ok = db[0]["last_ok_at"]
    bad = {"companies": [{"name": "Test Co", "ok": False, "error": "Tally did not answer"}]}
    r = _beat(c, bad)
    assert r.get_json()["all_ok"] is False
    assert db[0]["last_ok_at"] == first_ok and db[0]["last_error"] == "Tally did not answer"
    assert db[0]["companies"][0]["ok"] is False


def test_junk_is_cleaned_and_clipped(db):
    body = {"agent": "a" * 200, "version": "v" * 99, "companies": [
        {"name": "  "}, "nope", {"name": "N" * 500, "ok": 1, "error": "e" * 900, "vouchers": True, "receipts": -4}]}
    assert _beat(appmod.app.test_client(), body).status_code == 200
    row = db[0]
    assert len(row["agent_id"]) == 60 and len(row["version"]) == 40
    c = row["companies"]
    assert len(c) == 1 and len(c[0]["name"]) == 120 and len(c[0]["error"]) == 200
    assert c[0]["vouchers"] is None and c[0]["receipts"] is None


def test_report_with_no_companies_is_not_ok(db):
    r = _beat(appmod.app.test_client(), {"companies": []})
    assert r.get_json()["all_ok"] is False and "last_ok_at" not in db[0]


@pytest.mark.parametrize("minutes,companies,state", [
    (5, GOOD["companies"], "ok"),
    (5, [{"name": "Test Co", "ok": False, "error": "x"}], "problem"),
    (34, GOOD["companies"], "ok"),
    (36, GOOD["companies"], "quiet"),
    (119, GOOD["companies"], "quiet"),
    (121, GOOD["companies"], "stale"),
    (3000, [{"name": "Test Co", "ok": False}], "stale"),
])
def test_status_states(db, minutes, companies, state):
    db.append({"agent_id": "default", "last_seen_at": (NOW - timedelta(minutes=minutes)).isoformat(), "last_ok_at": None,
               "version": "1.1", "companies": companies, "last_error": None})
    assert tas.agent_status(now=NOW)["state"] == state


def test_status_before_any_report(db):
    assert tas.agent_status(now=NOW)["state"] == "never"


@pytest.mark.parametrize("role,allowed", [("admin", True), ("accounts", True), ("manager", True),
                                          ("mumbai_head", False), ("delhi_head", False), ("salesperson", False)])
def test_status_route_roles(db, role, allowed):
    assert (_session_client(role).get("/api/tally/agent-status").status_code == 200) is allowed


def test_status_route_shape(db):
    db.append({"agent_id": "default", "last_seen_at": datetime.now(timezone.utc).isoformat(), "last_ok_at": None,
               "version": "1.1", "companies": GOOD["companies"], "last_error": None})
    j = _session_client("admin").get("/api/tally/agent-status").get_json()
    assert j["ok"] and j["state"] == "ok" and j["minutes_ago"] <= 1


def test_heartbeat_is_not_written_to_the_activity_log(db, monkeypatch):
    calls = []
    monkeypatch.setattr(appmod, "log_audit", lambda *a, **k: calls.append((a, k)))
    _beat(appmod.app.test_client(), GOOD)
    assert calls == []
    # other state-changing routes are still logged
    _session_client("salesperson").post("/api/tally/batches", json={})
    assert calls


def test_page_has_the_status_line(db):
    html = _session_client("admin").get("/clients").data.decode()
    assert 'id="tmAgent"' in html and "loadTallyAgent()" in html


# ---- the agent's side ------------------------------------------------------------------------------------------

def test_agent_marks_a_company_failed_once():
    report = [{"name": "A", "ok": True, "error": None, "vouchers": 1, "receipts": 0}]
    agent._mark_failed(report, "A", "x" * 400)
    agent._mark_failed(report, "B", "down")
    assert [r["name"] for r in report] == ["A", "B"] and not any(r["ok"] for r in report)
    assert len(report[0]["error"]) == 150


class _Resp:
    def __init__(self, body=b"{}"): self.body = body
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_agent_sends_heartbeat_even_when_tally_is_down(monkeypatch, capsys):
    sent = []

    def fake_urlopen(req, timeout=0):
        if req.full_url.startswith("http://localhost:9000"):
            raise OSError("connection refused")
        sent.append((req.full_url, json.loads(req.data.decode()), req.headers.get("X-api-key")))
        return _Resp()
    monkeypatch.setattr(agent.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("TALLY_API_KEY", KEY)
    monkeypatch.setattr(sys, "argv", ["agent.py", "--url", "https://orders.example.test", "--companies", "Test Co"])
    with pytest.raises(SystemExit) as e:
        agent.main()
    assert e.value.code == 1
    url, body, key = sent[-1]
    assert url == "https://orders.example.test/api/tally/heartbeat" and key == KEY
    assert body["companies"][0]["ok"] is False and "connection refused" in body["companies"][0]["error"]


def test_agent_heartbeat_reports_counts_on_success(monkeypatch):
    sent = []

    def fake_urlopen(req, timeout=0):
        if req.full_url.startswith("http://localhost:9000"):
            return _Resp(b"<ENVELOPE/>")
        sent.append((req.full_url, json.loads(req.data.decode())))
        return _Resp(b'{"summary": {}}')
    monkeypatch.setattr(agent.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(agent, "parse_register_xml", lambda raw: [
        {"narration": "Order Desk DEL/26/12/0001 (id 1)", "voucher_type": "Sales", "amount": None},
        {"narration": "", "voucher_type": "Receipt", "amount": None}])
    monkeypatch.setenv("TALLY_API_KEY", KEY)
    monkeypatch.setattr(sys, "argv", ["agent.py", "--url", "https://orders.example.test", "--companies", "Test Co"])
    with pytest.raises(SystemExit) as e:
        agent.main()
    assert e.value.code == 0
    last = sent[-1]
    assert last[0].endswith("/api/tally/heartbeat")
    assert last[1]["companies"] == [{"name": "Test Co", "ok": True, "error": None, "vouchers": 1, "receipts": 1}]


def test_agent_heartbeat_can_be_switched_off_and_skipped_on_dry_run(monkeypatch):
    sent = []
    monkeypatch.setattr(agent.urllib.request, "urlopen", lambda req, timeout=0: (sent.append(req.full_url), _Resp(b"<ENVELOPE/>"))[1])
    monkeypatch.setattr(agent, "parse_register_xml", lambda raw: [])
    monkeypatch.setenv("TALLY_API_KEY", KEY)
    for extra in (["--no-heartbeat"], ["--dry-run"]):
        sent.clear()
        monkeypatch.setattr(sys, "argv", ["agent.py", "--url", "https://orders.example.test", "--companies", "Test Co", *extra])
        with pytest.raises(SystemExit):
            agent.main()
        assert not any("heartbeat" in u for u in sent)


def test_agent_heartbeat_failure_never_stops_the_run(monkeypatch, capsys):
    def fake_urlopen(req, timeout=0):
        if req.full_url.startswith("http://localhost:9000"):
            return _Resp(b"<ENVELOPE/>")
        if "heartbeat" in req.full_url:
            raise OSError("order desk unreachable")
        return _Resp(b'{"summary": {}}')
    monkeypatch.setattr(agent.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(agent, "parse_register_xml", lambda raw: [])
    monkeypatch.setenv("TALLY_API_KEY", KEY)
    monkeypatch.setattr(sys, "argv", ["agent.py", "--url", "https://orders.example.test", "--companies", "Test Co"])
    with pytest.raises(SystemExit) as e:
        agent.main()
    assert e.value.code == 0
    assert "Could not send the heartbeat" in capsys.readouterr().err
