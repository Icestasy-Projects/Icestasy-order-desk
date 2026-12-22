"""Bulk client import: parse an Excel/CSV file, validate and de-duplicate it, then insert in batches.

Flow (see the /api/admin/clients/import/* routes):
  1. preview_import(file)  -> classifies every row as new / duplicate / invalid. Writes nothing.
  2. The browser sends the 'new' rows back in batches of <= IMPORT_BATCH_SIZE to commit_batch(),
     so no single request does more than a few DB calls (Vercel serverless time limit).
  3. commit_batch() re-validates and re-checks duplicates against the database (never trusts the
     browser), so a retried batch simply reports its rows as duplicates instead of double-adding.

The database also enforces unique (lower(trim(business_name))) and unique phone among active
clients, so a race can never create duplicates; if a bulk insert trips on that, the batch falls
back to row-by-row inserts so one bad row cannot sink the rest.
"""
import csv
import io
import re

from order_engine import _fetch_all_pages, _sb, _state_code_for, city_for_place, clears_clients_cache

MAX_ROWS = 2000
MAX_BYTES = 2 * 1024 * 1024
IMPORT_BATCH_SIZE = 50      # what the browser uses
MAX_BATCH = 100             # what the server accepts

# canonical field -> accepted header spellings (normalised: lowercase, letters/digits only, spaces)
HEADER_ALIASES = {
    "business_name": ["business name", "business", "client", "client name", "name", "company"],
    "primary_contact_phone": ["phone", "phone number", "mobile", "mobile number", "contact phone",
                              "primary contact phone", "contact number"],
    "primary_contact_name": ["contact name", "contact person", "contact", "primary contact name"],
    "email": ["email", "email id", "e mail"],
    "gstin": ["gstin", "gst", "gst no", "gst number"],
    "fssai_no": ["fssai", "fssai no", "fssai number", "fssai license"],
    "client_type": ["client type", "type"],
    "city": ["city"],
    "default_payment_mode": ["payment mode", "default payment mode", "payment"],
    "credit_terms_days": ["credit days", "credit terms days", "credit terms", "credit period"],
    "address_line1": ["address", "address line 1", "address line1", "line 1", "line1"],
    "address_line2": ["address line 2", "address line2", "line 2", "line2"],
    "address_locality": ["locality", "area", "address city", "address locality"],
    "address_state": ["state", "address state"],
    "address_pincode": ["pincode", "pin code", "pin", "zip", "postal code"],
    "consignee_name": ["consignee", "consignee name", "ship to"],
}
FIELDS = tuple(HEADER_ALIASES)
REQUIRED_FIELDS = ("business_name", "primary_contact_phone")
TEMPLATE_HEADERS = {
    "business_name": "Business Name", "primary_contact_phone": "Phone",
    "primary_contact_name": "Contact Name", "email": "Email", "gstin": "GSTIN",
    "fssai_no": "FSSAI No", "client_type": "Client Type", "city": "City",
    "default_payment_mode": "Payment Mode", "credit_terms_days": "Credit Days",
    "address_line1": "Address Line 1", "address_line2": "Address Line 2",
    "address_locality": "Locality", "address_state": "State", "address_pincode": "Pincode",
    "consignee_name": "Consignee Name",
}

_GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ADDRESS_FIELDS = ("address_line1", "address_locality", "address_state", "address_pincode")


def _norm_header(h) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(h or "").lower()).strip()


_HEADER_LOOKUP = {_norm_header(alias): field
                  for field, aliases in HEADER_ALIASES.items()
                  for alias in aliases + [field.replace("_", " ")]}


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():      # Excel stores 9876543210 as a float
        value = int(value)
    return re.sub(r"\s+", " ", str(value)).strip()


# ── parsing ──────────────────────────────────────────────────────────────────

