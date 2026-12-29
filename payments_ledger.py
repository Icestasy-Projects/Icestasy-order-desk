"""Client payments: receipts kept per client, dues and ageing.

Tally keeps a running ledger per client, not bill-by-bill, so Order Desk does the same. A receipt belongs to
a client. What each invoice still owes is worked out on the fly by applying the money, oldest invoice first:

    owed = opening balance (Tally balance on the go-live day) + every billable invoice, GST included
    paid = receipts (collected or confirmed, never bounced) + scheme credit notes
           + credit notes issued against an order + payments recorded against an order the old way

The opening balance is what Tally shows for the client on the go-live day (`ledger_as_on` in company_settings):
positive = the client owes us, negative = we owe them. Invoices dated before that day are already inside it and
are left out. Overdue means past the invoice date plus the client's credit days; the opening balance counts as
overdue because Tally has no single bill date for it.

Invoice value comes from `sales.v_order_invoice_totals`, which rounds like gst_calc.py: tax per rate on the
order's taxable value, only the final total rounded to the rupee. Nothing here changes an order.
"""
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from gst_calc import D, q2
from order_engine import (REGION_HEAD_ROLES, _client_region_role, _fetch_all_pages, _ist_date_str, _sb,
                          _today_ist, credit_totals_by_order, scheme_credit_by_client)
from order_status import BILLABLE

MODES = ("upi", "neft", "rtgs", "imps", "cheque", "cash", "other")
MODE_LABELS = {"upi": "UPI", "neft": "NEFT", "rtgs": "RTGS", "imps": "IMPS", "cheque": "Cheque", "cash": "Cash", "other": "Other"}
BUCKETS = ("0-15", "16-30", "31-60", "61+")
AS_ON_KEY = "ledger_as_on"
MAX_RECEIPT = Decimal("100000000")        # 10 crore: anything above is a typo
_CHUNK = 300


def bucket_for(age_days: int) -> str:
    if age_days <= 15:
        return "0-15"
    if age_days <= 30:
        return "16-30"
    if age_days <= 60:
        return "31-60"
    return "61+"


def allocate_ledger(opening, invoices: list, receipts_total, scheme_credit, today: date,
                    as_on: date | None = None, terms_days: int = 0) -> dict:
    """Apply the money to the oldest dues first. `invoices` items need: order_id, order_no, date (date),
    total, credit, paid (what is already settled against that order). Invoices dated before `as_on` are
    inside the opening balance and are skipped. Returns the balance, each item with what is still
    outstanding and when it fell due, the outstanding amount per age bucket, and the overdue amount."""
    pool = D(receipts_total) + D(scheme_credit)
    terms = max(int(terms_days or 0), 0)
    items = []
    opening = D(opening)
    if opening > 0:
        items.append({"order_id": None, "order_no": "Opening balance", "date": None, "total": opening,
                      "settled": Decimal("0"), "due": opening})
    elif opening < 0:
        pool += -opening                       # they started with a credit balance with us
    counted = [i for i in invoices if not as_on or i["date"] >= as_on]
    for inv in sorted(counted, key=lambda i: (i["date"], i["order_id"])):
        total, settled = D(inv["total"]), D(inv["credit"]) + D(inv["paid"])
        due = total - settled
        if due < 0:                            # settled more than the invoice: the excess is the client's credit
            pool += -due
            due = Decimal("0")
        items.append({"order_id": inv["order_id"], "order_no": inv["order_no"], "date": inv["date"],
                      "total": total, "settled": settled, "due": due})
    ageing = {b: Decimal("0") for b in BUCKETS}
    outstanding = overdue = Decimal("0")
    for it in items:
        take = min(pool, it["due"])
        pool -= take
        it["allocated"] = q2(take)
        it["outstanding"] = q2(it["due"] - take)
        age = (today - it["date"]).days if it["date"] else 10 ** 6
        it["age_days"] = None if it["date"] is None else age
        it["bucket"] = bucket_for(age)
        it["due_on"] = it["date"] + timedelta(days=terms) if it["date"] else None
        it["overdue"] = it["due_on"] is None or today > it["due_on"]
        outstanding += it["outstanding"]
        ageing[it["bucket"]] += it["outstanding"]
        if it["overdue"]:
            overdue += it["outstanding"]
    return {"balance": q2(outstanding - pool), "outstanding": q2(outstanding), "advance": q2(pool),
            "overdue": q2(overdue), "items": items, "ageing": {b: q2(v) for b, v in ageing.items()}}


# ── Reading ──────────────────────────────────────────────────────────────

