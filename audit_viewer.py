"""Read side of the audit trail (public.audit_log), for the admin's Activity page.

Turns raw rows into plain sentences: who, what, when. Passwords and tokens are never in the log, and any detail key that
looks like one is hidden here as well. Reading is admin only (see the route in app.py); nothing here writes.
"""
import re
from datetime import date, timedelta

PAGE_SIZE = 50
_LOGIN_ACTIONS = {"login", "login_failed", "logout"}
_SECRET_KEY = re.compile(r"pass|secret|token|hash|key", re.I)

# (method or None, path pattern, sentence). First match wins. Ids in the path stay visible as "#id".
_ROUTES = [
    (None, r"^/api/orders$", "Created an order"),
    (None, r"^/api/orders/(\d+)/cancel$", "Cancelled order #{0}"),
    (None, r"^/api/orders/(\d+)/put-on-hold$", "Put order #{0} on hold"),
    (None, r"^/api/orders/(\d+)/release-hold$", "Released the hold on order #{0}"),
    (None, r"^/api/orders/(\d+)/same-day$", "Edited order #{0} (same day)"),
    ("PUT", r"^/api/admin/orders/(\d+)$", "Edited order #{0}"),
    (None, r"^/api/dashboard/orders/(\d+)/approve$", "Approved order #{0}"),
    (None, r"^/api/dashboard/orders/(\d+)/reject$", "Rejected order #{0}"),
    (None, r"^/api/dashboard/orders/(\d+)/mark-paid$", "Marked order #{0} paid"),
    (None, r"^/api/dashboard/orders/(\d+)/complete$", "Completed order #{0}"),
    (None, r"^/api/dashboard/orders/(\d+)/credit-notes$", "Issued a credit note on order #{0}"),
    (None, r"^/api/credit-notes/(\d+)/cancel$", "Cancelled credit note #{0}"),
    (None, r"^/api/scheme/issue$", "Issued the month's scheme credit notes"),
    (None, r"^/api/payments/client/(\d+)/receipt$", "Recorded a receipt for client #{0}"),
    (None, r"^/api/payments/receipts/(\d+)/confirm$", "Confirmed receipt #{0}"),
    (None, r"^/api/payments/receipts/(\d+)/bounce$", "Marked receipt #{0} bounced"),
    (None, r"^/api/payments/opening-balances$", "Set opening balances"),
    (None, r"^/api/clients$", "Added a client"),
    (None, r"^/api/client-requests$", "Asked for a new client to be added"),
    (None, r"^/api/client-requests/(\d+)/approve$", "Approved client request #{0}"),
    (None, r"^/api/client-requests/(\d+)/reject$", "Rejected client request #{0}"),
    (None, r"^/api/admin/mis-data/party-unit$", "Placed a Tally ledger in a business unit for the MIS report"),
    (None, r"^/api/admin/mis-data/import$", "Loaded MIS report data from the old workbooks"),
    (None, r"^/api/admin/tally-report$", "Checked or loaded a Tally report"),
    (None, r"^/api/admin/sales-history/done$", "Imported past sales from the old workbook"),
    (None, r"^/api/admin/clients/bulk-delete$", "Deleted clients in bulk"),
    (None, r"^/api/admin/clients/bulk-move$", "Moved clients in bulk"),
    (None, r"^/api/admin/clients/bulk-business-unit$", "Set or confirmed business units in bulk"),
    (None, r"^/api/admin/clients/bulk-edit$", "Edited clients in bulk"),
    (None, r"^/api/admin/clients/import", "Imported clients"),
    (None, r"^/api/clients/(\d+)", "Changed client #{0}"),
    (None, r"^/api/team/(\d+)/reset-password$", "Reset the password of team member #{0}"),
    (None, r"^/api/team/(\d+)/permanent$", "Permanently deleted team member #{0}"),
    ("DELETE", r"^/api/team/(\d+)$", "Deactivated team member #{0}"),
    (None, r"^/api/team/(\d+)$", "Changed team member #{0}"),
    ("POST", r"^/api/team$", "Added a team member"),
    (None, r"^/api/admin/skus/(\d+)/price$", "Changed the price of SKU #{0}"),
    (None, r"^/api/admin/skus/(\d+)/status$", "Changed the status of SKU #{0}"),
    (None, r"^/api/admin/flavours", "Changed flavours"),
    (None, r"^/api/stock-requests/(\d+)/(approve|reject)$", "Reviewed stock request #{0}"),
    (None, r"^/api/tally/batches$", "Made a Tally export file"),
    (None, r"^/api/tally/export-since$", "Set the Tally export start date"),
    (None, r"^/api/admin/tally/match-upload$", "Uploaded a Tally Day Book"),
    (None, r"^/api/admin/tally/receipts-upload$", "Read receipts from a Tally Day Book"),
    (None, r"^/api/payments/tally-review/(\d+)/resolve$", "Settled Tally receipt #{0} that needed a look"),
    (None, r"^/api/parse$", "Parsed an order message"),
]
_DB_ACTIONS = {"insert": "Added", "update": "Changed", "delete": "Deleted"}
_ENTITIES = {
    "sales.orders": "an order", "sales.clients": "a client", "sales.client_requests": "a client request", "sales.users": "a team member", "sales.payments": "a payment",
    "sales.receipts": "a receipt", "sales.credit_notes": "a credit note", "sales.sku_prices": "a price",
    "sales.scheme_rules": "a scheme rate", "sales.company_settings": "a company setting",
    "sales.tally_vouchers": "a Tally voucher", "sales.tally_receipt_review": "a Tally receipt to check", "sales.tally_export_batches": "a Tally export file",
    "production.user_profiles": "an Ops user profile", "auth.users": "a login account", "auth.sessions": "a session",
}
_SPECIAL = {
    "login": "Signed in", "logout": "Signed out", "login_failed": "Failed sign-in",
    "password_changed": "Password changed", "user_created": "Login account created", "ban_changed": "Login account locked or unlocked",
    "opening_balances_set": "Set opening balances",
}


