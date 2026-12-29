"""What the Accountant role can and cannot do: every city's orders, payments, credit notes; never approvals or admin work."""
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

appmod.app.config["TESTING"] = True


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    """A role check is what is tested: any database call fails at once (a 500), so no request goes out."""
    def boom(*a, **k):
        raise RuntimeError("no database in tests")
    for mod in list(sys.modules.values()):
        if getattr(mod, "__name__", "").split(".")[0] in {"app", "order_engine", "payments_ledger", "invoicing", "scheme", "reports",
                                                          "tally_batches", "tally_sync"} and hasattr(mod, "_sb"):
            monkeypatch.setattr(mod, "_sb", boom)


def _client(role):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c


def _status(role, method, url, **kw):
    return _client(role).open(url, method=method, **kw).status_code


FINANCE_GET = ["/api/payments/dues", "/api/payments/client/1", "/api/clients/dues", "/api/clients/1/due-detail",
               "/api/credit-notes/summary", "/api/dashboard/orders/1/credit-notes", "/api/dashboard/orders/1/invoice"]
ADMIN_ONLY = [("POST", "/api/dashboard/orders/1/approve"), ("POST", "/api/dashboard/orders/1/reject"),
              ("POST", "/api/dashboard/orders/1/mark-paid"), ("POST", "/api/orders/1/put-on-hold"), ("POST", "/api/payments/receipts/1/confirm"),
              ("POST", "/api/payments/receipts/1/bounce"), ("POST", "/api/payments/opening-balances"),
              ("POST", "/api/credit-notes/1/cancel"), ("GET", "/api/scheme/preview"), ("POST", "/api/scheme/issue"),
              ("GET", "/api/team"), ("POST", "/api/team"), ("POST", "/api/admin/skus/1/price"), ("POST", "/api/admin/flavours"),
              ("GET", "/api/dashboard/mis"), ("GET", "/api/stock-requests"), ("POST", "/api/stock-requests/1/approve")]


@pytest.mark.parametrize("url", FINANCE_GET)
@pytest.mark.parametrize("role", ["accounts", "admin"])
def test_accountant_reads_payments_and_credit_notes(role, url):
    assert _status(role, "GET", url) != 403


@pytest.mark.parametrize("url", FINANCE_GET)
@pytest.mark.parametrize("role", ["salesperson"])
def test_sales_staff_do_not_read_payments(role, url):
    assert _status(role, "GET", url) == 403


@pytest.mark.parametrize("role", ["accounts", "admin"])
def test_accountant_records_receipts_and_issues_credit_notes(role):
    assert _status(role, "POST", "/api/payments/client/1/receipt", json={}) != 403
    assert _status(role, "POST", "/api/dashboard/orders/1/credit-notes", json={}) != 403
    assert _status(role, "GET", "/api/credit-notes") != 403
    assert _status(role, "GET", "/api/credit-notes/export") != 403


@pytest.mark.parametrize("role", ["mumbai_head", "salesperson", "manager"])
def test_others_cannot_issue_credit_notes(role):
    assert _status(role, "POST", "/api/dashboard/orders/1/credit-notes", json={}) == 403
    assert _status(role, "GET", "/api/credit-notes") == 403


@pytest.mark.parametrize("method,url", ADMIN_ONLY)
def test_accountant_cannot_do_admin_work(method, url):
    assert _status("accounts", method, url, json={}) == 403


@pytest.mark.parametrize("role,ok", [("admin", True), ("accounts", True), ("manager", False), ("mumbai_head", False), ("salesperson", False)])
def test_who_can_open_and_fix_an_order(role, ok):
    assert (_status(role, "GET", "/api/admin/orders/1") != 403) is ok
    assert (_status(role, "PUT", "/api/admin/orders/1", json={}) != 403) is ok
    assert (_status(role, "GET", "/api/skus") != 403) is (ok or role in ("manager", "mumbai_head"))


def test_accountant_gets_the_full_report_window_with_both_formats():
    page = _client("accounts").get("/orders").data.decode()
    assert 'id="reportFormat"' in page and "Tally XML" in page and 'value="sample"' in page and 'value="client"' in page
    assert "const CAN_EDIT_ORDERS = true;" in page
    sales = _client("salesperson").get("/orders").data.decode()
    assert "const CAN_EDIT_ORDERS = false;" in sales and 'id="reportFormat"' not in sales


def test_accountant_excel_report_reads_every_city(monkeypatch):
    seen = []
    monkeypatch.setattr(appmod, "list_dashboard_orders", lambda **kw: seen.append(kw["role"]) or [])
    _client("accounts").get("/api/dashboard/export")
    assert seen == ["admin"]


def test_accountant_reads_every_city_but_keeps_their_own_role(monkeypatch):
    seen = []
    monkeypatch.setattr(appmod, "list_dashboard_orders", lambda **kw: seen.append(kw["role"]) or [])
    monkeypatch.setattr(appmod, "list_sample_orders", lambda **kw: seen.append(kw["role"]) or [])
    assert _client("accounts").get("/api/dashboard/orders").status_code == 200
    assert seen == ["admin", "admin"]
    seen.clear()
    _client("mumbai_head").get("/api/dashboard/orders")
    assert seen == ["mumbai_head", "mumbai_head"]  # region heads stay scoped to their own region


def test_accountant_sees_the_right_tabs_and_buttons():
    page = _client("accounts").get("/orders").data.decode()
    assert 'id="page-tab-dues"' in page and 'id="page-tab-credit-notes"' in page and 'id="page-tab-clients"' in page
    assert 'id="page-tab-team"' not in page and 'id="page-tab-mis"' not in page and 'id="page-tab-flavours"' not in page
    assert 'id="schemeBox"' not in page and 'id="page-mis"' not in page
    assert "const CAN_ISSUE_CN = true;" in page and "const CAN_CONFIRM = false;" in page
    assert "const IS_ACCOUNTANT = true;" in page and "const IS_ADMIN = false;" in page


def test_admin_page_keeps_everything():
    page = _client("admin").get("/orders").data.decode()
    for tab in ("team", "dues", "credit-notes", "mis", "flavours", "clients"):
        assert f'id="page-tab-{tab}"' in page
    assert 'id="schemeBox"' in page and 'id="page-mis"' in page and "const CAN_CONFIRM = true;" in page


@pytest.mark.parametrize("role", ["salesperson", "mumbai_head"])
def test_other_roles_do_not_gain_tabs(role):
    page = _client(role).get("/orders").data.decode()
    assert 'id="page-tab-credit-notes"' not in page and "const IS_ACCOUNTANT = false;" in page
    assert ('id="page-tab-dues"' in page) is (role == "mumbai_head")


def test_tally_download_defaults_to_new_orders_since_the_last_export():
    page = _client("accounts").get("/orders").data.decode()
    assert 'id="reportTallyMode"' in page and 'New since the last export' in page and 'Choose dates' in page
    assert page.index('value="new"') < page.index('value="custom"')  # new orders is the first, default choice
    assert 'id="reportTallyMode"' not in _client("salesperson").get("/orders").data.decode()