def _chunks(seq, n=_CHUNK):
    seq = list(seq)
    return [seq[i:i + n] for i in range(0, len(seq), n)]


def _load_inputs(client_ids: list) -> dict:
    """{client_id: {opening, invoices, receipts_total, unconfirmed, scheme}} for these clients."""
    sb = _sb()
    out = {cid: {"opening": Decimal("0"), "terms": 0, "invoices": [], "receipts_total": Decimal("0"),
                 "unconfirmed": Decimal("0"), "scheme": Decimal("0"), "last_receipt": None} for cid in client_ids}
    for ch in _chunks(client_ids):
        for c in sb.schema("sales").from_("clients").select("id, opening_balance, credit_terms_days").in_("id", ch).execute().data or []:
            out[c["id"]]["opening"] = D(c.get("opening_balance"))
            out[c["id"]]["terms"] = int(c.get("credit_terms_days") or 0)
    orders = []
    for ch in _chunks(client_ids):
        orders.extend(_fetch_all_pages(lambda a, b, ch=ch: (
            sb.schema("sales").from_("orders").select("id, order_no, client_id, status, created_at")
            .in_("client_id", ch).in_("status", sorted(BILLABLE)).order("id").range(a, b))))
    order_ids = [o["id"] for o in orders]
    totals, paid = {}, {}
    for ch in _chunks(order_ids, 600):
        for r in sb.schema("sales").from_("v_order_invoice_totals").select("order_id, invoice_total").in_("order_id", ch).execute().data or []:
            totals[r["order_id"]] = D(r["invoice_total"])
        for p in (sb.schema("sales").from_("payments").select("order_id, amount").eq("status", "received")
                  .in_("order_id", ch).execute().data or []):
            paid[p["order_id"]] = paid.get(p["order_id"], Decimal("0")) + D(p["amount"])
    credits = credit_totals_by_order(order_ids) if order_ids else {}
    for o in orders:
        total = totals.get(o["id"])
        if not total:
            continue                           # no items yet: not an invoice
        out[o["client_id"]]["invoices"].append({
            "order_id": o["id"], "order_no": o["order_no"], "total": total,
            "date": date.fromisoformat(_ist_date_str(o["created_at"])),
            "credit": D(credits.get(o["id"], 0)), "paid": paid.get(o["id"], Decimal("0"))})
    for ch in _chunks(client_ids):
        for r in _fetch_all_pages(lambda a, b, ch=ch: (
                sb.schema("sales").from_("receipts").select("client_id, amount, status, received_on")
                .in_("client_id", ch).neq("status", "bounced").order("id").range(a, b))):
            row = out[r["client_id"]]
            row["receipts_total"] += D(r["amount"])
            if r["status"] == "collected":
                row["unconfirmed"] += D(r["amount"])
            if not row["last_receipt"] or r["received_on"] > row["last_receipt"]:
                row["last_receipt"] = r["received_on"]
    for cid, amt in scheme_credit_by_client(client_ids).items():
        out[cid]["scheme"] = D(amt)
    return out


def ledger_as_on() -> date | None:
    """The go-live day the opening balances are as on, or None until it is set."""
    rows = (_sb().schema("sales").from_("company_settings").select("value").eq("key", AS_ON_KEY)
            .limit(1).execute().data or [])
    try:
        return date.fromisoformat(str(rows[0]["value"])[:10]) if rows else None
    except ValueError:
        return None


def _summarise(inp: dict, today: date, as_on: date | None = None) -> dict:
    res = allocate_ledger(inp["opening"], inp["invoices"], inp["receipts_total"], inp["scheme"], today,
                          as_on=as_on, terms_days=inp.get("terms", 0))
    counted = [i for i in inp["invoices"] if not as_on or i["date"] >= as_on]
    res["unconfirmed"] = q2(inp["unconfirmed"])
    res["last_receipt_on"] = inp["last_receipt"]
    res["invoiced"] = q2(sum((i["total"] for i in counted), Decimal("0")) + max(inp["opening"], Decimal("0")))
    res["received"] = q2(inp["receipts_total"])
    res["scheme_credit"] = q2(inp["scheme"])
    return res


def _client_for(client_id: int, role: str | None) -> dict:
    res = (_sb().schema("sales").from_("clients")
           .select("id, business_name, primary_contact_phone, city, status, addresses(locality, city, is_default)")
           .eq("id", client_id).limit(1).execute())
    if not res.data:
        raise ValueError("Client not found")
    client = res.data[0]
    if role in REGION_HEAD_ROLES and _client_region_role(client) != role:
        raise ValueError("Client not found")
    return client


