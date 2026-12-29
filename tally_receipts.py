"""Receipt vouchers read back from Tally become client receipts (the Payments tab), so payments no longer have to be typed in.

Tally is where the Accountant records money received, so a Receipt voucher is the payment. It arrives from the Tally agent or
an uploaded Day Book XML. The party ledger must carry the client's business name (the same rule as opening balances).

Safety rules, because this is money:
- A voucher is stored once (unique on company + voucher number + date), however many times it is read; an edit or a
  cancellation in Tally updates or voids that receipt.
- Vouchers dated before the opening-balance date are skipped: they are already inside the opening balance.
- A receipt typed in by hand and the same payment later entered in Tally are one payment: a single manual receipt for the same
  client and amount within a few days is linked to the voucher instead of added again. More than one candidate, an unknown or
  ambiguous ledger name: nothing is added, the voucher waits in `sales.tally_receipt_review` for a person.
- A receipt counts as confirmed only when Tally shows a bank date. Without one it is "collected" (it still counts toward what
  the client has paid) until an admin confirms it.
"""
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

LINK_WINDOW_DAYS = 10
CHUNK = 300
MAX_AMOUNT = Decimal("100000000")
_MODE_WORDS = ("upi", "rtgs", "neft", "imps")


def _sb():
    from order_engine import _sb as sb
    return sb()


def norm_name(name) -> str:
    return re.sub(r"\s+", " ", str(name or "").strip()).lower()


def guess_mode(deposit_ledger: str, mode_hint: str, narration: str) -> str:
    """How it was paid, from what Tally says. Anything unclear is 'other': never guessed from the amount."""
    if re.search(r"\bcash\b", deposit_ledger or "", re.I):
        return "cash"
    text = f"{mode_hint or ''} {deposit_ledger or ''} {narration or ''}".lower()
    for word in _MODE_WORDS:
        if re.search(rf"\b{word}\b", text):
            return word
    if re.search(r"cheque|\bchq\b|\bdd\b", text):
        return "cheque"
    return "other"


def _date(value):
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None