def _clip(v, n=60):
    s = "—" if v is None or v == "" else str(v)
    return s if len(s) <= n else s[: n - 1] + "…"


def _changes_text(changes) -> str:
    if not isinstance(changes, dict):
        return ""
    parts = []
    for k, v in list(changes.items())[:8]:
        if _SECRET_KEY.search(k):
            parts.append(f"{k} changed")
        elif isinstance(v, dict) and ("from" in v or "to" in v):
            parts.append(f"{k}: {_clip(v.get('from'))} → {_clip(v.get('to'))}")
        else:
            parts.append(f"{k}: {_clip(v)}")
    more = len(changes) - 8
    return "; ".join(parts) + (f"; and {more} more" if more > 0 else "")


def describe(row: dict) -> dict:
    """{title, detail, kind} for one audit row."""
    action, entity, detail = row.get("action") or "", row.get("entity") or "", row.get("detail") or {}
    method = str(detail.get("method") or "").upper()
    if action == "api_request":
        title = f"{method} {entity}".strip()
        for m, pat, text in _ROUTES:
            hit = re.match(pat, entity)
            if hit and (m is None or m == method):
                title = text.format(*hit.groups())
                break
        status = detail.get("status")
        note = f"refused ({status})" if isinstance(status, int) and status >= 400 else ""
        return {"title": title, "detail": note, "kind": "action"}
    if action == "backup_downloaded":
        part = detail.get("part") or "all"
        return {"title": "Downloaded a data backup" + ("" if part == "all" else f" (part: {part})"),
                "detail": f"{detail.get('rows', 0)} rows from {detail.get('tables', 0)} tables", "kind": "action"}
    if action in _SPECIAL:
        who = detail.get("email")
        return {"title": _SPECIAL[action], "detail": _clip(who, 80) if who else "",
                "kind": "login" if action in _LOGIN_ACTIONS else "people"}
    if action in _DB_ACTIONS:
        what = _ENTITIES.get(entity, entity or "a record")
        ref = f" #{row['entity_id']}" if row.get("entity_id") else ""
        return {"title": f"{_DB_ACTIONS[action]} {what}{ref}", "detail": _changes_text(detail.get("changes")), "kind": "change"}
    return {"title": action.replace("_", " ").capitalize() or "Event", "detail": _changes_text(detail.get("changes")) or "", "kind": "other"}


