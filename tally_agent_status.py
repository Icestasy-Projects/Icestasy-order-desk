"""Is the Tally agent alive? The agent reports after every run (see tally_agent/agent.py); the Tally panel shows how
long ago that was and whether Tally answered. One row per agent in `sales.tally_agent_status`.

The agent runs every 15 minutes, so a missing report is the signal: no report for QUIET_AFTER_MIN is amber, for
STALE_AFTER_MIN red. Only short facts are stored (company names, counts, a short error text): never vouchers or keys."""
from datetime import datetime, timezone

QUIET_AFTER_MIN = 35     # two missed 15-minute runs
STALE_AFTER_MIN = 120
MAX_COMPANIES = 20
DEFAULT_AGENT = "default"


def _sb():
    from order_engine import _sb as sb
    return sb()


def _now():
    return datetime.now(timezone.utc)


def _clip(v, n):
    return str(v or "").strip()[:n]


def _clean_companies(raw):
    out = []
    for c in (raw if isinstance(raw, list) else [])[:MAX_COMPANIES]:
        if not isinstance(c, dict) or not str(c.get("name") or "").strip():
            continue
        item = {"name": _clip(c.get("name"), 120), "ok": bool(c.get("ok")), "error": _clip(c.get("error"), 200) or None}
        for k in ("vouchers", "receipts"):
            v = c.get(k)
            item[k] = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None
        out.append(item)
    return out


def record_heartbeat(payload: dict) -> dict:
    """Store one report from the agent. Returns a small summary."""
    payload = payload if isinstance(payload, dict) else {}
    agent = _clip(payload.get("agent"), 60) or DEFAULT_AGENT
    companies = _clean_companies(payload.get("companies"))
    all_ok = bool(companies) and all(c["ok"] for c in companies)
    now = _now().isoformat()
    row = {"agent_id": agent, "last_seen_at": now, "version": _clip(payload.get("version"), 40) or None,
           "companies": companies, "last_error": next((c["error"] for c in companies if c["error"]), None)}
    if all_ok:
        row["last_ok_at"] = now
    sb = _sb().schema("sales").from_("tally_agent_status")
    sb.upsert([row], on_conflict="agent_id").execute()
    return {"ok": True, "companies": len(companies), "all_ok": all_ok}


def agent_status(now=None) -> dict:
    """What the Tally panel shows. state: never | ok | problem | quiet | stale."""
    rows = (_sb().schema("sales").from_("tally_agent_status").select("*").order("last_seen_at", desc=True).limit(1)
            .execute().data or [])
    if not rows:
        return {"state": "never", "label": "No Tally agent has reported yet."}
    r = rows[0]
    now = now or _now()
    seen = datetime.fromisoformat(str(r["last_seen_at"]).replace("Z", "+00:00"))
    minutes = max(0, int((now - seen).total_seconds() // 60))
    companies = r.get("companies") or []
    bad = [c for c in companies if not c.get("ok")]
    if minutes >= STALE_AFTER_MIN:
        state = "stale"
    elif minutes >= QUIET_AFTER_MIN:
        state = "quiet"
    elif bad or not companies:
        state = "problem"
    else:
        state = "ok"
    return {"state": state, "minutes_ago": minutes, "last_seen_at": r["last_seen_at"], "last_ok_at": r.get("last_ok_at"),
            "version": r.get("version"), "companies": companies, "problem_companies": [c["name"] for c in bad],
            "last_error": r.get("last_error")}
