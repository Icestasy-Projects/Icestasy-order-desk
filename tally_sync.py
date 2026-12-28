"""Tally vouchers read back into Order Desk (the Tally agent, or an uploaded Tally export).

Tally is the authority for invoices: its voucher number is the invoice number. Our Tally XML export puts the order in
each voucher's narration ("Order Desk XXX/26/01/0001 (id 101)"), so a voucher is matched to its order by that.
Read-only against Tally; the only thing written here is sales.tally_vouchers (and nothing on the order itself).
"""
import re
from datetime import date
from decimal import Decimal

_NARRATION = re.compile(r"Order Desk\s+(?P<ref>[A-Za-z]{2,4}/\d{2}/\d{2}/\d{4})\s*\(id\s+(?P<id>\d+)\)", re.IGNORECASE)
TOLERANCE = Decimal("0.01")
CHUNK = 500


def _sb():
    from order_engine import _sb as sb
    return sb()


def order_reference(narration: str):
    """(order_no, order id) from a voucher narration, or (None, None)."""
    m = _NARRATION.search(narration or "")
    return (m.group("ref").upper(), int(m.group("id"))) if m else (None, None)


def _money(value):
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except Exception:
        return None


def clean_row(row: dict, company: str):
    """One incoming voucher as a table row, or None when it has no voucher number or a bad date."""
    no = str(row.get("voucher_no") or "").strip()
    try:
        d = date.fromisoformat(str(row.get("date") or "").strip())
    except ValueError:
        return None
    if not no or not company:
        return None
    ref, oid = order_reference(row.get("narration"))
    amount = _money(row.get("amount"))
    return {
        "company": company.strip()[:120], "voucher_type": str(row.get("voucher_type") or "").strip()[:120],
        "voucher_no": no[:60], "voucher_date": d.isoformat(), "party": (str(row.get("party") or "").strip() or None),
        "amount": str(amount) if amount is not None else None,
        "narration": (str(row.get("narration") or "").strip()[:500] or None), "guid": (str(row.get("guid") or "").strip() or None),
        "cancelled": bool(row.get("cancelled")), "order_ref": ref, "_order_id": oid,
    }


def decide_status(rows: list, orders: dict, totals: dict) -> None:
    """Set order_id, status and expected_amount on every row (in place). `rows` is every voucher that points at the
    same orders, old and new together, so the earliest live voucher for an order is the one that counts and any
    further live voucher for it is a duplicate."""
    live_first = {}
    for r in sorted(rows, key=lambda r: (r["voucher_date"], r["voucher_no"])):
        if r["cancelled"] or r.get("_order_id") not in orders:
            continue
        live_first.setdefault(r["_order_id"], id(r))
    for r in rows:
        oid = r.get("_order_id")
        order = orders.get(oid)
        r["order_id"], r["expected_amount"] = None, None
        if r["cancelled"]:
            r["status"] = "cancelled"
            r["order_id"] = oid if order else None
        elif not order or order["order_no"].upper() != r["order_ref"]:
            r["status"] = "unmatched"
        else:
            r["order_id"] = oid
            expected = totals.get(oid)
            r["expected_amount"] = str(expected) if expected is not None else None
            if live_first.get(oid) != id(r):
                r["status"] = "duplicate"
            elif expected is not None and r["amount"] is not None and abs(Decimal(r["amount"]) - expected) > TOLERANCE:
                r["status"] = "amount_mismatch"
            else:
                r["status"] = "matched"


def _load_orders(sb, ids: list):
    orders, totals = {}, {}
    for i in range(0, len(ids), CHUNK):
        part = ids[i:i + CHUNK]
        for o in sb.schema("sales").from_("orders").select("id, order_no").in_("id", part).execute().data or []:
            orders[o["id"]] = o
        for t in sb.schema("sales").from_("v_order_invoice_totals").select("order_id, invoice_total").in_("order_id", part).execute().data or []:
            totals[t["order_id"]] = _money(t["invoice_total"])
    return orders, totals