def client_ledger(client_id: int, role: str | None = None) -> dict:
    """One client's statement: balance, ageing, each invoice with what is outstanding, and the receipts."""
    client = _client_for(client_id, role)
    as_on = ledger_as_on()
    res = _summarise(_load_inputs([client_id])[client_id], _today_ist(), as_on)
    receipts = (_sb().schema("sales").from_("receipts")
                .select("id, amount, mode, reference, received_on, bank_credit_date, status, note, created_at, source")
                .eq("client_id", client_id).order("received_on", desc=True).order("id", desc=True).execute().data or [])
    return {
        "client_id": client_id, "business_name": client["business_name"],
        "primary_contact_phone": client.get("primary_contact_phone"),
        "balance": float(res["balance"]), "advance": float(res["advance"]), "invoiced": float(res["invoiced"]),
        "received": float(res["received"]), "scheme_credit": float(res["scheme_credit"]),
        "unconfirmed": float(res["unconfirmed"]), "last_receipt_on": res["last_receipt_on"],
        "overdue": float(res["overdue"]), "as_on": as_on.isoformat() if as_on else None,
        "ageing": {b: float(v) for b, v in res["ageing"].items()},
        "invoices": [{"order_no": i["order_no"], "date": i["date"].isoformat() if i["date"] else None,
                      "due_on": i["due_on"].isoformat() if i["due_on"] else None, "overdue": i["overdue"],
                      "total": float(i["total"]), "settled": float(i["settled"]), "allocated": float(i["allocated"]),
                      "outstanding": float(i["outstanding"]), "age_days": i["age_days"], "bucket": i["bucket"]}
                     for i in res["items"]],
        "receipts": [{**r, "amount": float(r["amount"])} for r in receipts],
    }


def dues_summary(role: str | None = None, region: str = "") -> list:
    """Every client who owes money, biggest first, with ageing."""
    from order_engine import city_for_place
    sb = _sb()
    clients = _fetch_all_pages(lambda a, b: (
        sb.schema("sales").from_("clients")
        .select("id, business_name, primary_contact_name, primary_contact_phone, city, addresses(locality, city, is_default)")
        .eq("status", "active").order("id").range(a, b)))
    if role in REGION_HEAD_ROLES:
        clients = [c for c in clients if _client_region_role(c) == role]
    inputs = _load_inputs([c["id"] for c in clients])
    today = _today_ist()
    as_on = ledger_as_on()
    out = []
    for c in clients:
        res = _summarise(inputs[c["id"]], today, as_on)
        if res["balance"] <= Decimal("0.01"):
            continue
        addrs = c.get("addresses") or []
        addr = next((a for a in addrs if a.get("is_default")), addrs[0] if addrs else None) or {}
        place = addr.get("locality") or "—"
        city = (c.get("city") or "").strip() or addr.get("city") or (city_for_place(place) if place != "—" else "Unassigned")
        out.append({
            "id": c["id"], "business_name": c["business_name"],
            "primary_contact_name": c.get("primary_contact_name"), "primary_contact_phone": c.get("primary_contact_phone"),
            "place": place, "city": city, "balance": float(res["balance"]),
            "overdue": float(min(res["overdue"], res["balance"])),
            "ageing": {b: float(v) for b, v in res["ageing"].items()},
            "unconfirmed": float(res["unconfirmed"]), "last_payment_date": res["last_receipt_on"],
        })
    out.sort(key=lambda d: d["balance"], reverse=True)
    return out


# ── Writing ──────────────────────────────────────────────────────────────

def _parse_date(value, label: str, allow_future: bool = False) -> date | None:
    if value in (None, ""):
        return None
    try:
        d = date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        raise ValueError(f"{label} must be a valid date")
    if d > _today_ist() and not allow_future:
        raise ValueError(f"{label} cannot be in the future")
    return d


