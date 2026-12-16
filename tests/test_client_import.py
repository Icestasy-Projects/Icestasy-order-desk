import io
import os
import sys
from pathlib import Path

import pytest

for k, v in {"SECRET_KEY": "t", "SUPABASE_URL": "https://example.supabase.co",
             "SUPABASE_ANON_KEY": "x", "SUPABASE_SERVICE_KEY": "x"}.items():
    os.environ.setdefault(k, v)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import client_import as ci  # noqa: E402

HEADER = "Business Name,Phone,GSTIN,FSSAI No,Client Type,Address Line 1,Locality,State,Pincode,Credit Days\n"


def csv_bytes(*lines):
    return (HEADER + "\n".join(lines) + "\n").encode()


# ---- fake supabase ----------------------------------------------------------
class Res:
    def __init__(self, data): self.data = data


class Q:
    def __init__(self, db, table):
        self.db, self.table, self._f, self._ins, self._rng = db, table, [], None, None

    def select(self, *_a): return self
    def eq(self, c, v): self._f.append((c, v)); return self
    def order(self, *_a): return self
    def range(self, s, e): self._rng = (s, e); return self
    def insert(self, rows): self._ins = rows; return self

    def execute(self):
        tbl = self.db.tables.setdefault(self.table, [])
        if self._ins is not None:
            batch = self._ins if isinstance(self._ins, list) else [self._ins]
            if self.db.fail_bulk_once and len(batch) > 1 and self.table == "clients":
                self.db.fail_bulk_once = False
                raise Exception("duplicate key value violates unique constraint (23505)")
            if self.table == "addresses" and self.db.fail_addresses:
                raise Exception("address insert boom")
            out = []
            for r in batch:
                r = dict(r)
                if self.table == "clients":
                    phones = {x["primary_contact_phone"] for x in tbl}
                    if r["primary_contact_phone"] in phones:
                        raise Exception("duplicate key value violates unique constraint idx_clients_unique_phone")
                    r["id"] = len(tbl) + 100
                tbl.append(r); out.append(r)
            return Res(out)
        rows = [r for r in tbl if all(str(r.get(c)) == str(v) for c, v in self._f)]
        if self._rng:
            rows = rows[self._rng[0]:self._rng[1] + 1]
        return Res(rows)


class FakeSB:
    def __init__(self, clients=()):
        self.tables = {"clients": [dict(c, status="active") for c in clients]}
        self.fail_bulk_once = False
        self.fail_addresses = False
    def schema(self, _): return self
    def from_(self, t): return Q(self, t)


# ---- parsing & validation ---------------------------------------------------
def test_csv_parse_maps_headers_and_skips_blank_rows():
    rows = ci.parse_file("x.csv", csv_bytes("Cafe One,98765 43210,,,,,,,,", ",,,,,,,,,", "Cafe Two,9123456780,,,,,,,,"))
    assert [r[0] for r in rows] == [2, 4]
    assert rows[0][1]["business_name"] == "Cafe One"


def test_xlsx_parse_handles_numeric_phone_cells():
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active
    ws.append(["Business Name", "Mobile"]); ws.append(["Cafe X", 9876543210.0])
    buf = io.BytesIO(); wb.save(buf)
    rows = ci.parse_file("c.xlsx", buf.getvalue())
    assert rows[0][1]["primary_contact_phone"] == "9876543210"


def test_missing_required_column_is_a_clear_error():
    with pytest.raises(ValueError, match="Phone"):
        ci.parse_file("x.csv", b"Business Name,GSTIN\nCafe,\n")


def test_bad_extension_and_oversize_and_too_many_rows():
    with pytest.raises(ValueError):
        ci.parse_file("x.pdf", b"x")
    with pytest.raises(ValueError, match="large"):
        ci.parse_file("x.csv", b"a" * (ci.MAX_BYTES + 1))
    many = "\n".join(f"C{i},98{i:08d},,,,,,,," for i in range(ci.MAX_ROWS + 1))
    with pytest.raises(ValueError, match="Too many"):
        ci.parse_file("x.csv", (HEADER + many).encode())


def raw(**kw):
    base = {f: "" for f in ci.FIELDS}
    base.update(business_name="Cafe", primary_contact_phone="9876543210")
    base.update(kw)
    return base


def test_phone_normalisation_and_errors():
    assert ci.normalize_row(raw(primary_contact_phone="+91 98765-43210"))[0]["primary_contact_phone"] == "9876543210"
    assert ci.normalize_row(raw(primary_contact_phone="09876543210"))[0]["primary_contact_phone"] == "9876543210"
    assert ci.normalize_row(raw(primary_contact_phone="12345"))[1]


def test_field_validation():
    assert not ci.normalize_row(raw(gstin="27AAECI1609N1ZE"))[1]
    assert ci.normalize_row(raw(gstin="27AAECI1609N1"))[1]
    assert ci.normalize_row(raw(fssai_no="123"))[1]
    assert ci.normalize_row(raw(email="nope"))[1]
    assert ci.normalize_row(raw(client_type="retail"))[1]           # DB enum has no retail
    assert ci.normalize_row(raw(default_payment_mode="cash"))[1]
    assert ci.normalize_row(raw(credit_terms_days="-1"))[1]
    clean, errs = ci.normalize_row(raw(client_type="", default_payment_mode="", credit_terms_days="30"))
    assert not errs and clean["client_type"] == "horeca" and clean["default_payment_mode"] == "advance" \
        and clean["credit_terms_days"] == 30