def _names(sb, rows: list) -> dict:
    """Readable names for the records on this page: {(entity, entity_id): name}."""
    want = {}
    for r in rows:
        if r.get("entity_id") and r.get("entity") in ("sales.clients", "sales.orders", "sales.users", "auth.users"):
            want.setdefault(r["entity"], set()).add(str(r["entity_id"]))
    out = {}
    plan = {"sales.clients": ("clients", "id", "business_name"), "sales.orders": ("orders", "id", "order_no"),
            "sales.users": ("users", "id", "full_name"), "auth.users": ("users", "auth_user_id", "full_name")}
    for entity, ids in want.items():
        table, key, col = plan[entity]
        try:
            for rec in sb.schema("sales").from_(table).select(f"{key}, {col}").in_(key, sorted(ids)).execute().data or []:
                out[(entity, str(rec[key]))] = rec[col]
        except Exception:
            pass  # a name that cannot be looked up just stays as the id
    return out


def _day_start(d: str, plus: int = 0):
    return (date.fromisoformat(d[:10]) + timedelta(days=plus)).isoformat() + "T00:00:00+05:30"


def _safe(text: str) -> str:
    """Characters that cannot change a PostgREST filter."""
    return re.sub(r"[^A-Za-z0-9 _./@:#-]", "", text or "")[:60].strip()


def list_audit(kind="activity", from_date=None, to_date=None, q=None, page=1) -> dict:
    from order_engine import _sb
    sb = _sb()
    page = max(int(page or 1), 1)
    query = sb.schema("public").table("audit_log").select("id, at, app, action, actor_auth_id, actor_role, entity, entity_id, detail, ip", count="exact")
    if kind == "logins":
        query = query.in_("action", sorted(_LOGIN_ACTIONS))
    elif kind == "people":
        query = query.or_("action.in.(password_changed,user_created,ban_changed),entity.in.(sales.users,production.user_profiles,auth.users)")
        query = query.not_.in_("action", sorted(_LOGIN_ACTIONS))  # an account's own sign-ins are under "Sign-ins"
    elif kind != "everything":
        query = query.not_.in_("action", sorted(_LOGIN_ACTIONS))   # the default hides sign-ins, which are many and rarely the question
    if from_date:
        query = query.gte("at", _day_start(from_date))
    if to_date:
        query = query.lt("at", _day_start(to_date, 1))
    term = _safe(q)
    if term:
        query = query.or_(f"entity.ilike.*{term}*,entity_id.ilike.*{term}*,action.ilike.*{term}*")
    start = (page - 1) * PAGE_SIZE
    res = query.order("at", desc=True).order("id", desc=True).range(start, start + PAGE_SIZE - 1).execute()
    rows = res.data or []
    actors = {}
    ids = sorted({r["actor_auth_id"] for r in rows if r.get("actor_auth_id")})
    if ids:
        for u in sb.schema("sales").from_("users").select("auth_user_id, full_name, role").in_("auth_user_id", ids).execute().data or []:
            actors[u["auth_user_id"]] = u
    names = _names(sb, rows)
    out = []
    for r in rows:
        d = describe(r)
        label = names.get((r.get("entity"), str(r.get("entity_id"))))
        if label:
            d["title"] = re.sub(r" #" + re.escape(str(r["entity_id"])) + r"$", f" {label}", d["title"])
            if r.get("entity") == "auth.users" and r.get("action") in _SPECIAL:
                d["title"] += f": {label}"
        u = actors.get(r.get("actor_auth_id"))
        out.append({"id": r["id"], "at": r["at"], "title": d["title"], "detail": d["detail"], "kind": d["kind"],
                    "who": (u or {}).get("full_name") or ("An unknown user" if r.get("actor_auth_id") else ""),
                    "role": (u or {}).get("role") or r.get("actor_role") or "",
                    "ip": r.get("ip") or "", "source": "app" if r.get("app") == "order_desk" else "database"})
    total = res.count if res.count is not None else len(out)
    return {"ok": True, "rows": out, "total": total, "page": page, "page_size": PAGE_SIZE}