def validate_receipt(data: dict) -> dict:
    """Clean a receipt entered by a person. Raises ValueError with a message they can act on."""
    try:
        amount = Decimal(str(data.get("amount")).strip())
    except (InvalidOperation, AttributeError):
        raise ValueError("Enter the amount received")
    if amount != q2(amount) or amount <= 0:
        raise ValueError("Amount must be more than zero, with at most two decimals")
    if amount > MAX_RECEIPT:
        raise ValueError("That amount looks too large. Check it.")
    mode = str(data.get("mode") or "").strip().lower()
    if mode not in MODES:
        raise ValueError("Choose how it was paid: " + ", ".join(MODE_LABELS[m] for m in MODES))
    received_on = _parse_date(data.get("received_on"), "Received date") or _today_ist()
    bank_on = _parse_date(data.get("bank_credit_date"), "Bank credit date")
    if bank_on and bank_on < received_on:
        raise ValueError("The bank credit date cannot be before the day it was received")
    reference = (str(data.get("reference") or "")).strip()[:100] or None
    if mode in ("neft", "rtgs", "imps", "upi", "cheque") and not reference:
        raise ValueError("Add the UTR or cheque number so the payment can be traced")
    return {"amount": amount, "mode": mode, "received_on": received_on, "bank_credit_date": bank_on,
            "reference": reference, "note": (str(data.get("note") or "")).strip()[:300] or None}


def record_receipt(client_id: int, data: dict, recorded_by: int, role: str | None = None) -> dict:
    clean = validate_receipt(data)
    client = _client_for(client_id, role)
    if client.get("status") != "active":
        raise ValueError("This client is not active")
    sb = _sb()
    if clean["reference"]:
        dup = (sb.schema("sales").from_("receipts").select("id").eq("client_id", client_id)
               .eq("reference", clean["reference"]).neq("status", "bounced").limit(1).execute().data)
        if dup:
            raise ValueError("A receipt with that reference is already recorded for this client")
    row = {"client_id": client_id, "amount": str(clean["amount"]), "mode": clean["mode"],
           "reference": clean["reference"], "received_on": clean["received_on"].isoformat(),
           "bank_credit_date": clean["bank_credit_date"].isoformat() if clean["bank_credit_date"] else None,
           "note": clean["note"], "recorded_by": recorded_by, "status": "collected"}
    res = sb.schema("sales").from_("receipts").insert(row).execute()
    return res.data[0]


def _get_receipt(receipt_id: int) -> dict:
    res = _sb().schema("sales").from_("receipts").select("*").eq("id", receipt_id).limit(1).execute()
    if not res.data:
        raise ValueError("Receipt not found")
    return res.data[0]


def confirm_receipt(receipt_id: int, confirmed_by: int, bank_credit_date=None) -> dict:
    """Admin sees the money in the bank (or Tally) and confirms it. The bank date is what the scheme runs on."""
    r = _get_receipt(receipt_id)
    if r["status"] == "bounced":
        raise ValueError("This receipt was marked as bounced")
    bank_on = _parse_date(bank_credit_date, "Bank credit date")
    if not bank_on:
        bank_on = date.fromisoformat(r["bank_credit_date"]) if r.get("bank_credit_date") else _today_ist()
    if bank_on < date.fromisoformat(r["received_on"]):
        raise ValueError("The bank credit date cannot be before the day it was received")
    res = (_sb().schema("sales").from_("receipts")
           .update({"status": "confirmed", "bank_credit_date": bank_on.isoformat(), "confirmed_by": confirmed_by,
                    "confirmed_at": datetime.utcnow().isoformat() + "Z"})
           .eq("id", receipt_id).execute())
    return res.data[0]


