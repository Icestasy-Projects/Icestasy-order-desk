"""Past sales from the old workbook, for the Sales MIS Analysis view.

The admin imports a file made by scripts/convert_dms_workbook.py: one JSON array per line, either an
invoice (["i", id, date, business_unit, invoice_no, billing_party, client, rep, billed_by, is_credit, qty, pre_gst, post_gst])
or one of its item lines (["l", invoice_id, flavour, pack, product, qty, amount]). The page sends it in small
chunks. Sending a chunk again replaces what it holds, so a broken upload can simply be repeated; "reset" on the first
chunk empties the history first.

These rows feed reports only. They are not orders: nothing here reaches Tally, payments, stock or the audit trail.
"""
import re
import time
from datetime import date

import order_engine as oe

MAX_CHUNK_ROWS = 6000
BU_PATTERN = re.compile(r"^[A-Za-z][A-Za-z .&'-]* - (B2B|B2C|Agent|Key Agent)$")


class HistoryError(ValueError):
    pass


def _num(v, name, required=False):
    if v is None or v == "":
        if required:
            raise HistoryError(f"{name} is missing")
        return None
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        raise HistoryError(f"{name} is not a number")


def _text(v, limit=200):
    s = None if v is None else str(v).strip()
    return s[:limit] if s else None


def parse_rows(rows) -> tuple:
    """-> (invoices, lines) as dicts ready to insert. Raises HistoryError naming the first bad row."""
    if not isinstance(rows, list) or not rows:
        raise HistoryError("Nothing to import")
    if len(rows) > MAX_CHUNK_ROWS:
        raise HistoryError(f"Send at most {MAX_CHUNK_ROWS} rows at a time")
    invoices, lines, seen = [], [], set()
    for n, r in enumerate(rows, 1):
        try:
            if not isinstance(r, list) or not r:
                raise HistoryError("not a row")
            if r[0] == "i":
                if len(r) != 13:
                    raise HistoryError("an invoice row has 13 fields")
                try:
                    day = date.fromisoformat(str(r[2]))
                except ValueError:
                    raise HistoryError("date must be YYYY-MM-DD")
                bu = _text(r[3])
                if bu and not BU_PATTERN.match(bu):
                    raise HistoryError(f"business unit '{bu}' does not fit '<city> - <B2B|B2C|Agent|Key Agent>'")
                inv_id = int(r[1])
                if inv_id in seen:
                    raise HistoryError("invoice id repeated")
                seen.add(inv_id)
                invoices.append({"id": inv_id, "invoice_date": day.isoformat(), "business_unit": bu,
                                 "invoice_no": _text(r[4], 60), "billing_party": _text(r[5]), "client_name": _text(r[6]),
                                 "rep": _text(r[7], 80), "billed_by": _text(r[8], 80), "is_credit": bool(int(r[9])),
                                 "qty": _num(r[10], "qty"), "pre_gst": _num(r[11], "amount", True), "post_gst": _num(r[12], "amount with GST")})
            elif r[0] == "l":
                if len(r) != 7:
                    raise HistoryError("an item row has 7 fields")
                lines.append({"invoice_id": int(r[1]), "flavour": _text(r[2]), "pack": _text(r[3], 60), "product": _text(r[4], 60),
                              "qty": _num(r[5], "qty"), "amount": _num(r[6], "amount", True)})
            else:
                raise HistoryError("unknown row type")
        except (HistoryError, ValueError, TypeError) as e:
            raise HistoryError(f"Row {n}: {e}")
    return invoices, lines


