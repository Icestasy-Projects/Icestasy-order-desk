"""New-client requests: anyone who orders can ask, only admin and accountant approve. Invented data only."""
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
import client_requests as cr  # noqa: E402
import order_engine  # noqa: E402

appmod.app.config["TESTING"] = True


class Res:
    def __init__(self, data): self.data = data


class Q:
    """Just enough of the Supabase query builder for these tests."""
    def __init__(self, db, table):
        self.db, self.table, self.f, self.upd, self.ins, self.n, self.desc = db, table, [], None, None, None, False

    def select(self, *_a, **_k): return self
    def order(self, col, desc=False): self.desc = desc; return self
    def limit(self, n): self.n = n; return self
    def eq(self, c, v): self.f.append(lambda r: r.get(c) == v); return self
    def in_(self, c, vs): vs = set(vs); self.f.append(lambda r: r.get(c) in vs); return self
    def ilike(self, c, v): self.f.append(lambda r: (r.get(c) or "").lower() == v.lower()); return self
    def or_(self, expr):
        pairs = [p.split(".eq.") for p in expr.split(",")]
        self.f.append(lambda r: any(r.get(c) == v for c, v in pairs)); return self
    def update(self, v): self.upd = v; return self
    def insert(self, v): self.ins = v; return self

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.ins is not None:
            new = dict(self.ins, id=len(rows) + 1)
            if self.table == "client_requests":
                new.update({"status": "pending", "created_at": f"2026-12-{len(rows) + 1:02d}T05:00:00+00:00", "reviewed_by": None,
                            "reviewed_at": None, "reject_reason": None, "client_id": None})
            rows.append(new)
            return Res([dict(new)])
        hit = [r for r in rows if all(f(r) for f in self.f)]
        if self.upd is not None:
            for r in hit: r.update(self.upd)
            return Res([dict(r) for r in hit])
        hit = sorted(hit, key=lambda r: r.get("created_at") or "", reverse=self.desc)
        return Res([dict(r) for r in (hit[:self.n] if self.n else hit)])


class FakeSB:
    def __init__(self): self.tables = {}
    def schema(self, _s): return self
    def from_(self, t): return Q(self, t)


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    fake.tables["users"] = [{"id": 1, "full_name": "Test Seller"}, {"id": 2, "full_name": "Test Admin"}, {"id": 3, "full_name": "Other Seller"}]
    fake.tables["clients"] = [{"id": 10, "business_name": "Existing Cafe", "primary_contact_phone": "9000000001",
                               "gstin": "GSTTEST1", "fssai_no": None, "status": "active"}]
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    return fake


def _ask(**kw):
    data = {"business_name": "Test Cafe", "primary_contact_phone": "9000000002", "client_type": "horeca"}
    data.update(kw)
    return data


def test_a_request_is_saved_pending_and_cleaned(sb):
    r = cr.create_request(_ask(business_name="  Test   Cafe ", city="Mumbai", note="met at the expo"), user_id=1)
    assert r["business_name"] == "Test Cafe" and r["status"] == "pending" and r["requested_by"] == 1
    assert r["city"] == "Mumbai" and r["gstin"] is None


@pytest.mark.parametrize("bad, msg", [({"business_name": ""}, "Business name"), ({"primary_contact_phone": " "}, "Phone"),
                                      ({"client_type": "other"}, "client type"), ({"note": "x" * 501}, "too long")])
def test_a_request_needs_a_name_phone_and_valid_fields(sb, bad, msg):
    with pytest.raises(ValueError, match=msg):
        cr.create_request(_ask(**bad), user_id=1)
    assert sb.tables.get("client_requests", []) == []


@pytest.mark.parametrize("clash", [{"primary_contact_phone": "9000000001"}, {"business_name": "existing cafe"}, {"gstin": "GSTTEST1"}])
def test_a_client_that_already_exists_is_refused_and_named(sb, clash):
    with pytest.raises(ValueError, match="Existing Cafe"):
        cr.create_request(_ask(**clash), user_id=1)


def test_the_same_client_cannot_be_requested_twice_while_waiting(sb):
    cr.create_request(_ask(), user_id=1)
    with pytest.raises(ValueError, match="already waiting"):
        cr.create_request(_ask(business_name="Another Name"), user_id=3)   # same phone
    with pytest.raises(ValueError, match="already waiting"):
        cr.create_request(_ask(primary_contact_phone="9000000009", business_name="TEST CAFE"), user_id=3)