def bounce_receipt(receipt_id: int, reason: str) -> dict:
    """A cheque that bounced or a transfer that never arrived: it stops counting, the row stays for the record."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why it is being marked as bounced")
    r = _get_receipt(receipt_id)
    if r["status"] == "bounced":
        raise ValueError("Already marked as bounced")
    note = f"{r['note']} | Bounced: {reason}" if r.get("note") else f"Bounced: {reason}"
    res = (_sb().schema("sales").from_("receipts").update({"status": "bounced", "note": note[:500]})
           .eq("id", receipt_id).execute())
    return res.data[0]


# ── Opening balances ─────────────────────────────────────────────────────
# One row per Tally debtor: {"name": ledger name, "balance": "12,500.00", "side": "Dr"} (or "client_id" instead of
# "name"). Dr = the client owes us, Cr = we owe them. Pass either a signed number with no side, or a positive number
# with a side. Beware: Tally's own XML export writes a debit closing balance as a NEGATIVE number, so a connector must
# translate that into Dr/Cr before calling this.

def parse_balance(value, side=None) -> Decimal:
    """'12,500.50 Dr', '₹ 300 Cr', '-250', 1200 with side 'Cr' → signed Decimal (positive = client owes us)."""
    text = str(value if value is not None else "").replace(",", "").replace("₹", "").strip()
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*(dr|cr)?\.?", text, flags=re.I)
    if not m:
        raise ValueError(f"'{value}' is not an amount")
    amount, word = Decimal(m.group(1)), (m.group(2) or "").lower()
    given = (str(side).strip().lower() if side not in (None, "") else "") or word
    if word and side not in (None, "") and word != str(side).strip().lower():
        raise ValueError("The amount and the Dr/Cr column disagree")
    if given not in ("", "dr", "cr"):
        raise ValueError("Dr/Cr must be Dr or Cr")
    if given and amount < 0:
        raise ValueError("Give either a signed amount or Dr/Cr, not both")
    if abs(amount) > MAX_RECEIPT:
        raise ValueError("That amount looks too large. Check it.")
    if amount != q2(amount):
        raise ValueError("At most two decimals")
    return -amount if given == "cr" else amount


def plan_opening_balances(rows: list, clients: list, zero_missing: bool = False) -> dict:
    """Work out what an opening-balance load would do, without touching anything.
    `clients`: active clients with id, business_name, opening_balance."""
    by_name, by_id = {}, {c["id"]: c for c in clients}
    for c in clients:
        by_name.setdefault(c["business_name"], []).append(c)
    changes, unchanged, not_found, ambiguous, invalid = [], 0, [], [], []
    seen, listed = set(), set()
    for n, row in enumerate(rows or [], 1):
        label = str(row.get("name") or row.get("client_id") or f"row {n}")
        try:
            new = parse_balance(row.get("balance"), row.get("side"))
        except ValueError as e:
            invalid.append({"row": n, "name": label, "error": str(e)})
            continue
        if row.get("client_id") not in (None, ""):
            try:
                client = by_id.get(int(row["client_id"]))
            except (TypeError, ValueError):
                client = None
            matches = [client] if client else []
        else:
            matches = by_name.get(str(row.get("name") or ""), [])
        if not matches:
            not_found.append(label)
            continue
        if len(matches) > 1:
            ambiguous.append(label)
            continue
        c = matches[0]
        if c["id"] in seen:
            invalid.append({"row": n, "name": label, "error": "Listed twice"})
            continue
        seen.add(c["id"])
        old = D(c.get("opening_balance"))
        if old == new:
            unchanged += 1
        else:
            changes.append({"id": c["id"], "name": c["business_name"], "old": float(old), "new": float(new)})
    not_listed = [{"id": c["id"], "name": c["business_name"], "balance": float(D(c.get("opening_balance")))}
                  for c in clients if c["id"] not in seen and D(c.get("opening_balance")) != 0]
    if zero_missing:
        changes += [{"id": x["id"], "name": x["name"], "old": x["balance"], "new": 0.0} for x in not_listed]
    return {"changes": changes, "unchanged": unchanged, "not_found": not_found, "ambiguous": ambiguous,
            "invalid": invalid, "not_listed_with_balance": [] if zero_missing else not_listed}


def apply_opening_balances(rows: list, as_on, commit: bool = False, zero_missing: bool = False) -> dict:
    """Check (commit=False) or save (commit=True) opening balances as on the go-live day. Saving also sets that
    day, from which invoices count on top of the opening balance. Rows with a problem are listed and skipped."""
    as_on_date = _parse_date(as_on, "As-on date")
    if not as_on_date:
        raise ValueError("Enter the date these balances are as on (the go-live day)")
    sb = _sb()
    clients = _fetch_all_pages(lambda a, b: (
        sb.schema("sales").from_("clients").select("id, business_name, opening_balance")
        .eq("status", "active").order("id").range(a, b)))
    plan = plan_opening_balances(rows, clients, zero_missing)
    early = (sb.schema("sales").from_("orders").select("id", count="exact").in_("status", sorted(BILLABLE))
             .lt("created_at", as_on_date.isoformat() + "T00:00:00+05:30").limit(1).execute().count or 0)
    plan.update({"as_on": as_on_date.isoformat(), "committed": False, "failed": [],
                 "invoices_before_as_on": early,
                 "total_after": float(sum((D(c["opening_balance"]) for c in clients), Decimal("0"))
                                      + sum((D(x["new"]) - D(x["old"]) for x in plan["changes"]), Decimal("0")))})
    if not commit:
        return plan
    for ch in plan["changes"]:
        try:
            sb.schema("sales").from_("clients").update({"opening_balance": str(q2(D(ch["new"])))}).eq("id", ch["id"]).execute()
        except Exception as e:  # keep going, report the ones that failed
            plan["failed"].append({"id": ch["id"], "name": ch["name"], "error": str(e)[:120]})
    sb.schema("sales").from_("company_settings").upsert(
        {"key": AS_ON_KEY, "value": as_on_date.isoformat()}, on_conflict="key").execute()
    plan["committed"] = True
    return plan