def import_chunk(rows, reset: bool = False) -> dict:
    invoices, lines = parse_rows(rows)
    ids = {i["id"] for i in invoices}
    stray = sorted({l["invoice_id"] for l in lines} - ids)
    if stray:
        raise HistoryError(f"Item rows point at invoices that are not in the same chunk (first: {stray[0]})")
    _through_cache["at"] = 0.0
    sb = oe._sb()
    if reset:
        sb.schema("sales").from_("history_lines").delete().gt("id", 0).execute()
        sb.schema("sales").from_("history_invoices").delete().gt("id", 0).execute()
    if invoices:
        sb.schema("sales").from_("history_invoices").upsert(invoices, on_conflict="id").execute()
        sb.schema("sales").from_("history_lines").delete().in_("invoice_id", sorted(ids)).execute()
    if lines:
        sb.schema("sales").from_("history_lines").insert(lines).execute()
    _through_cache["at"] = 0.0
    return {"invoices": len(invoices), "lines": len(lines)}


def next_id() -> int:
    rows = oe._sb().schema("sales").from_("history_invoices").select("id").order("id", desc=True).limit(1).execute().data
    return (rows[0]["id"] if rows else 0) + 1


def replace_period(rows, start: str, end: str) -> dict:
    """Load cleaned Tally rows (ids from next_id()): an invoice already held with the same number inside the report's own
    dates is replaced, so loading a month twice, or after the workbook import, never counts anything twice."""
    day0, day1 = date.fromisoformat(start), date.fromisoformat(end)
    invoices, lines = parse_rows(rows) if len(rows) <= MAX_CHUNK_ROWS else _parse_all(rows)
    if any(not (day0 <= date.fromisoformat(i["invoice_date"]) <= day1) for i in invoices):
        raise HistoryError("A voucher is dated outside the report's own period")
    sb = oe._sb()
    numbers = sorted({i["invoice_no"] for i in invoices if i["invoice_no"]})
    removed = 0
    for k in range(0, len(numbers), 100):
        old = (sb.schema("sales").from_("history_invoices").select("id").in_("invoice_no", numbers[k:k + 100])
               .gte("invoice_date", day0.isoformat()).lte("invoice_date", day1.isoformat()).execute().data or [])
        ids = [o["id"] for o in old]
        if ids:
            sb.schema("sales").from_("history_invoices").delete().in_("id", ids).execute()  # item rows go with them
            removed += len(ids)
    for k in range(0, len(invoices), 500):
        sb.schema("sales").from_("history_invoices").insert(invoices[k:k + 500]).execute()
    for k in range(0, len(lines), 1000):
        sb.schema("sales").from_("history_lines").insert(lines[k:k + 1000]).execute()
    _through_cache["at"] = 0.0
    return {"invoices": len(invoices), "lines": len(lines), "replaced": removed}


def _parse_all(rows):
    inv, lin = [], []
    cut = [0]
    for i in range(MAX_CHUNK_ROWS, len(rows), MAX_CHUNK_ROWS):
        while i < len(rows) and rows[i][0] != "i":
            i += 1
        cut.append(i)
    cut.append(len(rows))
    for a, b in zip(cut, cut[1:]):
        if a < b:
            x, y = parse_rows(rows[a:b])
            inv += x
            lin += y
    return inv, lin


def status() -> dict:
    sb = oe._sb()
    first = sb.schema("sales").from_("history_invoices").select("invoice_date").order("invoice_date").limit(1).execute().data
    last = sb.schema("sales").from_("history_invoices").select("invoice_date, imported_at").order("invoice_date", desc=True).limit(1).execute().data
    n = sb.schema("sales").from_("history_invoices").select("id", count="exact").limit(1).execute().count
    return {"invoices": n or 0, "first": first[0]["invoice_date"] if first else None,
            "last": last[0]["invoice_date"] if last else None, "imported_at": last[0]["imported_at"] if last else None}


_through_cache = {"at": 0.0, "value": None}


def history_through():
    """The last day the imported history covers; live orders count only after it. None when nothing is imported.
    Remembered for a minute: one report asks three times."""
    if time.time() - _through_cache["at"] < 60:
        return _through_cache["value"]
    rows = (oe._sb().schema("sales").from_("history_invoices").select("invoice_date")
            .order("invoice_date", desc=True).limit(1).execute().data)
    _through_cache.update(at=time.time(), value=date.fromisoformat(rows[0]["invoice_date"]) if rows else None)
    return _through_cache["value"]
