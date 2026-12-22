"""Prompt-payment scheme: monthly discounts, settled only by a scheme credit note.

Nothing is discounted on an order or an invoice. Once a month each outlet (one client record is
one outlet) can earn ONE scheme credit note for the previous month's billing:

  * Early payment: the month's credit billing paid in full by day N of the next month earns a flat %.
  * Volume: the month's credit billing paid in full by day M earns the % of the slab its total reaches.
    The higher of the two applies (never both).
  * Advance: orders paid in advance earn their own flat % and are kept out of the credit billing.

Rates, slabs and deadlines are rows in sales.scheme_rules, not code (this repo is public). Billing is
the order's pre-GST taxable value less any correction credit notes, so it is also what the client
actually pays. An order with a manual discount, or any order of a client on a special price, earns
nothing. The credit note is commercial: it never reverses GST. It reduces what the client owes and
is netted against their next invoices; no cash is paid out.

Billing date is the order's creation date (IST). Orders carry no separate invoice date yet, so
billing_date() is the one place to change once Tally's invoice date is read back.
"""
from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

import order_engine
from order_engine import _fetch_all_pages, _financial_year, _ist_date_str, _ist_day_start, _sb, _today_ist
from order_status import BILLABLE

CENT = Decimal("0.01")
ADVANCE_MODE = "advance"


def D(v) -> Decimal:
    return Decimal(str(v if v is not None else 0))


