"""Only an admin or an accountant may add, edit, move or delete clients."""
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

WRITES = [
    ("post", "/api/clients"),
    ("patch", "/api/admin/clients/1"),
    ("patch", "/api/admin/addresses/1"),
    ("delete", "/api/admin/clients/1"),
    ("post", "/api/admin/clients/bulk-move"),
    ("post", "/api/admin/clients/bulk-delete"),
    ("get", "/api/admin/clients/import/template"),
    ("post", "/api/admin/clients/import/preview"),
    ("post", "/api/admin/clients/import/commit"),
]


def _as(role):
    appmod.app.config["TESTING"] = True
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "login_at": 9e12, "revalidated_at": 9e12, "user_email": "t@example.com"})
    return c


@pytest.mark.parametrize("role", ["mumbai_head", "hyderabad_head", "salesperson"])
@pytest.mark.parametrize("method,path", WRITES)
def test_other_roles_cannot_change_clients(role, method, path):
    r = getattr(_as(role), method)(path, json={})
    assert r.status_code == 403


@pytest.mark.parametrize("role", ["admin", "accounts"])
@pytest.mark.parametrize("method,path", WRITES)
def test_admin_and_accountant_pass_the_role_check(role, method, path):
    r = getattr(_as(role), method)(path, json={})
    assert r.status_code != 403


def test_accountant_is_a_valid_staff_role():
    import order_engine
    assert "accounts" in order_engine.VALID_STAFF_ROLES
    assert order_engine.ROLE_LABELS["accounts"] == "Accountant"
    assert appmod.CLIENT_MANAGER_ROLES == {"admin", "accounts"}