def test_address_rules():
    ok = dict(address_line1="12 MG Road", address_locality="Andheri", address_state="Maharashtra", address_pincode="400058")
    assert not ci.normalize_row(raw(**ok))[1]
    assert any("Incomplete" in e for e in ci.normalize_row(raw(address_line1="12 MG Road"))[1])
    assert ci.normalize_row(raw(**{**ok, "address_pincode": "4000"}))[1]
    assert ci.normalize_row(raw(**{**ok, "address_state": "Atlantis"}))[1]


# ---- preview ----------------------------------------------------------------
def existing():
    return FakeSB([{"business_name": "Old Cafe", "primary_contact_phone": "9000000001",
                    "gstin": "27AAECI1609N1ZE", "fssai_no": "11519005000191"}])


def test_preview_classifies_rows_without_writing():
    sb = existing()
    content = csv_bytes(
        "New Cafe,9111111111,,,,,,,,",          # new
        "Old Cafe,9222222222,,,,,,,,",          # duplicate name
        "Other,+91 90000-00001,,,,,,,,",        # duplicate phone (formatted differently)
        "Third,9333333333,27AAECI1609N1ZE,,,,,,,",  # duplicate GSTIN
        "new cafe,9444444444,,,,,,,,",          # duplicate of an earlier row in the file (name)
        "Bad,123,,,,,,,,",                      # invalid
    )
    out = ci.preview_import("c.csv", content, sb)
    assert [r["status"] for r in out["rows"]] == ["new", "duplicate", "duplicate", "duplicate", "duplicate", "invalid"]
    assert (out["new"], out["duplicate"], out["invalid"]) == (1, 4, 1)
    assert "data" in out["rows"][0] and "data" not in out["rows"][1]
    assert len(sb.tables["clients"]) == 1            # nothing was written


# ---- commit -----------------------------------------------------------------
def rows_for(*names, start=2):
    return [{"row": start + i, "data": ci.normalize_row(raw(business_name=n, primary_contact_phone=f"91000000{i:02d}"))[0]}
            for i, n in enumerate(names)]


def test_commit_creates_clients_and_addresses():
    sb = FakeSB()
    rs = rows_for("A", "B")
    rs[0]["data"].update(address_line1="1 Road", address_locality="Andheri", address_state="Maharashtra", address_pincode="400058")
    out = ci.commit_batch(rs, registered_by=7, sb=sb)
    assert out["created"] == 2 and out["failed"] == 0
    assert len(sb.tables["clients"]) == 2 and sb.tables["clients"][0]["registered_by"] == 7
    assert sb.tables["clients"][0]["gst_status"] == "unregistered"
    addr = sb.tables["addresses"]
    assert len(addr) == 1 and addr[0]["state_code"] == "27" and addr[0]["is_default"] is True


def test_retrying_a_batch_never_double_adds():
    sb = FakeSB()
    rs = rows_for("A", "B")
    ci.commit_batch(rs, 1, sb)
    again = ci.commit_batch(rs, 1, sb)
    assert again["created"] == 0 and again["skipped"] == 2
    assert len(sb.tables["clients"]) == 2


def test_bulk_failure_falls_back_to_row_by_row():
    sb = FakeSB(); sb.fail_bulk_once = True
    out = ci.commit_batch(rows_for("A", "B", "C"), 1, sb)
    assert out["created"] == 3 and len(sb.tables["clients"]) == 3


def test_address_failure_keeps_the_client_and_reports_it():
    sb = FakeSB(); sb.fail_addresses = True
    rs = rows_for("A")
    rs[0]["data"].update(address_line1="1 Road", address_locality="Andheri", address_state="Maharashtra", address_pincode="400058")
    out = ci.commit_batch(rs, 1, sb)
    assert out["created"] == 1
    assert "address failed" in out["results"][0]["reason"]


def test_commit_revalidates_and_enforces_batch_limit():
    sb = FakeSB()
    bad = [{"row": 2, "data": raw(business_name="", primary_contact_phone="1")}]
    out = ci.commit_batch(bad, 1, sb)
    assert out["failed"] == 1 and out["created"] == 0 and not sb.tables["clients"]
    with pytest.raises(ValueError):
        ci.commit_batch([], 1, sb)
    with pytest.raises(ValueError):
        ci.commit_batch(rows_for(*[f"N{i}" for i in range(ci.MAX_BATCH + 1)]), 1, sb)


# ---- routes -----------------------------------------------------------------
def test_routes_require_admin_and_template_downloads():
    import app as appmod
    c = appmod.app.test_client()
    for path, method in (("/api/admin/clients/import/template", "get"),
                         ("/api/admin/clients/import/preview", "post"),
                         ("/api/admin/clients/import/commit", "post")):
        with c.session_transaction() as s:
            s.clear(); s["user_id"] = 1; s["role"] = "salesperson"
            s["revalidated_at"] = 9e12; s["login_at"] = 9e12
        assert getattr(c, method)(path).status_code == 403
    with c.session_transaction() as s:
        s["role"] = "admin"
    r = c.get("/api/admin/clients/import/template")
    assert r.status_code == 200 and r.data[:2] == b"PK"      # an xlsx (zip) file