def test_people_see_their_own_requests_and_managers_see_all(sb):
    cr.create_request(_ask(), user_id=1)
    cr.create_request(_ask(business_name="Second Cafe", primary_contact_phone="9000000003"), user_id=3)
    mine = cr.list_requests(1, see_all=False)
    assert [r["business_name"] for r in mine["requests"]] == ["Test Cafe"] and mine["requests"][0]["requested_by_name"] == "Test Seller"
    everyone = cr.list_requests(2, see_all=True)
    assert len(everyone["requests"]) == 2 and everyone["pending_count"] == 2
    assert cr.list_requests(2, see_all=True, status="approved")["requests"] == []


def test_approving_creates_the_client_for_the_requester(sb):
    req = cr.create_request(_ask(city="Pune", gstin="GSTTEST2"), user_id=1)
    out = cr.approve(req["id"], reviewer_id=2)
    assert out["client"]["business_name"] == "Test Cafe" and out["client"]["registered_by"] == 1
    assert out["client"]["city"] == "Pune" and out["client"]["gst_status"] == "registered"
    saved = sb.tables["client_requests"][0]
    assert (saved["status"], saved["reviewed_by"], saved["client_id"]) == ("approved", 2, out["client"]["id"])
    with pytest.raises(ValueError, match="already approved"):
        cr.approve(req["id"], reviewer_id=2)
    assert len([c for c in sb.tables["clients"] if c["business_name"] == "Test Cafe"]) == 1


def test_approving_when_the_client_now_exists_leaves_the_request_waiting(sb):
    req = cr.create_request(_ask(), user_id=1)
    sb.tables["clients"].append({"id": 11, "business_name": "Test Cafe", "primary_contact_phone": "1", "gstin": None,
                                 "fssai_no": None, "status": "active"})
    with pytest.raises(ValueError, match="already exists"):
        cr.approve(req["id"], reviewer_id=2)
    saved = sb.tables["client_requests"][0]
    assert saved["status"] == "pending" and saved["reviewed_by"] is None


def test_rejecting_needs_a_reason_and_is_final(sb):
    req = cr.create_request(_ask(), user_id=1)
    with pytest.raises(ValueError, match="reason"):
        cr.reject(req["id"], 2, "  ")
    done = cr.reject(req["id"], 2, "Already a customer under a group name")
    assert done["status"] == "rejected" and done["reject_reason"].startswith("Already")
    with pytest.raises(ValueError, match="already rejected"):
        cr.reject(req["id"], 2, "again")
    with pytest.raises(ValueError, match="already rejected"):
        cr.approve(req["id"], 2)
    assert [c["business_name"] for c in sb.tables["clients"]] == ["Existing Cafe"]


# ── who may do what ─────────────────────────────────────────────────────────────────────────────
def _status(role, method, url, **kw):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c.open(url, method=method, **kw).status_code


@pytest.fixture
def stub_requests(monkeypatch):
    monkeypatch.setattr(cr, "create_request", lambda d, user_id: {"id": 1})
    monkeypatch.setattr(cr, "list_requests", lambda uid, see_all, status=None: {"requests": [], "pending_count": 0})
    monkeypatch.setattr(cr, "approve", lambda rid, uid: {"request_id": rid, "client": {"id": 1}})
    monkeypatch.setattr(cr, "reject", lambda rid, uid, reason: {"id": rid})


@pytest.mark.parametrize("role", ["salesperson", "mumbai_head", "delhi_head", "accounts", "admin"])
def test_anyone_who_orders_can_ask_and_see_their_requests(stub_requests, role):
    assert _status(role, "POST", "/api/client-requests", json=_ask()) == 200
    assert _status(role, "GET", "/api/client-requests") == 200


def test_sales_admin_is_view_only_so_cannot_ask_but_can_look(stub_requests):
    assert _status("manager", "POST", "/api/client-requests", json=_ask()) == 403
    assert _status("manager", "GET", "/api/client-requests") == 200


@pytest.mark.parametrize("role", ["salesperson", "mumbai_head", "manager"])
@pytest.mark.parametrize("action", ["approve", "reject"])
def test_only_admin_and_accountant_decide(stub_requests, role, action):
    assert _status(role, "POST", f"/api/client-requests/1/{action}", json={"reason": "no"}) == 403


@pytest.mark.parametrize("role", ["accounts", "admin"])
def test_admin_and_accountant_can_approve_and_reject(stub_requests, role):
    assert _status(role, "POST", "/api/client-requests/1/approve") == 200
    assert _status(role, "POST", "/api/client-requests/1/reject", json={"reason": "duplicate"}) == 200