def _stored_for_orders(sb, order_ids: list) -> list:
    out = []
    for i in range(0, len(order_ids), CHUNK):
        out.extend(sb.schema("sales").from_("tally_vouchers")
                   .select("id, company, voucher_type, voucher_no, voucher_date, amount, cancelled, order_ref, order_id")
                   .in_("order_id", order_ids[i:i + CHUNK]).execute().data or [])
    return out


def sync_vouchers(rows: list, company: str, commit: bool = True) -> dict:
    """Match the vouchers to orders and (with commit) store them. Returns a summary and the problem rows."""
    sb = _sb()
    cleaned, skipped = [], 0
    for r in rows or []:
        c = clean_row(r, company)
        if c is None:
            skipped += 1
        else:
            cleaned.append(c)
    ids = sorted({c["_order_id"] for c in cleaned if c["_order_id"]})
    orders, totals = _load_orders(sb, ids) if ids else ({}, {})
    # Earlier vouchers already stored for the same orders count too when deciding which one is a duplicate.
    incoming_keys = {(c["company"], c["voucher_type"], c["voucher_no"], c["voucher_date"]) for c in cleaned}
    older = []
    for s in (_stored_for_orders(sb, ids) if ids else []):
        key = (s["company"], s["voucher_type"], s["voucher_no"], str(s["voucher_date"]))
        if key not in incoming_keys:
            older.append({**s, "voucher_date": str(s["voucher_date"]), "amount": s.get("amount"), "_order_id": s["order_id"],
                          "_stored": True})
    everything = cleaned + older
    decide_status(everything, orders, totals)

    summary = {"received": len(rows or []), "skipped": skipped, "matched": 0, "amount_mismatch": 0, "duplicate": 0,
               "unmatched": 0, "cancelled": 0}
    problems = []
    for c in cleaned:
        summary[c["status"]] += 1
        if c["status"] in ("amount_mismatch", "duplicate", "unmatched"):
            problems.append({k: c.get(k) for k in ("voucher_no", "voucher_date", "party", "amount", "expected_amount", "status", "order_ref")})
    if commit and cleaned:
        now = date.today().isoformat()
        payload = [{**{k: v for k, v in c.items() if not k.startswith("_")}, "last_seen_at": now} for c in cleaned]
        for i in range(0, len(payload), CHUNK):
            sb.schema("sales").from_("tally_vouchers").upsert(
                payload[i:i + CHUNK], on_conflict="company,voucher_type,voucher_no,voucher_date").execute()
        for o in older:  # a newer voucher can turn an older one into a duplicate, or the reverse
            sb.schema("sales").from_("tally_vouchers").update(
                {"status": o["status"], "expected_amount": o["expected_amount"], "order_id": o["order_id"]}).eq("id", o["id"]).execute()
    return {"ok": True, "committed": bool(commit), "summary": summary, "problems": problems[:100]}


def match_report(company: str = None, limit_orders: int = 300) -> dict:
    """What is stored, plus the billable orders that have no live Tally voucher yet (newest first)."""
    from order_status import BILLABLE
    sb = _sb()
    q = sb.schema("sales").from_("tally_vouchers").select(
        "company, voucher_type, voucher_no, voucher_date, party, amount, expected_amount, status, order_ref, order_id")
    if company:
        q = q.eq("company", company)
    vouchers = q.order("voucher_date", desc=True).limit(2000).execute().data or []
    counts = {}
    for v in vouchers:
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    billed = {v["order_id"] for v in vouchers if v["order_id"] and v["status"] in ("matched", "amount_mismatch")}
    orders = (sb.schema("sales").from_("orders").select("id, order_no, created_at, total_amount, status, client_id")
              .in_("status", sorted(BILLABLE)).neq("source", "historical_import")
              .order("created_at", desc=True).limit(limit_orders).execute().data or [])
    waiting = [{"order_no": o["order_no"], "created_at": o["created_at"], "total_amount": o["total_amount"]}
               for o in orders if o["id"] not in billed]
    return {"ok": True, "counts": counts, "vouchers": [v for v in vouchers if v["status"] != "matched"][:200],
            "matched": counts.get("matched", 0), "orders_without_voucher": waiting[:200]}
