"""Who sees and can use the Tally invoices panel and the Clients page's select mode."""
import io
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
import tally_sync  # noqa: E402


def _client(role):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "Mumbai", "login_at": 9e12, "revalidated_at": 9e12,
                  "must_change_password": False})
    return c


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    appmod.app.config["TESTING"] = True
    monkeypatch.setattr(tally_sync, "match_report", lambda company=None: {"ok": True})
    monkeypatch.setattr(tally_sync, "sync_vouchers", lambda rows, company, commit: {"ok": True})


def _upload():
    return {"data": {"file": (io.BytesIO(b"<ENVELOPE/>"), "a.xml"), "company": "Test Co"}, "content_type": "multipart/form-data"}


@pytest.mark.parametrize("role", ["manager", "mumbai_head", "delhi_head", "salesperson"])
def test_only_admin_and_accountant_can_upload_a_tally_export(role):
    assert _client(role).post("/api/admin/tally/match-upload", **_upload()).status_code == 403


@pytest.mark.parametrize("role,allowed", [("admin", True), ("manager", True), ("accounts", True),
                                          ("mumbai_head", False), ("delhi_head", False), ("salesperson", False)])
def test_tally_match_report_is_for_admin_accountant_and_sales_admin(role, allowed):
    assert (_client(role).get("/api/tally/match-report").status_code == 200) is allowed


@pytest.mark.parametrize("role,sees_button,sees_upload,manages", [
    ("admin", True, True, "true"), ("manager", True, False, "false"), ("accounts", True, True, "true"),
    ("mumbai_head", False, False, "false")])
def test_page_shows_only_what_the_role_may_use(role, sees_button, sees_upload, manages):
    html = _client(role).get("/clients").data.decode()
    assert ('onclick="openTallyMatch()"' in html) is sees_button
    assert ('id="tmCompany"' in html) is sees_upload
    assert f"const CAN_MANAGE_CLIENTS = {manages};" in html


@pytest.mark.parametrize("role", ["manager", "mumbai_head", "delhi_head", "salesperson"])
def test_only_admin_and_accountant_can_change_clients_in_bulk(role):
    c = _client(role)
    assert c.post("/api/admin/clients/bulk-move", json={"ids": [1], "city": "Delhi"}).status_code == 403
    assert c.post("/api/admin/clients/bulk-delete", json={"ids": [1]}).status_code == 403
    assert c.delete("/api/admin/clients/1").status_code == 403


@pytest.mark.parametrize("role,allowed", [("admin", True), ("accounts", True), ("manager", False),
                                          ("mumbai_head", False), ("delhi_head", False), ("salesperson", False)])
def test_tally_import_file_download_is_for_admin_and_accountant(role, allowed, monkeypatch):
    seen = {}
    monkeypatch.setattr(appmod, "list_dashboard_orders", lambda **kw: seen.update(kw) or [])
    status = _client(role).get("/api/dashboard/export-tally-xml").status_code
    assert (status != 403) is allowed
    if allowed:
        assert status == 404 and seen["role"] == "admin"  # an accountant reads every region, like the admin


def test_accountant_page_offers_only_the_tally_import_file():
    html = _client("accounts").get("/orders").data.decode()
    assert "const TALLY_IMPORT_ONLY = true;" in html and 'onclick="openReportModal()"' in html
    assert "Tally import file" in html and 'value="sample"' not in html and 'value="client"' not in html
    admin = _client("admin").get("/orders").data.decode()
    assert "const TALLY_IMPORT_ONLY = false;" in admin and 'value="sample"' in admin
    sales = _client("salesperson").get("/orders").data.decode()
    assert 'onclick="openReportModal()"' not in sales
