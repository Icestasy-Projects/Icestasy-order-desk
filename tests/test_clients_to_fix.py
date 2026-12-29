"""Clients to fix: bulk business unit. Invented data only."""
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
import audit_viewer  # noqa: E402
import order_engine as oe  # noqa: E402

appmod.app.config["TESTING"] = True


class Res:
    def __init__(self, data): self.data = data


class _Not:
    def __init__(self, q): self.q = q
    def is_(self, col, val):
        self.q.f.append(lambda r: r.get(col) is not None if val == "null" else True)
        return self.q


class Q:
    def __init__(self, db, table): self.db, self.table, self.f, self.upd = db, table, [], None
    def update(self, v): self.upd = v; return self
    def in_(self, c, vs): vs = set(vs); self.db.in_sizes.append(len(vs)); self.f.append(lambda r: r.get(c) in vs); return self
    def eq(self, c, v): self.f.append(lambda r: r.get(c) == v); return self
    @property
    def not_(self): return _Not(self)

    def execute(self):
        hit = [r for r in self.db.tables[self.table] if all(f(r) for f in self.f)]
        for r in hit:
            r.update(self.upd)
        return Res([dict(r) for r in hit])


class FakeSB:
    def __init__(self): self.tables, self.in_sizes = {}, []
    def schema(self, _s): return self
    def from_(self, t): return Q(self, t)


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    fake.tables["clients"] = [
        {"id": 1, "business_name": "Test Cafe", "business_unit": "Mumbai - B2B", "business_unit_source": "city_default"},
        {"id": 2, "business_name": "Demo Dhaba", "business_unit": "Pune - B2B", "business_unit_source": "city_default"},
        {"id": 3, "business_name": "Sheet Client", "business_unit": "Delhi - B2C", "business_unit_source": "sheet"},
        {"id": 4, "business_name": "Hand Set", "business_unit": "Mumbai - Agent", "business_unit_source": "manual"},
        {"id": 5, "business_name": "No Unit", "business_unit": None, "business_unit_source": None},
        {"id": 6, "business_name": "Odd Row", "business_unit": None, "business_unit_source": "city_default"},
    ]
    monkeypatch.setattr(oe, "_sb", lambda: fake)
    return fake


def _by_id(sb, i): return next(r for r in sb.tables["clients"] if r["id"] == i)


# ── confirm as shown ───────────────────────────────────────────────
def test_confirm_as_shown_only_changes_guessed_units(sb):
    n = oe.bulk_set_business_unit([1, 2, 3, 4, 5, 6])
    assert n == 2
    assert _by_id(sb, 1)["business_unit_source"] == "manual" and _by_id(sb, 1)["business_unit"] == "Mumbai - B2B"   # value kept
    assert _by_id(sb, 3)["business_unit_source"] == "sheet"      # a sheet match is left as it is
    assert _by_id(sb, 5)["business_unit"] is None and _by_id(sb, 5)["business_unit_source"] is None
    assert _by_id(sb, 6)["business_unit_source"] == "city_default"   # nothing to confirm without a unit


def test_confirm_as_shown_does_not_touch_clients_that_were_not_selected(sb):
    oe.bulk_set_business_unit([1])
    assert _by_id(sb, 2)["business_unit_source"] == "city_default"


# ── set a unit ─────────────────────────────────────────────────────
def test_setting_a_unit_marks_it_as_checked_for_every_selected_client(sb):
    assert oe.bulk_set_business_unit([1, 3, 5], "Pune - B2C") == 3
    for i in (1, 3, 5):
        assert _by_id(sb, i)["business_unit"] == "Pune - B2C" and _by_id(sb, i)["business_unit_source"] == "manual"
    assert _by_id(sb, 2)["business_unit"] == "Pune - B2B"


@pytest.mark.parametrize("bad", ["Mumbai", "Mumbai - B2X", "Chennai - B2B", "mumbai - b2b", "Mumbai - B2B; drop", "Mumbai - B2B "[:-1] + "x"])
def test_a_unit_that_does_not_fit_the_pattern_is_refused_and_nothing_changes(sb, bad):
    with pytest.raises(ValueError):
        oe.bulk_set_business_unit([1, 2], bad)
    assert _by_id(sb, 1)["business_unit_source"] == "city_default"


def test_a_long_selection_is_sent_in_chunks(sb):
    sb.tables["clients"] = [{"id": i, "business_unit": "Mumbai - B2B", "business_unit_source": "city_default"} for i in range(1, 451)]
    assert oe.bulk_set_business_unit(list(range(1, 451))) == 450
    assert sb.in_sizes == [200, 200, 50]


# ── the route ──────────────────────────────────────────────────────
def _post(role, body):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c.post("/api/admin/clients/bulk-business-unit", json=body)


@pytest.mark.parametrize("role", ["admin", "accounts"])
def test_admin_and_accountant_can_use_it(sb, role):
    r = _post(role, {"client_ids": [1, 2]})
    assert r.status_code == 200 and r.get_json() == {"ok": True, "updated": 2}
    assert _post(role, {"client_ids": [3], "business_unit": "Delhi - Agent"}).get_json()["updated"] == 1


@pytest.mark.parametrize("role", ["manager", "salesperson", "mumbai_head", "pune_head"])
def test_nobody_else_can(sb, role):
    assert _post(role, {"client_ids": [1]}).status_code == 403
    assert _by_id(sb, 1)["business_unit_source"] == "city_default"


@pytest.mark.parametrize("body", [{}, {"client_ids": []}, {"client_ids": "1,2"}, {"client_ids": [1, "2"]}, {"client_ids": [True]},
                                  {"client_ids": [1.5]}, {"client_ids": [None]}])
def test_bad_ids_are_a_400(sb, body):
    assert _post("admin", body).status_code == 400


def test_a_bad_unit_is_a_400_with_the_reason(sb):
    r = _post("admin", {"client_ids": [1], "business_unit": "Nowhere - B2B"})
    assert r.status_code == 400 and "Business unit must look like" in r.get_json()["error"]


def test_a_database_error_is_a_plain_500(sb, monkeypatch):
    def boom(*a, **k): raise RuntimeError("secret detail")
    monkeypatch.setattr(oe, "bulk_set_business_unit", boom)
    r = _post("admin", {"client_ids": [1]})
    assert r.status_code == 500 and "secret detail" not in r.get_data(as_text=True)


# ── wording and page ───────────────────────────────────────────────
def test_activity_page_words_it_plainly():
    d = audit_viewer.describe({"action": "api_request", "entity": "/api/admin/clients/bulk-business-unit", "detail": {"method": "POST", "status": 200}})
    assert d["title"] == "Set or confirmed business units in bulk"


def _page(role, can_manage):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    html = c.get("/").get_data(as_text=True)
    assert f"const CAN_MANAGE_CLIENTS = {can_manage};" in html
    return html


def test_the_page_only_offers_the_fix_tools_to_people_who_can_manage_clients():
    # The tools are drawn by script only when CAN_MANAGE_CLIENTS is true, and the route refuses everyone else (above).
    for role, flag in (("admin", "true"), ("accounts", "true"), ("salesperson", "false"), ("mumbai_head", "false"), ("manager", "false")):
        _page(role, flag)
