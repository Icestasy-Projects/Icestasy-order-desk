"""Sales Admin ("manager" in the database) sees everything and changes nothing."""
import os
import re
import sys
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import app as appmod  # noqa: E402

READ = {"GET", "HEAD", "OPTIONS"}
EXEMPT = appmod.PUBLIC_ENDPOINTS | appmod.TALLY_ENDPOINTS | appmod.PASSWORD_CHANGE_ENDPOINTS


def _client(role):
    appmod.app.config["TESTING"] = True
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "login_at": 9e12, "revalidated_at": 9e12, "user_email": "t@example.com"})
    return c


def _write_routes():
    out = []
    for rule in appmod.app.url_map.iter_rules():
        methods = (rule.methods or set()) - READ
        if not methods or rule.endpoint in EXEMPT:
            continue
        path = re.sub(r"<(?:int:)?\w+>", "1", rule.rule)
        out.append((sorted(methods)[0], path))
    return out


def test_there_are_write_routes_to_check():
    assert len(_write_routes()) > 40


@pytest.mark.parametrize("method,path", _write_routes())
def test_sales_admin_cannot_write_anywhere(method, path):
    r = getattr(_client("manager"), method.lower())(path, json={})
    assert r.status_code == 403
    assert r.get_json().get("view_only") is True


def test_admin_is_not_stopped_by_the_view_only_check():
    r = _client("admin").post("/api/clients", json={})
    assert not (r.get_json(silent=True) or {}).get("view_only")


def test_sales_admin_is_a_broad_viewer_but_not_an_admin_or_client_manager():
    assert "manager" in appmod.BROAD_VIEW_ROLES
    assert "manager" not in appmod.CLIENT_MANAGER_ROLES
    import order_engine
    assert order_engine.ROLE_LABELS["manager"] == "Sales Admin"
    assert "manager" in order_engine.VALID_STAFF_ROLES


def test_new_order_page_sends_sales_admin_home():
    r = _client("manager").get("/new-order")
    assert r.status_code == 302 and r.headers["Location"].endswith("/")


def test_dashboard_for_sales_admin_is_view_only_with_no_new_order_link():
    h = _client("manager").get("/clients").get_data(as_text=True)
    assert "const VIEW_ONLY = true" in h
    assert 'href="/new-order"' not in h
    assert "page-tab-clients" in h          # they can open the Clients page...
    assert "const CAN_MANAGE_CLIENTS = false" in h   # ...but not edit it
    a = _client("admin").get("/clients").get_data(as_text=True)
    assert "const VIEW_ONLY = false" in a and 'href="/new-order"' in a
