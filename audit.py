"""Append-only audit trail (public.audit_log).

Written here for what only the app knows (who called which state-changing route, failed logins)
and by database triggers for what the database sees (role changes, payments, credit notes,
price and scheme-rate changes, new users, password changes, logins). See
migrations/start_audit_log.sql.

Logging is best effort: a failure to write must never break the request. Never log passwords,
tokens or request bodies; keep `detail` to small facts such as method and status code.
"""


def log_audit(action, *, actor_auth_id=None, actor_role=None, entity=None, entity_id=None,
              detail=None, ip=None):
    try:
        from order_engine import _sb
        _sb().schema("public").table("audit_log").insert({
            "app": "order_desk",
            "action": action,
            "actor_auth_id": actor_auth_id,
            "actor_role": actor_role,
            "entity": entity,
            "entity_id": entity_id,
            "detail": detail or {},
            "ip": ip,
        }).execute()
    except Exception:
        pass


def client_ip(headers, remote_addr=None):
    """First address in X-Forwarded-For (Vercel puts the real client first), else the socket peer."""
    fwd = headers.get("X-Forwarded-For", "")
    first = fwd.split(",")[0].strip() if fwd else ""
    return first or remote_addr or None
