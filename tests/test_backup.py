"""Admin data backup. Invented data only."""
import io
import json
import os
import re
import sys
import zipfile
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import app as appmod  # noqa: E402
import audit_viewer  # noqa: E402
import backup  # noqa: E402
import order_engine  # noqa: E402

appmod.app.config["TESTING"] = True


class Res:
    def __init__(self, data): self.data = data


class Q:
    def __init__(self, db, table):
        self.db, self.table, self.lo, self.hi, self.orders, self.writes = db, table, 0, None, [], 0

    def select(self, *_a, **_k): return self
    def order(self, col, desc=False): self.orders.append(col); return self
    def range(self, a, b): self.lo, self.hi = a, b; return self
    def eq(self, *_a): return self
    def limit(self, n): self.hi = n - 1; return self
    def insert(self, *_a, **_k): self.writes += 1; self.db.writes.append(self.table); return self
    def update(self, *_a, **_k): self.db.writes.append(self.table); return self
    def delete(self, *_a, **_k): self.db.writes.append(self.table); return self

    def execute(self):
        if self.db.fail_on == self.table:
            raise RuntimeError("database down")
        rows = self.db.tables.get(self.table, [])
        self.db.calls.append((self.table, tuple(self.orders), self.lo))
        return Res(rows[self.lo:self.hi + 1])


class FakeSB:
    def __init__(self): self.tables, self.calls, self.writes, self.fail_on = {}, [], [], None
    def schema(self, _s): return self
    def table(self, t): return Q(self, t)
    def from_(self, t): return Q(self, t)


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    fake.tables["clients"] = [{"id": i, "business_name": f"Test Cafe {i}", "opening_balance": "12.50"} for i in range(1, 6)]
    fake.tables["orders"] = [{"id": 1, "order_no": "DEL/26/12/0001", "total_amount": "1000.00"}]
    fake.tables["company_settings"] = [{"key": "ledger_as_on", "value": "2026-04-01"}]
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    monkeypatch.setattr(appmod, "log_audit", lambda *a, **k: fake.writes.append(("audit", a, k)))
    return fake


def _unzip(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    return z, json.loads(z.read("manifest.json"))


# ── what goes in the file ──────────────────────────────────────────
def test_every_table_is_in_the_zip_with_its_rows(sb):
    data, manifest = backup.build_backup(sb)
    z, m = _unzip(data)
    assert set(z.namelist()) == {"manifest.json", *[f"{t}.json" for t in backup.BACKUP_TABLES]}
    assert manifest["tables"]["clients"] == 5 and m["tables"]["orders"] == 1 and m["total_rows"] == 7
    clients = json.loads(z.read("clients.json"))
    assert clients[0] == {"id": 1, "business_name": "Test Cafe 1", "opening_balance": "12.50"}  # values kept as stored


def test_tables_with_nothing_in_them_are_still_listed(sb):
    z, m = _unzip(backup.build_backup(sb)[0])
    assert m["tables"]["receipts"] == 0 and json.loads(z.read("receipts.json")) == []


def test_more_than_one_page_of_rows_is_fully_copied(sb, monkeypatch):
    monkeypatch.setattr(backup, "PAGE_SIZE", 2)
    z, m = _unzip(backup.build_backup(sb)[0])
    assert m["tables"]["clients"] == 5 and [r["id"] for r in json.loads(z.read("clients.json"))] == [1, 2, 3, 4, 5]


def test_rows_are_read_in_a_stable_order(sb):
    backup.build_backup(sb)
    orders = {t: o for t, o, _ in sb.calls}
    assert orders["credit_note_orders"] == ("cn_id", "order_id") and orders["company_settings"] == ("key",)


def test_it_only_reads(sb):
    backup.build_backup(sb)
    assert sb.writes == []


def test_a_failing_table_stops_the_backup_instead_of_skipping_it(sb):
    sb.fail_on = "receipts"
    with pytest.raises(RuntimeError):
        backup.build_backup(sb)


def test_a_part_holds_only_its_tables(sb):
    z, m = _unzip(backup.build_backup(sb, "setup")[0])
    assert set(m["tables"]) == set(backup.PARTS["setup"]) and "orders.json" not in z.namelist() and m["part"] == "setup"


def test_unknown_part_is_refused(sb):
    with pytest.raises(ValueError):
        backup.build_backup(sb, "everything-else")


def test_too_big_for_one_response_is_reported(sb, monkeypatch):
    monkeypatch.setattr(backup, "MAX_ZIP_BYTES", 10)
    with pytest.raises(backup.BackupTooBig):
        backup.build_backup(sb)


def test_file_name_uses_indian_time():
    from datetime import datetime, timezone
    assert backup.file_name("all", datetime(2026, 12, 29, 20, 0, tzinfo=timezone.utc)) == "icestasy-backup-2026-12-30-0130.zip"
    assert backup.file_name("money", datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc)).endswith("-0630-money.zip")


# ── the list must not fall behind the database ─────────────────────
def test_parts_split_the_table_list_exactly():
    flat = [t for names in backup.PARTS.values() for t in names]
    assert sorted(flat) == sorted(backup.BACKUP_TABLES) and len(flat) == len(set(flat))


