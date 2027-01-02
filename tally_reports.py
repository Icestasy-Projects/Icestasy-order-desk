"""Clean the raw Tally reports into past-sales rows (Sales Register, Credit Note Register) and into opening-balance
rows (Pending Bills), so nobody has to tidy them by hand any more.

The registers are Tally's own Excel exports: company name and address at the top, a title and period, then per voucher
one row with the party, consignee, voucher number, quantity and value, followed by one row per item ("Flavour - Bulk").
What the old workbook added by hand, this fills in from Order Desk's client list: the Tally party name is the client's
business name, so the business unit comes from the client. Anything that does not match is listed, never guessed.

Nothing here reads or writes the database: `sales_history_rows` takes the clients as arguments. The routes in app.py do
the fetching and writing. The rows come out in the same format as the Past sales import (see sales_history.py).
"""
import io
import re
from datetime import date, datetime, timedelta

PACKS = {"bulk": "4L Bulk", "4 ltrs": "4L Bulk", "4 ltr": "4L Bulk", "12 square": "12 Cups", "12 pack": "12 Cups"}
CANCELLED = "cancelled"
MAX_BYTES = 4_000_000
_PERIOD = re.compile(r"(\d{1,2}-[A-Za-z]{3}-\d{2,4})\s+to\s+(\d{1,2}-[A-Za-z]{3}-\d{2,4})")


class ReportError(ValueError):
    pass


