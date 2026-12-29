"""New-client requests.

A salesperson who can't find a client asks for one to be added. An admin or accountant (the people who may manage
clients) approves, which creates the client through the normal `register_client` checks, or rejects with a reason.
Nothing here touches orders, prices or invoices.
"""
from __future__ import annotations

from datetime import datetime, timezone

import order_engine
from order_engine import _postgrest_term, find_client_duplicate, register_client

CLIENT_TYPES = ("horeca", "retail", "distributor")
MAX_LEN = {"business_name": 150, "primary_contact_phone": 20, "primary_contact_name": 100, "city": 60,
           "gstin": 20, "fssai_no": 20, "email": 120, "note": 500, "reject_reason": 300}
_COLUMNS = ("id, created_at, requested_by, business_name, primary_contact_phone, primary_contact_name, client_type, "
            "city, gstin, fssai_no, email, note, status, reviewed_by, reviewed_at, reject_reason, client_id")


def _clean(data: dict, key: str) -> str | None:
    value = " ".join(str(data.get(key) or "").split())
    if len(value) > MAX_LEN[key]:
        raise ValueError(f"{key.replace('_', ' ').capitalize()} is too long")
    return value or None


def _sb():
    return order_engine._sb()


def create_request(data: dict, user_id: int) -> dict:
    """Save a request. Refuses a client that already exists, and a second request for the same one."""
    sb = _sb()
    name = _clean(data, "business_name")
    phone = _clean(data, "primary_contact_phone")
    if not name:
        raise ValueError("Business name is required")
    if not phone:
        raise ValueError("Phone number is required")
    client_type = data.get("client_type") or "horeca"
    if client_type not in CLIENT_TYPES:
        raise ValueError("Pick a client type from the list")
    gstin = _clean(data, "gstin")
    fssai_no = _clean(data, "fssai_no")

    clash = find_client_duplicate(sb, _postgrest_term(name), _postgrest_term(phone) or None,
                                  _postgrest_term(gstin or "") or None, _postgrest_term(fssai_no or "") or None)
    if clash:
        raise ValueError(clash + ". Search for them when you place the order.")

    waiting = (sb.schema("sales").from_("client_requests").select("business_name, primary_contact_phone")
               .eq("status", "pending").execute().data or [])
    for w in waiting:
        if (w["business_name"] or "").strip().lower() == name.lower() or (w["primary_contact_phone"] or "").strip() == phone:
            raise ValueError(f"A request for {w['business_name']} is already waiting for approval")

    row = {
        "requested_by": user_id, "business_name": name, "primary_contact_phone": phone,
        "primary_contact_name": _clean(data, "primary_contact_name"), "client_type": client_type,
        "city": _clean(data, "city"), "gstin": gstin, "fssai_no": fssai_no,
        "email": _clean(data, "email"), "note": _clean(data, "note"),
    }
    return sb.schema("sales").from_("client_requests").insert(row).execute().data[0]


def _with_names(rows: list) -> list:
    ids = sorted({r[k] for r in rows for k in ("requested_by", "reviewed_by") if r.get(k)})
    names = {}
    if ids:
        names = {u["id"]: u.get("full_name") for u in
                 (_sb().schema("sales").from_("users").select("id, full_name").in_("id", ids).execute().data or [])}
    return [dict(r, requested_by_name=names.get(r["requested_by"]) or "a colleague",
                 reviewed_by_name=names.get(r.get("reviewed_by"))) for r in rows]


def list_requests(user_id: int, see_all: bool, status: str | None = None, limit: int = 50) -> dict:
    """Requests, newest first. Everyone sees their own; `see_all` (admin, accountant, Sales Admin) sees every one."""
    q = (_sb().schema("sales").from_("client_requests").select(_COLUMNS)
         .order("created_at", desc=True).limit(max(1, min(limit, 200))))
    if not see_all:
        q = q.eq("requested_by", user_id)
    if status in ("pending", "approved", "rejected"):
        q = q.eq("status", status)
    rows = _with_names(q.execute().data or [])
    pending = (_sb().schema("sales").from_("client_requests").select("id").eq("status", "pending").execute().data or []) if see_all else \
        [r for r in rows if r["status"] == "pending"]
    return {"requests": rows, "pending_count": len(pending)}


def _get(request_id: int) -> dict:
    rows = _sb().schema("sales").from_("client_requests").select(_COLUMNS).eq("id", request_id).limit(1).execute().data
    if not rows:
        raise ValueError("Request not found")
    return rows[0]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def approve(request_id: int, reviewer_id: int) -> dict:
    """Create the client from the request. The request is claimed first so a double click can't add the client twice,
    and handed back to 'pending' if the client can't be created (for example it now exists)."""
    sb = _sb()
    req = _get(request_id)
    if req["status"] != "pending":
        raise ValueError(f"This request was already {req['status']}")
    claimed = (sb.schema("sales").from_("client_requests")
               .update({"status": "approved", "reviewed_by": reviewer_id, "reviewed_at": _now()})
               .eq("id", request_id).eq("status", "pending").execute().data)
    if not claimed:
        raise ValueError("Someone else just reviewed this request")
    try:
        client = register_client({
            "business_name": req["business_name"], "primary_contact_phone": req["primary_contact_phone"],
            "primary_contact_name": req["primary_contact_name"], "client_type": req["client_type"],
            "city": req["city"], "gstin": req["gstin"], "fssai_no": req["fssai_no"], "email": req["email"],
        }, registered_by=req["requested_by"])
    except Exception:
        sb.schema("sales").from_("client_requests").update(
            {"status": "pending", "reviewed_by": None, "reviewed_at": None}).eq("id", request_id).execute()
        raise
    sb.schema("sales").from_("client_requests").update({"client_id": client["id"]}).eq("id", request_id).execute()
    return {"request_id": request_id, "client": client}


def reject(request_id: int, reviewer_id: int, reason: str | None) -> dict:
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise ValueError("Give a reason so the salesperson knows what to do")
    if len(reason) > MAX_LEN["reject_reason"]:
        raise ValueError("Reason is too long")
    sb = _sb()
    req = _get(request_id)
    if req["status"] != "pending":
        raise ValueError(f"This request was already {req['status']}")
    done = (sb.schema("sales").from_("client_requests")
            .update({"status": "rejected", "reviewed_by": reviewer_id, "reviewed_at": _now(), "reject_reason": reason})
            .eq("id", request_id).eq("status", "pending").execute().data)
    if not done:
        raise ValueError("Someone else just reviewed this request")
    return done[0]