def test_every_table_a_migration_creates_is_backed_up_or_deliberately_left_out():
    migrations = Path(__file__).resolve().parent.parent / "migrations"
    created = set()
    for f in migrations.glob("*.sql"):
        for name in re.findall(r"create table (?:if not exists )?sales\.([a-z_0-9]+)", f.read_text(), re.I):
            created.add(name)
    missing = []
    for t in sorted(created):
        left_out = t in backup.EXCLUDED_TABLES or any(mk in t for mk in backup.EXCLUDED_SUFFIX_MARKERS) or re.search(r"_\d{8}", t)
        if t not in backup.BACKUP_TABLES and not left_out:
            missing.append(t)
    assert not missing, f"Add to backup.BACKUP_TABLES (and a PART), or to EXCLUDED_TABLES: {missing}"


def test_no_backup_table_is_a_one_off_copy():
    for t in backup.BACKUP_TABLES:
        assert not re.search(r"_\d{8}", t) and not any(mk in t for mk in backup.EXCLUDED_SUFFIX_MARKERS)


# ── the route ──────────────────────────────────────────────────────
def _get(role, url):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update({"user_id": 1, "auth_user_id": "11111111-1111-1111-1111-111111111111", "role": role, "region": "",
                  "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
    return c.get(url)


def test_admin_gets_a_zip_and_it_is_logged(sb):
    r = _get("admin", "/api/admin/backup")
    assert r.status_code == 200 and r.mimetype == "application/zip"
    assert "attachment" in r.headers["Content-Disposition"] and "no-store" in r.headers["Cache-Control"]
    z, m = _unzip(r.data)
    assert m["total_rows"] == 7
    audit = [w for w in sb.writes if w and w[0] == "audit"]
    assert len(audit) == 1 and audit[0][1][0] == "backup_downloaded"
    assert audit[0][2]["detail"]["rows"] == 7 and "Test Cafe" not in json.dumps(audit[0][2])   # counts only, never the data


@pytest.mark.parametrize("role", ["accounts", "manager", "mumbai_head", "salesperson"])
def test_only_the_admin_may_download(sb, role):
    assert _get(role, "/api/admin/backup").status_code == 403
    assert _get(role, "/api/admin/backup?part=money").status_code == 403
    assert _get(role, "/api/admin/backup/status").status_code == 403
    assert not any(w and w[0] == "audit" for w in sb.writes)


def test_a_part_can_be_downloaded(sb):
    r = _get("admin", "/api/admin/backup?part=setup")
    assert r.status_code == 200 and r.headers["Content-Disposition"].endswith('-setup.zip')


def test_a_bad_part_is_a_400_and_not_logged(sb):
    assert _get("admin", "/api/admin/backup?part=nope").status_code == 400
    assert not any(w and w[0] == "audit" for w in sb.writes)


def test_too_big_tells_the_page_to_use_parts(sb, monkeypatch):
    monkeypatch.setattr(backup, "MAX_ZIP_BYTES", 10)
    r = _get("admin", "/api/admin/backup")
    assert r.status_code == 413 and r.get_json()["too_big"] is True and r.get_json()["parts"] == ["orders", "money", "setup"]


def test_a_database_error_gives_a_plain_message_and_no_log(sb):
    sb.fail_on = "receipts"
    r = _get("admin", "/api/admin/backup")
    assert r.status_code == 500 and "Nothing was saved or changed" in r.get_json()["error"]
    assert "database down" not in r.get_data(as_text=True)
    assert not any(w and w[0] == "audit" for w in sb.writes)


# ── status line and Activity wording ───────────────────────────────
def test_status_says_when_the_last_backup_was(sb, monkeypatch):
    monkeypatch.setattr(backup, "last_backup", lambda: {"at": "2026-12-28T10:00:00+00:00", "who": "Test Admin", "part": "all"})
    assert _get("admin", "/api/admin/backup/status").get_json() == {"ok": True, "last": {"at": "2026-12-28T10:00:00+00:00", "who": "Test Admin", "part": "all"}}


def test_last_backup_is_none_when_there_never_was_one(sb):
    assert backup.last_backup() is None


def test_activity_page_words_the_download_plainly():
    d = audit_viewer.describe({"action": "backup_downloaded", "entity": "backup", "detail": {"part": "all", "tables": 33, "rows": 120, "bytes": 5000}})
    assert d["title"] == "Downloaded a data backup" and d["detail"] == "120 rows from 33 tables" and d["kind"] == "action"
    d2 = audit_viewer.describe({"action": "backup_downloaded", "entity": "backup", "detail": {"part": "money", "tables": 10, "rows": 4}})
    assert d2["title"] == "Downloaded a data backup (part: money)"


def test_page_shows_the_backup_card_to_admin_only():
    def page(role):
        c = appmod.app.test_client()
        with c.session_transaction() as s:
            s.update({"user_id": 1, "role": role, "region": "", "login_at": 9e12, "revalidated_at": 9e12, "must_change_password": False})
        return c.get("/").get_data(as_text=True)
    assert 'id="backupBtn"' not in page("accounts") and 'id="backupBtn"' not in page("salesperson")
