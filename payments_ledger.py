"""Client payments: receipts kept per client, dues and ageing.

Tally keeps a running ledger per client, not bill-by-bill, so Order Desk does the same. A receipt belongs to
a client. What each invoice still owes is worked out on the fly by applying the money, oldest invoice first:

    owed = opening balance (Tally balance on the go-live day) + every billable invoice, GST included
    paid = receipts (collected or confirmed, never bounced) + scheme credit notes
           + credit notes issued against an order + payments recorded against an order the old way

Invoice value comes from `sales.v_order_invoice_totals`, which rounds like gst_calc.py: tax per rate on the
order's taxable value, only the final total rounded to the rupee. Nothing here changes an order.
"""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from gst_calc import D, q2
from order_engine import (REGION_HEAD_ROLES, _client_region_role, _fetch_all_pages, _ist_date_str, _sb,
                          _today_ist, credit_totals_by_order, scheme_credit_by_client)
from order_status import BILLABLE

MODES = ("upi", "neft", "rtgs", "imps", "cheque", "cash", "other")
MODE_LABELS = {"upi": "UPI", "neft": "NEFT", "rtgs": "RTGS", "imps": "IMPS", "cheque": "Cheque", "cash": "Cash", "other": "Other"}
BUCKETS = ("0-15", "16-30", "31-60", "61+")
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


def allocate_ledger(opening, invoices: list, receipts_total, scheme_credit, today: date) -> dict:
    """Apply the money to the oldest dues first. `invoices` items need: order_id, order_no, date (date),
    total, credit, paid (what is already settled against that order). Returns the balance, each item
    with what is still outstanding, and the outstanding amount per age bucket."""
    pool = D(receipts_total) + D(scheme_credit)
    items = []
    opening = D(opening)
    if opening > 0:
        items.append({"order_id": None, "order_no": "Opening balance", "date": None, "total": opening,
                      "settled": Decimal("0"), "due": opening})
    elif opening < 0:
        pool += -opening                       # they started with a credit balance with us
    for inv in sorted(invoices, key=lambda i: (i["date"], i["order_id"])):
        total, settled = D(inv["total"]), D(inv["credit"]) + D(inv["paid"])
        due = total - settled
        if due < 0:                            # settled more than the invoice: the excess is the client's credit
            pool += -due
            due = Decimal("0")
        items.append({"order_id": inv["order_id"], "order_no": inv["order_no"], "date": inv["date"],
                      "total": total, "settled": settled, "due": due})
    ageing = {b: Decimal("0") for b in BUCKETS}
    outstanding = Decimal("0")
    for it in items:
        take = min(pool, it["due"])
        pool -= take
        it["allocated"] = q2(take)
        it["outstanding"] = q2(it["due"] - take)
        age = (today - it["date"]).days if it["date"] else 10 ** 6
        it["age_days"] = None if it["date"] is None else age
        it["bucket"] = bucket_for(age)
        outstanding += it["outstanding"]
        ageing[it["bucket"]] += it["outstanding"]
    return {"balance": q2(outstanding - pool), "outstanding": q2(outstanding), "advance": q2(pool),
            "items": items, "ageing": {b: q2(v) for b, v in ageing.items()}}


# ── Reading ──────────────────────────────────────────────────────────────

def _chunks(seq, n=_CHUNK):
    seq = list(seq)
    return [seq[i:i + n] for i in range(0, len(seq), n)]


def _load_inputs(client_ids: list) -> dict:
    """{client_id: {opening, invoices, receipts_total, unconfirmed, scheme}} for these clients."""
    sb = _sb()
    out = {cid: {"opening": Decimal("0"), "invoices": [], "receipts_total": Decimal("0"),
                 "unconfirmed": Decimal("0"), "scheme": Decimal("0"), "last_receipt": None} for cid in client_ids}
    for ch in _chunks(client_ids):
        for c in sb.schema("sales").from_("clients").select("id, opening_balance").in_("id", ch).execute().data or []:
            out[c["id"]]["opening"] = D(c.get("opening_balance"))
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


def _summarise(inp: dict, today: date) -> dict:
    res = allocate_ledger(inp["opening"], inp["invoices"], inp["receipts_total"], inp["scheme"], today)
    res["unconfirmed"] = q2(inp["unconfirmed"])
    res["last_receipt_on"] = inp["last_receipt"]
    res["invoiced"] = q2(sum((i["total"] for i in inp["invoices"]), Decimal("0")) + max(inp["opening"], Decimal("0")))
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
    res = _summarise(_load_inputs([client_id])[client_id], _today_ist())
    receipts = (_sb().schema("sales").from_("receipts")
                .select("id, amount, mode, reference, received_on, bank_credit_date, status, note, created_at")
                .eq("client_id", client_id).order("received_on", desc=True).order("id", desc=True).execute().data or [])
    return {
        "client_id": client_id, "business_name": client["business_name"],
        "primary_contact_phone": client.get("primary_contact_phone"),
        "balance": float(res["balance"]), "advance": float(res["advance"]), "invoiced": float(res["invoiced"]),
        "received": float(res["received"]), "scheme_credit": float(res["scheme_credit"]),
        "unconfirmed": float(res["unconfirmed"]), "last_receipt_on": res["last_receipt_on"],
        "ageing": {b: float(v) for b, v in res["ageing"].items()},
        "invoices": [{"order_no": i["order_no"], "date": i["date"].isoformat() if i["date"] else None,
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
    out = []
    for c in clients:
        res = _summarise(inputs[c["id"]], today)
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
            "overdue": float(res["balance"] - res["ageing"]["0-15"]) if res["balance"] > res["ageing"]["0-15"] else 0.0,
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