def norm(s) -> str:
    """Names are matched ignoring case, spacing and punctuation, the same way everywhere else in the app."""
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def _day(text) -> date:
    for fmt in ("%d-%b-%y", "%d-%b-%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            pass
    raise ReportError(f"Cannot read the date '{text}'")


def _num(v) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def _rows(data: bytes):
    if len(data) > MAX_BYTES:
        raise ReportError("This file is too big to upload (over 4 MB). Export one month at a time.")
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise ReportError("This is not an Excel (.xlsx) file")
    return [tuple(r) for r in wb.worksheets[0].iter_rows(values_only=True)]


def read_report(data: bytes, filename: str = "") -> dict:
    """-> {kind: 'sales'|'credit'|'pending', ...}. Raises ReportError naming what is wrong."""
    rows = _rows(data)
    if not rows:
        raise ReportError("The file is empty")
    first = [str(c).strip() for c in rows[0] if c not in (None, "")]
    if first and first[0].lower() == "group :" or any(str(c).strip().lower() == "pending bills" for r in rows[:3] for c in r if c):
        return read_pending(rows)
    hi = next((i for i, r in enumerate(rows[:30]) if r and str(r[0]).strip() == "Date" and str(r[1] or "").strip() == "Particulars"), None)
    if hi is None:
        raise ReportError("This does not look like a Tally Sales Register, Credit Note Register or Pending Bills report")
    title = " ".join(str(c) for r in rows[:hi] for c in r if c).lower()
    kind = "credit" if "credit note" in title else "sales"
    period = next((_PERIOD.search(str(c)) for r in rows[:hi] for c in r[:1] if c and _PERIOD.search(str(c))), None)
    if not period:
        raise ReportError("The period line (for example 1-Dec-26 to 31-Dec-26) is missing")
    return {"kind": kind, "company": str(rows[0][0] or "").strip(), "start": _day(period.group(1)), "end": _day(period.group(2)),
            "vouchers": _vouchers(rows, hi), "grand_total": _grand_total(rows, hi), "filename": filename}


def _vouchers(rows, hi):
    out, cur = [], None
    for r in rows[hi + 1:]:
        r = tuple(r) + (None,) * (16 - len(r))
        if str(r[1] or "").strip().lower() == "grand total":
            break
        if isinstance(r[0], (datetime, date)):
            cur = {"date": r[0].date() if isinstance(r[0], datetime) else r[0], "party": str(r[1] or "").strip(),
                   "consignee": str(r[2] or "").strip(), "type": str(r[4] or "").strip(), "no": str(r[5] or "").strip(),
                   "ref": str(r[6] or "").strip(), "qty": r[7], "value": r[10], "gross": r[11], "lines": []}
            out.append(cur)
        elif cur is not None and r[1] not in (None, ""):
            cur["lines"].append({"item": str(r[1]).strip(), "qty": _num(r[7]), "value": _num(r[10])})
    return out


def _grand_total(rows, hi):
    for r in rows[hi + 1:]:
        r = tuple(r) + (None,) * 12
        if str(r[1] or "").strip().lower() == "grand total":
            return {"qty": _num(r[7]), "value": _num(r[10]), "gross": _num(r[11])}
    return None


def _amount(v) -> float:
    """Tally writes an amount as a number, or as text such as '630.00 Dr' / '630.00 Cr' (Cr = on account, so negative)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    m = re.match(r"^\s*(-?[\d,]*\.?\d+)\s*(Dr|Cr)?\s*$", str(v or ""), re.I)
    if not m:
        return 0.0
    x = float(m.group(1).replace(",", ""))
    return -x if (m.group(2) or "").lower() == "cr" else x


# The voucher series in front of Tally's number (BU12/26-27/1749 -> BU) says which Tally company a bill belongs to.
SERIES_COMPANY = {"BU": "Bengaluru", "DEL": "Delhi", "HYD": "Hyderabad", "MU": "Maharashtra", "PU": "Maharashtra", "IP": "Maharashtra"}


def pending_company(bills: list) -> str:
    """The Tally company a Pending Bills file is for: the series that most of its money sits under. A series that
    is not in the list above is used as written, so a new company still gets its own name."""
    weight = {}
    for b in bills:
        m = re.match(r"^([A-Za-z]+)\d", b.get("ref_no") or "")
        if m:
            k = m.group(1).upper()
            weight[k] = weight.get(k, 0.0) + abs(b["pending"])
    if not weight:
        raise ReportError("Cannot tell which Tally company these Pending Bills are for (no voucher numbers found)")
    top = max(weight, key=weight.get)
    return SERIES_COMPANY.get(top, top)


def read_pending(rows) -> dict:
    """Tally 'Sundry Debtors / Pending Bills': a party row, its bills, then the party's total."""
    period = next((_PERIOD.search(str(c)) for r in rows[:3] for c in r if c and _PERIOD.search(str(c))), None)
    if not period:
        raise ReportError("The period line is missing from the Pending Bills report")
    parties, bills, grand = [], [], None
    current = None
    blank = lambda v: v in (None, "")
    hi = next((i for i, r in enumerate(rows[:10]) if str(r[0] or "").strip() == "Date"), 3)
    for r in rows[hi + 2:]:
        r = tuple(r) + (None,) * 7
        if str(r[2] or "").strip() and blank(r[0]) and blank(r[3]) and blank(r[4]):
            current = {"name": str(r[2]).strip(), "pending": 0.0, "bills": 0, "listed": 0.0, "subtotal": None}
            parties.append(current)
        elif isinstance(r[0], (datetime, date)) and current:
            amt = _amount(r[4])
            current["listed"] = round(current["listed"] + amt, 2)
            current["bills"] += 1
            bills.append({"party": current["name"], "ref_no": str(r[1] or "").strip(), "date": r[0].date() if isinstance(r[0], datetime) else r[0],
                          "pending": round(amt, 2)})
        elif blank(r[0]) and blank(r[1]) and blank(r[2]) and r[4] is not None:
            # the party's own total (it can be lower than its listed bills: money received on account is not listed),
            # or, after the last party, the report's Grand Total
            if current:
                current["subtotal"], current = round(_amount(r[4]), 2), None
            else:
                grand = round(_amount(r[4]), 2)
    for p in parties:
        p["pending"] = p["listed"] if p["subtotal"] is None else p["subtotal"]
        if p["bills"] and abs(p["pending"] - p["listed"]) > 0.005:       # keep bill detail and make the party add up
            bills.append({"party": p["name"], "ref_no": "On account", "date": None, "pending": round(p["pending"] - p["listed"], 2)})
    parties = [p for p in parties if p["bills"]]
    total = round(sum(p["pending"] for p in parties), 2)
    return {"kind": "pending", "company": pending_company(bills), "start": _day(period.group(1)), "end": _day(period.group(2)),
            "parties": parties, "bills": bills, "grand_total": grand,
            "tie_out": None if grand is None else {"report": grand, "cleaned": total, "ok": abs(grand - total) < 1.0}}


# ── cleaning ───────────────────────────────────────────────────────────────────────────────────────────────

def split_item(text: str) -> tuple:
    """'Dakkhan Sitaphal - Bulk' -> ('Dakkhan Sitaphal', '4L Bulk'). Odd spacing is tidied."""
    text = " ".join(str(text).split())
    m = re.match(r"(.*?)\s+-\s*([^-]+)$", text)            # "Flavour - Bulk" and the typo "Flavour -Bulk"
    flavour, pack = (m.group(1), m.group(2).strip()) if m else (text, "")
    return flavour, PACKS.get(pack.lower(), pack)


def flavour_key(s) -> str:
    """Same flavour whatever the spelling: '&' = 'and', '(Frozen Dessert)' = '(FD)', case and spacing ignored."""
    t = str(s or "").lower().replace("&", " and ").replace("frozen dessert", "fd")
    return re.sub(r"[^a-z0-9]+", "", t)


def company_label(name: str) -> str:
    """'Test Foods Private Limited - Testville' -> 'Test Foods' (how the old workbook names who billed)."""
    name = " ".join(str(name or "").split())
    return re.split(r"\s+(?:Private|Pvt|Limited|Ltd|LLP)\b|\s+-\s+", name, maxsplit=1, flags=re.I)[0][:80]


def outlet_lookup(history: list) -> dict:
    """history: [{billing_party, client_name, rep, invoice_date}] from the imported past sales, newest first.
    -> {normalised party: {"client": outlet name, "rep": salesperson, "several": bool}}.
    The old workbook named the outlet by hand ("Test Cafe - East") where Tally has the billing company
    ("Test Foods Pvt Ltd"). One party that fed several outlets is marked "several": we cannot tell which one."""
    seen = {}
    for h in history:
        k = norm(h.get("billing_party"))
        if not k:
            continue
        e = seen.setdefault(k, {"outlets": {}, "rep": None})
        e["outlets"].setdefault(h.get("client_name"), h.get("rep"))
        e["rep"] = e["rep"] or h.get("rep")
    return {k: {"client": next(iter(e["outlets"])), "rep": e["rep"], "several": len(e["outlets"]) > 1}
            for k, e in seen.items()}


def sales_history_rows(report: dict, clients: list, outlets: dict | None = None, first_id: int = 1, flavours: list | None = None) -> dict:
    """clients: [{business_name, business_unit}]; outlets: outlet_lookup(...) from the past sales already loaded.
    -> {rows (import format), summary, unmatched, several, problems}."""
    by_key = {}
    for c in clients:
        by_key.setdefault(norm(c["business_name"]), c)
    credit_file = report["kind"] == "credit"
    outlets = outlets or {}
    canon = {}
    for n in (flavours or []):
        # the list says "Amrood (Guava/Peru)", Tally and the old workbook say "Amrood": the short spelling is the one in use
        short = re.sub(r"\s*\((?!FD\b|Frozen Dessert\b)[^)]*\)\s*$", "", n).strip() or n
        canon[flavour_key(n)] = short
        canon.setdefault(flavour_key(short), short)
    odd_items = {}
    rows, unmatched, several, problems = [], {}, {}, []
    cancelled = skipped = 0
    inv_id = first_id
    totals = {"vouchers": 0, "pre_gst": 0.0, "lines": 0}
    for v in report["vouchers"]:
        if v["party"].strip().lower() == CANCELLED or v["value"] is None:
            cancelled += 1
            continue
        if not v["lines"]:
            skipped += 1
            problems.append(f"{v['no']}: no item lines, kept as one total")
        is_credit = credit_file or "credit note" in v["type"].lower()
        sign = -1 if is_credit else 1
        client = by_key.get(norm(v["party"]))
        if client is None:
            unmatched.setdefault(v["party"], 0)
            unmatched[v["party"]] += 1
        known = outlets.get(norm(v["party"])) or {}
        if known.get("several"):
            several[v["party"]] = several.get(v["party"], 0) + 1
        outlet = known.get("client") if known and not known.get("several") else None
        value, qty = round(_num(v["value"]), 2), _num(v["qty"])
        line_sum = round(sum(l["value"] for l in v["lines"]), 2)
        if v["lines"] and abs(line_sum - value) > 1:
            problems.append(f"{v['no']}: items add to {line_sum:,.2f} but the voucher says {value:,.2f}")
        rows.append(["i", inv_id, v["date"].isoformat(), (client or {}).get("business_unit"), v["no"], v["party"],
                     outlet or v["party"], known.get("rep"), company_label(report["company"]),
                     1 if is_credit else 0, round(sign * qty, 2), round(sign * value, 2), round(sign * _num(v["gross"]), 2)])
        for l in v["lines"]:
            flavour, pack = split_item(l["item"])
            if canon:
                if flavour_key(flavour) in canon:
                    flavour = canon[flavour_key(flavour)]
                elif re.search(r"\((?:FD|Frozen Dessert)\)\s*$", flavour, re.I):   # frozen-dessert lines are spelt (FD) in past sales
                    flavour = re.sub(r"\(Frozen Dessert\)\s*$", "(FD)", flavour, flags=re.I)
                else:
                    odd_items[flavour] = odd_items.get(flavour, 0) + 1
            rows.append(["l", inv_id, flavour, pack, "Icestasy", round(sign * l["qty"], 2), round(sign * l["value"], 2)])
            totals["lines"] += 1
        totals["vouchers"] += 1
        totals["pre_gst"] = round(totals["pre_gst"] + sign * value, 2)
        inv_id += 1
    gt = report.get("grand_total")
    tie = None
    if gt is not None:
        expected = round(gt["value"] * (-1 if credit_file else 1), 2)
        tie = {"report_total": expected, "cleaned_total": totals["pre_gst"], "matches": abs(expected - totals["pre_gst"]) <= 1}
    return {"rows": rows, "summary": {**totals, "cancelled": cancelled, "no_items": skipped, "tie_out": tie,
                                      "kind": report["kind"], "start": report["start"].isoformat(), "end": report["end"].isoformat(),
                                      "company": report["company"]},
            "unmatched": sorted(({"name": n, "vouchers": c} for n, c in unmatched.items()), key=lambda x: -x["vouchers"]),
            "odd_items": sorted(({"name": n, "vouchers": c} for n, c in odd_items.items()), key=lambda x: -x["vouchers"]),
            "several": sorted(({"name": n, "vouchers": c} for n, c in several.items()), key=lambda x: -x["vouchers"]),
            "problems": problems[:50]}


def opening_rows(report: dict, clients: list) -> dict:
    """Pending Bills -> rows for the opening-balances check: every party owes us (Dr). Unmatched parties are listed."""
    by_key = {norm(c["business_name"]): c for c in clients}
    rows, unmatched = [], []
    for p in report["parties"]:
        c = by_key.get(norm(p["name"]))
        if c is None:
            unmatched.append({"name": p["name"], "pending": p["pending"]})
        elif p["pending"]:
            rows.append({"client_id": c["id"], "name": c["business_name"], "balance": p["pending"], "side": "Dr"})
    return {"rows": rows, "unmatched": unmatched, "as_on_suggested": (report["end"] + timedelta(days=1)).isoformat(),
            "total": round(sum(r["balance"] for r in rows), 2)}