def parse_file(filename: str, content: bytes) -> list:
    """Return [(excel_row_number, {canonical_field: text}), ...] for non-empty data rows."""
    if len(content) > MAX_BYTES:
        raise ValueError(f"File is too large (max {MAX_BYTES // (1024 * 1024)} MB)")
    name = (filename or "").lower()
    if name.endswith(".xlsx") or name.endswith(".xlsm"):
        raw_rows = _read_xlsx(content)
    elif name.endswith(".csv"):
        raw_rows = _read_csv(content)
    else:
        raise ValueError("Upload an .xlsx or .csv file")
    if not raw_rows:
        raise ValueError("The file is empty")

    header_rownum, header = raw_rows[0]
    mapping = {}                      # column index -> canonical field
    for idx, h in enumerate(header):
        field = _HEADER_LOOKUP.get(_norm_header(h))
        if field and field not in mapping.values():
            mapping[idx] = field
    missing = [TEMPLATE_HEADERS[f] for f in REQUIRED_FIELDS if f not in mapping.values()]
    if missing:
        raise ValueError("Missing required column(s): " + ", ".join(missing)
                         + ". Download the template to see the expected headers.")

    out = []
    for rownum, cells in raw_rows[1:]:
        rec = {f: "" for f in FIELDS}
        for idx, field in mapping.items():
            if idx < len(cells):
                rec[field] = _cell_text(cells[idx])
        if any(rec.values()):
            out.append((rownum, rec))
    if len(out) > MAX_ROWS:
        raise ValueError(f"Too many rows ({len(out)}). Split the file into parts of at most {MAX_ROWS}.")
    if not out:
        raise ValueError("No data rows found under the header row")
    return out


def _read_xlsx(content: bytes) -> list:
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    return [(i, list(row)) for i, row in enumerate(ws.iter_rows(values_only=True), start=1)]


def _read_csv(content: bytes) -> list:
    text = content.decode("utf-8-sig", errors="replace")
    return [(i, row) for i, row in enumerate(csv.reader(io.StringIO(text)), start=1)]


# ── validation ───────────────────────────────────────────────────────────────

def normalize_row(raw: dict) -> tuple:
    """Validate one row given canonical-field text values. Returns (clean_dict, [errors])."""
    errors = []
    g = lambda k: _cell_text(raw.get(k))          # noqa: E731
    clean = {}

    name = g("business_name")
    if not name:
        errors.append("Business name is required")
    elif len(name) > 200:
        errors.append("Business name is too long")
    clean["business_name"] = name

    digits = re.sub(r"\D", "", g("primary_contact_phone"))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not digits:
        errors.append("Phone is required")
    elif len(digits) != 10:
        errors.append("Phone must be 10 digits (after removing +91 / 0)")
    clean["primary_contact_phone"] = digits

    gstin = re.sub(r"\s", "", g("gstin")).upper()
    if gstin and not _GSTIN_RE.match(gstin):
        errors.append("GSTIN is not in a valid format")
    clean["gstin"] = gstin

    fssai = re.sub(r"\D", "", g("fssai_no"))
    if g("fssai_no") and len(fssai) != 14:
        errors.append("FSSAI number must be 14 digits")
    clean["fssai_no"] = fssai if len(fssai) == 14 else ""

    email = g("email").lower()
    if email and not _EMAIL_RE.match(email):
        errors.append("Email is not valid")
    clean["email"] = email

    ctype = g("client_type").lower() or "horeca"
    if ctype not in ("horeca", "distributor"):
        errors.append("Client type must be HoReCa or Distributor")
    clean["client_type"] = ctype

    pay = g("default_payment_mode").lower() or "advance"
    if pay not in ("advance", "invoice"):
        errors.append("Payment mode must be advance or invoice")
    clean["default_payment_mode"] = pay

    credit_raw = g("credit_terms_days")
    credit = 0
    if credit_raw:
        if not credit_raw.isdigit() or int(credit_raw) > 365:
            errors.append("Credit days must be a whole number from 0 to 365")
        else:
            credit = int(credit_raw)
    clean["credit_terms_days"] = credit

    clean["primary_contact_name"] = g("primary_contact_name")
    clean["city"] = g("city")
    clean["consignee_name"] = g("consignee_name")

    addr = {k: g(k) for k in _ADDRESS_FIELDS}
    clean.update(addr)
    clean["address_line2"] = g("address_line2")
    if any(addr.values()):
        absent = [k.replace("address_", "").replace("line1", "address line") for k in _ADDRESS_FIELDS if not addr[k]]
        if absent:
            errors.append("Incomplete address, missing: " + ", ".join(absent))
        else:
            if not re.fullmatch(r"\d{6}", addr["address_pincode"]):
                errors.append("Pincode must be 6 digits")
            if _state_code_for(addr["address_state"]) == "00":
                errors.append(f"Unrecognised state '{addr['address_state']}'")
    return clean, errors


# ── duplicate detection ──────────────────────────────────────────────────────

