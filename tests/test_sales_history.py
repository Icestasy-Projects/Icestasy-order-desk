"""Past-sales import (sales_history.py). Invented data only."""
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
import sales_history as sh  # noqa: E402

appmod.app.config["TESTING"] = True

INV = ["i", 1, "2024-05-02", "Mumbai - B2B", "INV/1", "Test Foods Pvt Ltd", "Test Cafe 1", "Test Rep", "Test Co", 0, 3, 1000, 1180]
LINE = ["l", 1, "Vanilla", "4L Bulk", "Icestasy", 3, 1000]


class FakeSB:
    def __init__(self): self.calls = []
    def schema(self, _): return self
    def from_(self, t): self.t = t; return self
    def upsert(self, rows, on_conflict=None): self.calls.append(("upsert", self.t, rows)); return self
    def insert(self, rows): self.calls.append(("insert", self.t, rows)); return self
    def delete(self): self.calls.append(("delete", self.t)); return self
    def gt(self, c, v): return self
    def in_(self, c, v): self.calls.append(("in", self.t, list(v))); return self
    def execute(self): return self


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    monkeypatch.setattr(sh.oe, "_sb", lambda: fake)
    return fake


def test_rows_are_checked_and_cleaned():
    inv, lines = sh.parse_rows([INV, LINE])
    assert inv[0]["pre_gst"] == 1000.0 and inv[0]["is_credit"] is False and inv[0]["business_unit"] == "Mumbai - B2B"
    assert lines[0] == {"invoice_id": 1, "flavour": "Vanilla", "pack": "4L Bulk", "product": "Icestasy", "qty": 3.0, "amount": 1000.0}


@pytest.mark.parametrize("bad", [
    ["i", 1, "02/05/2024"] + INV[3:], ["i", 1, "2024-05-02", "Mumbai"] + INV[4:], INV[:-1], ["l", 1, "x"], ["z", 1],
    INV[:11] + ["abc", 1], INV[:11] + [None, 1], "not a list"])
def test_a_bad_row_is_refused_and_named(bad):
    with pytest.raises(sh.HistoryError, match="Row 1"):
        sh.parse_rows([bad])


def test_empty_and_oversized_chunks_are_refused():
    with pytest.raises(sh.HistoryError):
        sh.parse_rows([])
    with pytest.raises(sh.HistoryError):
        sh.parse_rows([INV] * (sh.MAX_CHUNK_ROWS + 1))


def test_a_repeated_invoice_id_is_refused():
    with pytest.raises(sh.HistoryError, match="repeated"):
        sh.parse_rows([INV, INV])


def test_item_rows_must_belong_to_an_invoice_in_the_same_chunk(sb):
    with pytest.raises(sh.HistoryError, match="not in the same chunk"):
        sh.import_chunk([["l", 99, "Vanilla", "4L Bulk", "Icestasy", 1, 10]])
    assert sb.calls == []


def test_a_chunk_replaces_what_it_holds_so_a_retry_is_safe(sb):
    sh.import_chunk([INV, LINE])
    kinds = [c[:2] for c in sb.calls]
    assert kinds == [("upsert", "history_invoices"), ("delete", "history_lines"), ("in", "history_lines"), ("insert", "history_lines")]


def test_reset_empties_both_tables_first_and_lines_go_before_invoices(sb):
    sh.import_chunk([INV], reset=True)
    assert [c[:2] for c in sb.calls][:2] == [("delete", "history_lines"), ("delete", "history_invoices")]


# ── routes ─────────────────────────────────────────────────────────
def _post(role, url, body=None):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c.post(url, json=body or {}) if body is not None or True else None


@pytest.mark.parametrize("role", ["manager", "accounts", "mumbai_head", "salesperson"])
def test_only_an_admin_can_import(sb, role):
    assert _post(role, "/api/admin/sales-history/chunk", {"rows": [INV]}).status_code == 403
    assert _post(role, "/api/admin/sales-history/done").status_code == 403
    assert sb.calls == []


def test_admin_import_route(sb):
    r = _post("admin", "/api/admin/sales-history/chunk", {"rows": [INV, LINE], "reset": True})
    assert r.status_code == 200 and r.get_json() == {"ok": True, "invoices": 1, "lines": 1}
    bad = _post("admin", "/api/admin/sales-history/chunk", {"rows": [["i", 1]]})
    assert bad.status_code == 400 and "Row 1" in bad.get_json()["error"]


def test_the_converter_maps_packs_and_business_units():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import convert_dms_workbook as c
    assert c.split_flavour("Test Mango - 4 Ltrs") == ("Test Mango", "4L Bulk")
    assert c.split_flavour("Test Mango (FD) - 12 Square") == ("Test Mango (FD)", "12 Cups")
    assert c.split_flavour("Add-On") == ("Add-On", "")
    assert c.clean_bu("Rest Of India - Key Agent") == "Rest of India - Key Agent"