def _money(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def _fmt(v) -> str:
    return f"{float(v):,.2f}"


def parse_month(value: str) -> date:
    """'YYYY-MM' to the first day of that month."""
    try:
        y, m = (value or "").strip().split("-")
        return date(int(y), int(m), 1)
    except (ValueError, TypeError):
        raise ValueError("Month must look like YYYY-MM")


def next_month(first: date) -> date:
    return date(first.year + (first.month == 12), first.month % 12 + 1, 1)


def deadline(month_first: date, day: int) -> date:
    """Day `day` of the month after the billing month."""
    nxt = next_month(month_first)
    return date(nxt.year, nxt.month, min(day, calendar.monthrange(nxt.year, nxt.month)[1]))


def billing_date(order: dict) -> str:
    """IST date an order counts as billed. Single place to change when Tally's invoice date is known."""
    return _ist_date_str(order.get("created_at"))


def rules_in_force(rules: list, month_first: date) -> dict:
    """Pick the rates that apply to a billing month: {'early': rule|None, 'advance': rule|None, 'slabs': [rules]}."""
    live = []
    for r in rules:
        if r.get("active") is False:
            continue
        start = date.fromisoformat(str(r["effective_from"])[:10])
        end = date.fromisoformat(str(r["effective_to"])[:10]) if r.get("effective_to") else None
        if start <= month_first and (end is None or month_first <= end):
            live.append({**r, "pct": D(r["pct"]), "min_billing": D(r.get("min_billing") or 0)})
    early = next((r for r in live if r["kind"] == "early_payment"), None)
    advance = next((r for r in live if r["kind"] == "advance"), None)
    slabs = sorted((r for r in live if r["kind"] == "volume"), key=lambda r: r["min_billing"])
    return {"early": early, "advance": advance, "slabs": slabs}


def last_deadline(rule_set: dict, month_first: date) -> date | None:
    days = [r["pay_by_day"] for r in (rule_set["early"], *rule_set["slabs"]) if r and r.get("pay_by_day")]
    return deadline(month_first, max(days)) if days else None


def _all_paid_by(orders: list, by: date) -> bool:
    return all(o["paid_on"] is not None and o["paid_on"] <= by for o in orders)


def compute_outlet_month(orders: list, rule_set: dict, month_first: date, today: date) -> dict:
    """What one outlet earns for a billing month. `orders` are its billable, undiscounted orders:
    {id, order_no, payment_mode, billing (taxable value), paid_on (date or None)}.

    Returns amount, the order allocation the credit note rests on, a plain reason and a status:
      ready    - every deadline has passed and something was earned
      waiting  - a deadline is still ahead; amount is what is secured so far
      none     - nothing earned
    """
    credit = [o for o in orders if o["payment_mode"] != ADVANCE_MODE]
    advance = [o for o in orders if o["payment_mode"] == ADVANCE_MODE]
    last = last_deadline(rule_set, month_first)
    parts, used, notes = [], [], []

    # Advance orders: the discount is earned once the order is paid; no deadline.
    adv_amount = Decimal("0")
    adv_rule = rule_set["advance"]
    paid_adv = [o for o in advance if o["paid_on"] is not None]
    if adv_rule and paid_adv:
        adv_base = sum((D(o["billing"]) for o in paid_adv), Decimal("0"))
        adv_amount = _money(adv_base * adv_rule["pct"] / 100)
        used += [(o["id"], D(o["billing"])) for o in paid_adv]
        parts.append(f"advance {adv_rule['pct'].normalize():f}% on {_fmt(adv_base)}")
    if adv_rule and len(paid_adv) < len(advance):
        notes.append("advance orders not yet paid are left out")

    # Credit billing: the higher of early payment and volume.
    credit_total = sum((D(o["billing"]) for o in credit), Decimal("0"))
    early_amount = volume_amount = Decimal("0")
    volume_pct = None
    early_rule = rule_set["early"]
    slab = None
    for s in rule_set["slabs"]:
        if credit_total >= s["min_billing"]:
            slab = s
    if credit:
        if early_rule and early_rule.get("pay_by_day") and _all_paid_by(credit, deadline(month_first, early_rule["pay_by_day"])):
            early_amount = _money(credit_total * early_rule["pct"] / 100)
        if slab and slab.get("pay_by_day") and _all_paid_by(credit, deadline(month_first, slab["pay_by_day"])):
            volume_amount = _money(credit_total * slab["pct"] / 100)
            volume_pct = slab["pct"]
    credit_amount = max(early_amount, volume_amount)
    basis = None
    if credit_amount > 0:
        basis = "volume" if volume_amount > early_amount else "early_payment"
        used += [(o["id"], D(o["billing"])) for o in credit]
        pct = volume_pct if basis == "volume" else early_rule["pct"]
        parts.append(("volume slab" if basis == "volume" else "early payment") + f" {pct.normalize():f}% on {_fmt(credit_total)}")
    elif credit:
        unpaid = [o for o in credit if o["paid_on"] is None]
        late = [o for o in credit if o["paid_on"] is not None]
        if unpaid:
            notes.append(f"{len(unpaid)} credit invoice{'s' if len(unpaid) != 1 else ''} not paid")
        if late:
            notes.append("some payments arrived after the deadline")
        if not slab and not early_rule:
            notes.append("no scheme rate in force")

    amount = _money(adv_amount + credit_amount)
    # Is anything still winnable? A deadline in the future with unpaid credit orders.
    open_window = bool(last and today <= last)
    status = "none"
    if amount > 0:
        status = "waiting" if open_window else "ready"
    elif open_window and any(o["paid_on"] is None for o in credit):
        status = "waiting"
    base = sum((b for _i, b in used), Decimal("0"))
    return {
        "billing_credit": _money(credit_total), "billing_advance": _money(sum((D(o["billing"]) for o in advance), Decimal("0"))),
        "advance_amount": adv_amount, "early_amount": early_amount, "volume_amount": volume_amount,
        "volume_pct": volume_pct, "amount": amount, "base": _money(base),
        "basis": ("+".join(x for x in (("advance" if adv_amount > 0 else ""), (basis or "")) if x)) or None,
        "orders": used, "status": status,
        "reason": ("Prompt-payment scheme, " + month_first.strftime("%B %Y") + ": " + "; ".join(parts)) if parts else "",
        "notes": notes,
    }


# ── Data ────────────────────────────────────────────────────────────────────

def load_rules() -> list:
    return _fetch_all_pages(lambda a, b: (_sb().schema("sales").from_("scheme_rules")
                                          .select("id, kind, min_billing, pct, pay_by_day, effective_from, effective_to, active")
                                          .order("id").range(a, b)))


def _chunks(seq, n=500):
    seq = list(seq)
    return [seq[i:i + n] for i in range(0, len(seq), n)]


def _paid_on(payments: list, due: Decimal) -> date | None:
    """The date the order's due amount was fully received (bank-credit date, else the day it was recorded)."""
    if due <= Decimal("0.01"):
        return date.min          # settled by credit notes: never late
    running = Decimal("0")
    dated = sorted(((p["_on"], D(p["amount"])) for p in payments), key=lambda x: x[0])
    for on, amt in dated:
        running += amt
        if running >= due - Decimal("0.01"):
            return on
    return None


def month_outlets(month_first: date) -> list:
    """Every outlet with billing in the month, with its orders ready for compute_outlet_month()."""
    sb = _sb()
    start, end = month_first.isoformat(), next_month(month_first).isoformat()
    orders = _fetch_all_pages(lambda a, b: (
        sb.schema("sales").from_("orders")
        .select("id, order_no, client_id, status, payment_mode, total_amount, discount_amount, created_at")
        .in_("status", sorted(BILLABLE))
        .gte("created_at", _ist_day_start(start)).lt("created_at", _ist_day_start(end))
        .order("id").range(a, b)))
    orders = [o for o in orders if start <= billing_date(o) < end]
    if not orders:
        return []
    ids = [o["id"] for o in orders]
    corrections = order_engine.credit_totals_by_order(ids)
    pays: dict = {}
    for ch in _chunks(ids):
        for p in (sb.schema("sales").from_("payments").select("order_id, amount, received_at, bank_credit_date")
                  .eq("status", "received").in_("order_id", ch).execute().data or []):
            p["_on"] = date.fromisoformat(p["bank_credit_date"][:10]) if p.get("bank_credit_date") else date.fromisoformat(_ist_date_str(p["received_at"]))
            pays.setdefault(p["order_id"], []).append(p)
    client_ids = sorted({o["client_id"] for o in orders})
    clients = {}
    for ch in _chunks(client_ids):
        for c in (sb.schema("sales").from_("clients").select("id, business_name, city, special_price, fssai_no")
                  .in_("id", ch).execute().data or []):
            clients[c["id"]] = c
    by_client: dict = {}
    for o in orders:
        due = max(D(o["total_amount"]) - D(corrections.get(o["id"], 0)), Decimal("0"))
        entry = by_client.setdefault(o["client_id"], {"orders": [], "excluded": []})
        if D(o.get("discount_amount")) > 0:
            entry["excluded"].append(o["order_no"])
            continue
        entry["orders"].append({"id": o["id"], "order_no": o["order_no"], "payment_mode": o.get("payment_mode") or "invoice",
                                "billing": due, "paid_on": _paid_on(pays.get(o["id"], []), due)})
    out = []
    for cid, e in by_client.items():
        c = clients.get(cid, {})
        out.append({"client_id": cid, "business_name": c.get("business_name", f"Client {cid}"), "city": c.get("city") or "",
                    "fssai_no": c.get("fssai_no") or "", "special_price": bool(c.get("special_price")),
                    "orders": e["orders"], "excluded_orders": e["excluded"]})
    return out


def issued_for_month(month_first: date) -> dict:
    rows = _fetch_all_pages(lambda a, b: (_sb().schema("sales").from_("credit_notes")
                                          .select("id, cn_no, client_id, amount")
                                          .eq("cn_type", "scheme").eq("scheme_month", month_first.isoformat())
                                          .eq("status", "issued").order("id").range(a, b)))
    return {r["client_id"]: r for r in rows}


def preview_month(month: str, today: date | None = None) -> dict:
    """The month's scheme run, outlet by outlet, without issuing anything."""
    today = today or _today_ist()
    first = parse_month(month)
    rule_set = rules_in_force(load_rules(), first)
    if not (rule_set["early"] or rule_set["slabs"] or rule_set["advance"]):
        raise ValueError("No scheme rates are in force for that month")
    last = last_deadline(rule_set, first)
    done = issued_for_month(first)
    rows = []
    for o in month_outlets(first):
        base = {"client_id": o["client_id"], "business_name": o["business_name"], "city": o["city"],
                "fssai_no": o["fssai_no"], "excluded_orders": o["excluded_orders"]}
        if o["special_price"]:
            rows.append({**base, "status": "special_price", "amount": 0.0, "notes": ["Special price: not part of the scheme"]})
            continue
        if not o["orders"]:
            continue
        r = compute_outlet_month(o["orders"], rule_set, first, today)
        status = "issued" if o["client_id"] in done else r["status"]
        rows.append({**base, "status": status, "amount": float(r["amount"]), "base": float(r["base"]),
                     "billing_credit": float(r["billing_credit"]), "billing_advance": float(r["billing_advance"]),
                     "basis": r["basis"], "reason": r["reason"], "notes": r["notes"],
                     "orders": [(i, float(b)) for i, b in r["orders"]],
                     "cn_no": (done.get(o["client_id"]) or {}).get("cn_no")})
    order = {"ready": 0, "waiting": 1, "issued": 2, "none": 3, "special_price": 4}
    rows.sort(key=lambda r: (order.get(r["status"], 9), -r["amount"], r["business_name"].lower()))
    ready = [r for r in rows if r["status"] == "ready"]
    return {
        "month": first.strftime("%Y-%m"), "month_label": first.strftime("%B %Y"),
        "can_issue_from": (last.isoformat() if last else None),
        "can_issue": bool(last and today > last),
        "rows": rows,
        "totals": {"outlets": len(rows), "ready": len(ready), "ready_amount": round(sum(r["amount"] for r in ready), 2),
                   "issued": sum(1 for r in rows if r["status"] == "issued")},
    }


def issue_month(month: str, user_id: int, client_ids: list | None = None, today: date | None = None) -> dict:
    """Issue the scheme credit notes for a month. Only once every deadline has passed, only for
    outlets that earned something, and never twice for the same outlet and month."""
    today = today or _today_ist()
    pv = preview_month(month, today)
    if not pv["can_issue"]:
        raise ValueError(f"The last payment deadline for {pv['month_label']} is {pv['can_issue_from']}. "
                         "Credit notes can be issued after that date.")
    first = parse_month(month)
    wanted = None if client_ids is None else {int(c) for c in client_ids}
    issued, failed = [], []
    for r in pv["rows"]:
        if r["status"] != "ready" or (wanted is not None and r["client_id"] not in wanted):
            continue
        base, amount = _money(D(r["base"])), _money(D(r["amount"]))
        try:
            row = _sb().schema("sales").rpc("issue_scheme_credit_note", {
                "p_client_id": r["client_id"], "p_month": first.isoformat(), "p_basis": r["basis"],
                "p_base": str(base), "p_pct": str((amount / base * 100).quantize(Decimal("0.001"))),
                "p_amount": str(amount), "p_reason": r["reason"], "p_user": user_id, "p_fy": _financial_year(today),
                "p_order_ids": [i for i, _b in r["orders"]], "p_order_bases": [str(_money(D(b))) for _i, b in r["orders"]],
            }).execute().data
            row = row[0] if isinstance(row, list) else row
            issued.append({"client_id": r["client_id"], "business_name": r["business_name"], "cn_no": row["cn_no"], "amount": float(row["amount"])})
        except Exception as e:  # one outlet failing must not stop the rest
            failed.append({"client_id": r["client_id"], "business_name": r["business_name"], "error": order_engine._rpc_message(e)})
    return {"issued": issued, "failed": failed, "total": round(sum(i["amount"] for i in issued), 2)}