def _name_key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _phone_key(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")[-10:]


class ExistingIndex:
    """Active clients' names, phones, GSTINs and FSSAI numbers, for duplicate checks."""

    def __init__(self, rows=()):
        self.names, self.phones, self.gstins, self.fssai = {}, {}, {}, {}
        for r in rows:
            self.add(r.get("business_name"), r.get("primary_contact_phone"),
                     r.get("gstin"), r.get("fssai_no"))

    def add(self, name, phone, gstin, fssai):
        label = name or "existing client"
        if _name_key(name):
            self.names.setdefault(_name_key(name), label)
        if _phone_key(phone):
            self.phones.setdefault(_phone_key(phone), label)
        if gstin:
            self.gstins.setdefault(str(gstin).strip().upper(), label)
        if fssai:
            self.fssai.setdefault(re.sub(r"\D", "", str(fssai)), label)

    def duplicate_of(self, clean: dict):
        """Reason string if this row matches an existing/earlier client, else None."""
        if clean["gstin"] and clean["gstin"] in self.gstins:
            return f"GSTIN already used by {self.gstins[clean['gstin']]}"
        if clean["fssai_no"] and clean["fssai_no"] in self.fssai:
            return f"FSSAI No already used by {self.fssai[clean['fssai_no']]}"
        if _phone_key(clean["primary_contact_phone"]) in self.phones:
            return f"Phone already used by {self.phones[_phone_key(clean['primary_contact_phone'])]}"
        if _name_key(clean["business_name"]) in self.names:
            return f"Name already exists: {self.names[_name_key(clean['business_name'])]}"
        return None

    def remember(self, clean: dict):
        self.add(clean["business_name"], clean["primary_contact_phone"], clean["gstin"], clean["fssai_no"])


def load_existing_index(sb=None) -> ExistingIndex:
    sb = sb or _sb()
    rows = _fetch_all_pages(lambda s, e: (
        sb.schema("sales").from_("clients")
        .select("business_name, gstin, fssai_no, primary_contact_phone")
        .eq("status", "active").order("id").range(s, e)))
    return ExistingIndex(rows)


# ── preview (writes nothing) ─────────────────────────────────────────────────

def preview_import(filename: str, content: bytes, sb=None) -> dict:
    parsed = parse_file(filename, content)
    index = load_existing_index(sb)
    rows, counts = [], {"new": 0, "duplicate": 0, "invalid": 0}
    for rownum, raw in parsed:
        clean, errors = normalize_row(raw)
        if errors:
            status, reasons = "invalid", errors
        else:
            dup = index.duplicate_of(clean)
            if dup:
                status, reasons = "duplicate", [dup]
            else:
                status, reasons = "new", []
                index.remember(clean)       # later rows in the same file that repeat this one are duplicates
        counts[status] += 1
        item = {"row": rownum, "status": status, "name": clean.get("business_name") or raw.get("business_name", ""),
                "reasons": reasons}
        if status == "new":
            item["data"] = clean
        rows.append(item)
    return {"total": len(rows), **counts, "rows": rows, "batch_size": IMPORT_BATCH_SIZE}


# ── commit (one batch) ───────────────────────────────────────────────────────

def _client_row(clean: dict, registered_by: int) -> dict:
    return {
        "business_name": clean["business_name"],
        "client_type": clean["client_type"],
        "is_roi_dealer": False,
        "gstin": clean["gstin"] or None,
        "gst_status": "registered" if clean["gstin"] else "unregistered",
        "fssai_no": clean["fssai_no"] or None,
        "primary_contact_name": clean["primary_contact_name"] or None,
        "primary_contact_phone": clean["primary_contact_phone"],
        "email": clean["email"] or None,
        "credit_terms_days": clean["credit_terms_days"],
        "default_payment_mode": clean["default_payment_mode"],
        "status": "active",
        "registered_by": registered_by,
        "city": clean["city"] or None,
    }


def _address_row(client_id: int, clean: dict):
    if not clean.get("address_line1"):
        return None
    locality = clean["address_locality"]
    return {
        "client_id": client_id, "address_type": "shipping",
        "consignee_name": clean["consignee_name"] or None,
        "gstin": clean["gstin"] or None,
        "line1": clean["address_line1"], "line2": clean["address_line2"] or None,
        "city": city_for_place(locality), "locality": locality,
        "state": clean["address_state"], "state_code": _state_code_for(clean["address_state"]),
        "pincode": clean["address_pincode"], "is_default": True,
    }


def _err_text(e) -> str:
    return (str(e) or e.__class__.__name__)[:200]


@clears_clients_cache
def commit_batch(rows: list, registered_by: int, sb=None) -> dict:
    """rows: [{"row": <excel row>, "data": {canonical fields}}], at most MAX_BATCH."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("No rows to import")
    if len(rows) > MAX_BATCH:
        raise ValueError(f"Send at most {MAX_BATCH} rows per batch")
    sb = sb or _sb()
    index = load_existing_index(sb)

    results, todo = [], []
    for item in rows:
        rownum = item.get("row")
        clean, errors = normalize_row(item.get("data") or {})
        if errors:
            results.append({"row": rownum, "name": clean.get("business_name", ""), "status": "failed",
                            "reason": "; ".join(errors)})
            continue
        dup = index.duplicate_of(clean)
        if dup:
            results.append({"row": rownum, "name": clean["business_name"], "status": "skipped", "reason": dup})
            continue
        index.remember(clean)
        todo.append((rownum, clean))

    created = _insert_clients(sb, todo, registered_by, results)
    return {"results": results, "created": created,
            "skipped": sum(1 for r in results if r["status"] == "skipped"),
            "failed": sum(1 for r in results if r["status"] == "failed")}


def _insert_clients(sb, todo: list, registered_by: int, results: list) -> int:
    if not todo:
        return 0
    inserted = []                       # [(rownum, clean, client_id)]
    try:
        res = sb.schema("sales").from_("clients").insert(
            [_client_row(c, registered_by) for _, c in todo]).execute()
        by_phone = {_phone_key(r["primary_contact_phone"]): r["id"] for r in res.data}
        for rownum, clean in todo:
            cid = by_phone.get(_phone_key(clean["primary_contact_phone"]))
            if cid is None:
                results.append({"row": rownum, "name": clean["business_name"], "status": "failed",
                                "reason": "Inserted but the new id could not be matched"})
            else:
                inserted.append((rownum, clean, cid))
    except Exception:
        # A uniqueness race (or one bad value) failed the whole bulk insert: retry one by one.
        for rownum, clean in todo:
            try:
                r = sb.schema("sales").from_("clients").insert(_client_row(clean, registered_by)).execute()
                inserted.append((rownum, clean, r.data[0]["id"]))
            except Exception as e:
                results.append({"row": rownum, "name": clean["business_name"], "status": "failed",
                                "reason": _err_text(e)})

    addr_rows = [(rownum, clean, _address_row(cid, clean)) for rownum, clean, cid in inserted]
    addr_rows = [(n, c, a) for n, c, a in addr_rows if a]
    addr_failed = {}
    if addr_rows:
        try:
            sb.schema("sales").from_("addresses").insert([a for _, _, a in addr_rows]).execute()
        except Exception as e:
            for n, _, a in addr_rows:
                addr_failed[n] = _err_text(e)
    for rownum, clean, _cid in inserted:
        note = addr_failed.get(rownum)
        results.append({"row": rownum, "name": clean["business_name"], "status": "created",
                        "reason": f"Client added but the address failed: {note}" if note else ""})
    return len(inserted)


# ── template ─────────────────────────────────────────────────────────────────

def build_template_workbook() -> io.BytesIO:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Clients"
    ws.append([TEMPLATE_HEADERS[f] for f in FIELDS])
    for c in ws[1]:
        c.font = Font(bold=True)
    info = wb.create_sheet("Instructions")
    for line in [
        ["Fill one client per row on the 'Clients' sheet, starting under the header row. Do not rename the headers."],
        [f"Required: Business Name, Phone. Max {MAX_ROWS} rows per file."],
        ["Phone: 10 digits (+91 / leading 0 is removed). GSTIN: 15 characters. FSSAI: 14 digits."],
        ["Client Type: HoReCa (default) or Distributor. Payment Mode: advance (default) or invoice."],
        ["Credit Days: a whole number 0-365."],
        ["Address is optional, but if you fill any of Address Line 1, Locality, State, Pincode, fill all four."],
        ["State must be a real Indian state (e.g. Maharashtra): it decides CGST/SGST vs IGST on invoices."],
        ["You get a preview first. Duplicates (same phone, name, GSTIN or FSSAI) are skipped, never overwritten."],
    ]:
        info.append(line)
    info.column_dimensions["A"].width = 110
    for i in range(1, len(FIELDS) + 1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = 22
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