def clean_row(row: dict, company: str):
    """One incoming Receipt voucher in a shape the rest of this module uses, or None when it is not usable."""
    no = str(row.get("voucher_no") or "").strip()
    day = _date(row.get("date"))
    vtype = str(row.get("voucher_type") or "").strip()
    if not no or not day or not company or not vtype.lower().startswith("receipt"):
        return None
    cancelled = bool(row.get("cancelled"))
    try:
        amount = Decimal(str(row.get("amount"))).quantize(Decimal("0.01")) if row.get("amount") not in (None, "") else None
    except InvalidOperation:
        amount = None
    if not cancelled and (amount is None or amount <= 0 or amount > MAX_AMOUNT):
        return None
    bank = _date(row.get("bank_date"))
    if bank and bank < day:      # a bank date before the voucher date is not believable: do not confirm on it
        bank = None
    narration = (str(row.get("narration") or "").strip()[:500] or None)
    deposit = (str(row.get("deposit_ledger") or "").strip()[:120] or None)
    return {
        "company": company.strip()[:120], "voucher_no": no[:60], "voucher_date": day,
        "party": (str(row.get("party") or "").strip()[:200] or None), "amount": amount, "narration": narration,
        "guid": (str(row.get("guid") or "").strip() or None), "cancelled": cancelled, "deposit_ledger": deposit,
        "reference": (str(row.get("reference") or "").strip()[:100] or None),
        "mode": guess_mode(deposit or "", str(row.get("mode_hint") or ""), narration or ""), "bank_date": bank,
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tally_fields(r: dict) -> dict:
    return {"source": "tally", "tally_company": r["company"], "tally_voucher_no": r["voucher_no"],
            "tally_voucher_date": r["voucher_date"].isoformat(), "tally_guid": r["guid"], "deposit_ledger": r["deposit_ledger"]}


def _confirm_fields(r: dict) -> dict:
    """Confirmed only when Tally shows a bank date; that date is the bank-credit date."""
    if not r["bank_date"]:
        return {}
    return {"status": "confirmed", "bank_credit_date": r["bank_date"].isoformat(), "confirmed_at": _now()}


def _new_receipt(client_id: int, r: dict) -> dict:
    row = {"client_id": client_id, "amount": str(r["amount"]), "mode": r["mode"], "reference": r["reference"],
           "received_on": r["voucher_date"].isoformat(), "bank_credit_date": None, "status": "collected",
           "note": f"From Tally voucher {r['voucher_no']}"[:300], "recorded_by": None, **_tally_fields(r)}
    row.update(_confirm_fields(r))
    return row


def _link_update(receipt: dict, r: dict) -> dict:
    """The manual receipt keeps its own date, mode and note; it gains the Tally voucher, and is confirmed if Tally has a bank date."""
    upd = _tally_fields(r)
    if not receipt.get("reference") and r["reference"]:
        upd["reference"] = r["reference"]
    if receipt.get("status") == "collected":
        upd.update(_confirm_fields(r))
    return upd


def _chunks(items, n=CHUNK):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _load_clients(sb) -> dict:
    from order_engine import _fetch_all_pages
    rows = _fetch_all_pages(lambda a, b: (sb.schema("sales").from_("clients").select("id, business_name")
                                          .eq("status", "active").order("id").range(a, b)))
    by_name: dict = {}
    for c in rows:
        by_name.setdefault(norm_name(c["business_name"]), []).append(c["id"])
    return by_name


def _review_payload(r: dict, reason: str, candidates=None) -> dict:
    return {"company": r["company"], "voucher_no": r["voucher_no"], "voucher_date": r["voucher_date"].isoformat(),
            "party": r["party"], "amount": str(r["amount"]), "narration": r["narration"], "mode": r["mode"],
            "reference": r["reference"], "bank_date": r["bank_date"].isoformat() if r["bank_date"] else None,
            "deposit_ledger": r["deposit_ledger"], "guid": r["guid"], "reason": reason,
            "candidate_receipt_ids": sorted(candidates) if candidates else None, "status": "open"}


def sync_receipts(rows: list, company: str, commit: bool = True) -> dict:
    """Store Receipt vouchers as receipts. Without commit nothing is written: it reports what would happen."""
    from payments_ledger import ledger_as_on
    sb = _sb()
    as_on = ledger_as_on()
    if not as_on:
        raise ValueError("Set the opening balances first (Payments tab). Tally receipts dated before that day are already inside them, "
                         "so they can only be read once it is set.")
    summary = {"received": len(rows or []), "skipped": 0, "before_opening": 0, "added": 0, "linked": 0, "updated": 0,
               "voided": 0, "unchanged": 0, "to_check": 0, "cancelled": 0}
    cleaned = []
    for raw in rows or []:
        r = clean_row(raw, company)
        if r is None:
            summary["skipped"] += 1
        elif r["voucher_date"] < as_on:
            summary["before_opening"] += 1
        else:
            cleaned.append(r)
    cleaned.sort(key=lambda r: (r["voucher_date"], r["voucher_no"]))
    if not cleaned:
        return {"ok": True, "committed": bool(commit), "summary": summary, "review": []}

    numbers = sorted({r["voucher_no"] for r in cleaned})
    stored, reviews = {}, {}
    for part in _chunks(numbers):
        for s in (sb.schema("sales").from_("receipts")
                  .select("id, client_id, amount, status, bank_credit_date, received_on, reference, tally_voucher_no, tally_voucher_date")
                  .eq("tally_company", cleaned[0]["company"]).in_("tally_voucher_no", part).execute().data or []):
            stored[(s["tally_voucher_no"], str(s["tally_voucher_date"]))] = s
        for v in (sb.schema("sales").from_("tally_receipt_review").select("id, voucher_no, voucher_date, status")
                  .eq("company", cleaned[0]["company"]).in_("voucher_no", part).execute().data or []):
            reviews[(v["voucher_no"], str(v["voucher_date"]))] = v

    by_name = _load_clients(sb)
    manual: dict = {}            # client_id -> unlinked manual receipts, loaded once per client that needs it
    used: set = set()            # manual receipts already linked in this run

    def manual_for(client_id):
        if client_id not in manual:
            manual[client_id] = (sb.schema("sales").from_("receipts")
                                 .select("id, client_id, amount, status, received_on, reference")
                                 .eq("client_id", client_id).eq("source", "manual").is_("tally_voucher_no", "null")
                                 .neq("status", "bounced").execute().data or [])
        return manual[client_id]

    inserts, updates, review_up, review_done = [], [], [], []
    for r in cleaned:
        key = (r["voucher_no"], r["voucher_date"].isoformat())
        rec = stored.get(key)
        if rec:
            if r["cancelled"]:
                if rec["status"] != "bounced":
                    updates.append((rec["id"], {"status": "bounced", "note": "Cancelled in Tally"}))
                    summary["voided"] += 1
                else:
                    summary["unchanged"] += 1
                continue
            if rec["status"] == "bounced":
                summary["unchanged"] += 1
                continue
            upd = {}
            if Decimal(str(rec["amount"])) != r["amount"]:
                upd["amount"] = str(r["amount"])
            if r["bank_date"] and str(rec.get("bank_credit_date") or "") != r["bank_date"].isoformat():
                upd.update({"bank_credit_date": r["bank_date"].isoformat()})
                if rec["status"] == "collected":
                    upd.update({"status": "confirmed", "confirmed_at": _now()})
            if upd:
                updates.append((rec["id"], upd))
                summary["updated"] += 1
            else:
                summary["unchanged"] += 1
            continue
        if r["cancelled"]:
            summary["cancelled"] += 1
            continue
        rv = reviews.get(key)
        if rv and rv["status"] == "dismissed":
            summary["unchanged"] += 1
            continue
        ids = by_name.get(norm_name(r["party"]), [])
        if len(ids) != 1:
            review_up.append(_review_payload(r, "party_not_found" if not ids else "party_ambiguous"))
            summary["to_check"] += 1
            continue
        client_id = ids[0]
        cands = [m for m in manual_for(client_id) if m["id"] not in used and Decimal(str(m["amount"])) == r["amount"]
                 and abs((_date(m["received_on"]) - r["voucher_date"]).days) <= LINK_WINDOW_DAYS]
        if len(cands) > 1:
            review_up.append(_review_payload(r, "possible_duplicate", [m["id"] for m in cands]))
            summary["to_check"] += 1
            continue
        if rv:
            review_done.append(rv["id"])
        if len(cands) == 1:
            used.add(cands[0]["id"])
            updates.append((cands[0]["id"], _link_update(cands[0], r)))
            summary["linked"] += 1
        else:
            inserts.append(_new_receipt(client_id, r))
            summary["added"] += 1

    if commit:
        _write(sb, inserts, updates, review_up, review_done)
    return {"ok": True, "committed": bool(commit), "summary": summary,
            "review": [{k: v[k] for k in ("voucher_no", "voucher_date", "party", "amount", "reason")} for v in review_up[:100]]}


def _write(sb, inserts, updates, review_up, review_done):
    for part in _chunks(inserts, 100):
        try:
            sb.schema("sales").from_("receipts").insert(part).execute()
        except Exception:
            # a voucher stored by someone else a moment ago: go one by one and skip the ones that already exist
            for row in part:
                try:
                    sb.schema("sales").from_("receipts").insert(row).execute()
                except Exception:
                    pass
    for receipt_id, upd in updates:
        sb.schema("sales").from_("receipts").update(upd).eq("id", receipt_id).execute()
    for part in _chunks(review_up, 100):
        sb.schema("sales").from_("tally_receipt_review").upsert(part, on_conflict="company,voucher_no,voucher_date").execute()
    for review_id in review_done:
        sb.schema("sales").from_("tally_receipt_review").update({"status": "resolved", "resolved_at": _now()}).eq("id", review_id).execute()


# ── Vouchers waiting for a person ────────────────────────────────────────────────────────────────────────
REASON_TEXT = {"party_not_found": "No client has this name", "party_ambiguous": "More than one client has this name",
               "possible_duplicate": "Looks like a payment already entered here"}


def list_review(status: str = "open", limit: int = 100) -> list:
    sb = _sb()
    rows = (sb.schema("sales").from_("tally_receipt_review").select("*").eq("status", status)
            .order("voucher_date", desc=True).limit(max(1, min(limit, 300))).execute().data or [])
    cand_ids = sorted({i for r in rows for i in (r.get("candidate_receipt_ids") or [])})
    cands = {}
    if cand_ids:
        for c in (sb.schema("sales").from_("receipts").select("id, client_id, amount, mode, reference, received_on, status")
                  .in_("id", cand_ids).execute().data or []):
            cands[c["id"]] = c
    return [{**r, "reason_text": REASON_TEXT.get(r["reason"], r["reason"]),
             "candidates": [cands[i] for i in (r.get("candidate_receipt_ids") or []) if i in cands]} for r in rows]


def count_open() -> int:
    return len(_sb().schema("sales").from_("tally_receipt_review").select("id").eq("status", "open").execute().data or [])


def _review_as_row(v: dict) -> dict:
    return {"company": v["company"], "voucher_no": v["voucher_no"], "voucher_date": _date(v["voucher_date"]), "party": v.get("party"),
            "amount": Decimal(str(v["amount"])), "narration": v.get("narration"), "guid": v.get("guid"), "cancelled": False,
            "deposit_ledger": v.get("deposit_ledger"), "reference": v.get("reference"), "mode": v.get("mode") or "other",
            "bank_date": _date(v.get("bank_date")) if v.get("bank_date") else None}


def resolve_review(review_id: int, action: str, user_id: int, receipt_id: int | None = None) -> dict:
    """dismiss: not a client payment, ignore it. link: it is the same payment as an existing receipt.
    add: it is a new payment. link and add apply to a possible duplicate; for an unknown name, fix the name and read again."""
    sb = _sb()
    rows = sb.schema("sales").from_("tally_receipt_review").select("*").eq("id", review_id).limit(1).execute().data
    if not rows:
        raise ValueError("Not found")
    v = rows[0]
    if v["status"] != "open":
        raise ValueError(f"This was already {v['status']}")
    done = {"status": "resolved" if action in ("link", "add") else "dismissed", "resolved_by": user_id, "resolved_at": _now()}
    if action == "dismiss":
        sb.schema("sales").from_("tally_receipt_review").update(done).eq("id", review_id).eq("status", "open").execute()
        return {"status": "dismissed"}
    if action not in ("link", "add"):
        raise ValueError("Choose link, add or dismiss")
    if v["reason"] != "possible_duplicate":
        raise ValueError("Fix the client name in Tally or in Order Desk so they match, then read the file again. Or dismiss it if it is not a client payment.")
    cand_ids = v.get("candidate_receipt_ids") or []
    r = _review_as_row(v)
    if action == "link":
        if receipt_id not in cand_ids:
            raise ValueError("Pick one of the receipts shown")
        rec = sb.schema("sales").from_("receipts").select("id, client_id, status, reference").eq("id", receipt_id).limit(1).execute().data
        if not rec:
            raise ValueError("That receipt no longer exists")
        sb.schema("sales").from_("receipts").update(_link_update(rec[0], r)).eq("id", receipt_id).execute()
    else:
        first = sb.schema("sales").from_("receipts").select("client_id").in_("id", cand_ids).limit(1).execute().data
        if not first:
            raise ValueError("The receipts this was compared with are gone. Dismiss it and read the file again.")
        sb.schema("sales").from_("receipts").insert(_new_receipt(first[0]["client_id"], r)).execute()
    sb.schema("sales").from_("tally_receipt_review").update(done).eq("id", review_id).execute()
    return {"status": done["status"]}
