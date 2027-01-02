"""Data behind the downloadable MIS report: daily outstandings history, packaging and misc by month, the old
distributors' typed outstandings, the client lists (Freezer Scheme, Cloud Kitchen) and the latest Pending Bills.

Everything here is for reports only: nothing reaches orders, payments, stock or Tally. The history and typed figures
come from `scripts/convert_mis_workbooks.py` through the admin "MIS data" card; Pending Bills come from the Tally
reports card. See migrations/add_mis_report_data.sql.
"""
from datetime import date

from insights import client_key

import order_engine as oe

INPUT_KEYS = ("pune_distributor_market_b2b", "pune_distributor_market_b2c", "bengaluru_distributor_market_b2b", "bengaluru_distributor_market_b2c", "bengaluru_distributor_bad_debts")
LIST_NAMES = ("freezer_scheme", "cloud_kitchen", "external_names")   # the last: the three External Outstandings row names
MAX_ROWS = 5000


class MisDataError(ValueError):
    pass


def _day(v, what):
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise MisDataError(f"{what} is not a date (YYYY-MM-DD)")


def _num(v, what, required=False):
    if v is None or v == "":
        if required:
            raise MisDataError(f"{what} is missing")
        return None
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        raise MisDataError(f"{what} is not a number")


def parse(data) -> dict:
    """Check the converter's file and return rows ready to save. Raises MisDataError naming the first problem."""
    if not isinstance(data, dict):
        raise MisDataError("This is not a MIS data file")
    os_daily, pkg, inputs, lists = data.get("os_daily") or [], data.get("pkg_misc") or [], data.get("inputs") or {}, data.get("lists") or {}
    if len(os_daily) > MAX_ROWS or len(pkg) > MAX_ROWS:
        raise MisDataError("The file is too big")
    daily = []
    for n, r in enumerate(os_daily, 1):
        if not isinstance(r, dict):
            raise MisDataError(f"Outstandings row {n} is not a record")
        days = r.get("days")
        if days is not None and not isinstance(days, dict):
            raise MisDataError(f"Outstandings row {n}: days must be a record")
        daily.append({"day": _day(r.get("day"), f"Outstandings row {n}: day").isoformat(),
                      "primary_os": _num(r.get("primary"), f"Outstandings row {n}: primary"),
                      "secondary_os": _num(r.get("secondary"), f"Outstandings row {n}: secondary"),
                      "days": {k: _num(v, f"Outstandings row {n}: days {k}") for k, v in (days or {}).items()} or None,
                      "source": "sheet"})
    pm = [{"month": _day(r.get("month"), f"Packaging row {n}: month").replace(day=1).isoformat(),
           "pkg": _num(r.get("pkg"), f"Packaging row {n}: packaging") or 0, "misc": _num(r.get("misc"), f"Packaging row {n}: misc") or 0}
          for n, r in enumerate(pkg, 1)]
    ins = {k: _num(v, f"Input {k}", True) for k, v in inputs.items() if k in INPUT_KEYS}
    cl = {}
    for name in LIST_NAMES:
        names = lists.get(name)
        if names is not None:
            if not isinstance(names, list) or not all(isinstance(x, str) and x.strip() for x in names):
                raise MisDataError(f"The {name.replace('_', ' ')} list must be a list of client names")
            cl[name] = [x.strip()[:200] for x in names][:200]
    if not (daily or pm or ins or cl):
        raise MisDataError("Nothing to import")
    return {"daily": daily, "pkg_misc": pm, "inputs": ins, "lists": cl}


def import_data(data) -> dict:
    """Save what the file holds. Days and months already there are replaced; lists are replaced as a whole."""
    p = parse(data)
    sb = oe._sb()
    t = lambda name: sb.schema("sales").from_(name)
    for i in range(0, len(p["daily"]), 500):
        t("mis_outstanding_daily").upsert(p["daily"][i:i + 500], on_conflict="day").execute()
    for i in range(0, len(p["pkg_misc"]), 500):
        t("mis_pkg_misc").upsert(p["pkg_misc"][i:i + 500], on_conflict="month").execute()
    if p["inputs"]:
        t("mis_inputs").upsert([{"key": k, "amount": v} for k, v in p["inputs"].items()], on_conflict="key").execute()
    for name, names in p["lists"].items():
        t("mis_client_lists").delete().eq("list_name", name).execute()
        if names:
            t("mis_client_lists").insert([{"list_name": name, "position": i, "client_name": n} for i, n in enumerate(names)]).execute()
    return {"days": len(p["daily"]), "months": len(p["pkg_misc"]), "inputs": len(p["inputs"]),
            "list_clients": sum(len(v) for v in p["lists"].values())}


def status() -> dict:
    sb = oe._sb()
    s = lambda name: sb.schema("sales").from_(name)
    days = s("mis_outstanding_daily").select("day", count="exact").order("day", desc=True).limit(1).execute()
    first = s("mis_outstanding_daily").select("day").order("day").limit(1).execute().data
    bills = s("pending_bills").select("company, as_on").execute().data or []
    by_company = {}
    for b in bills:
        by_company[b["company"]] = b["as_on"]
    return {"days": days.count or 0, "first": first[0]["day"] if first else None,
            "last": days.data[0]["day"] if days.data else None,
            "months": s("mis_pkg_misc").select("month", count="exact").limit(1).execute().count or 0,
            "inputs": s("mis_inputs").select("key", count="exact").limit(1).execute().count or 0,
            "list_clients": s("mis_client_lists").select("id", count="exact").limit(1).execute().count or 0,
            "pending_companies": by_company}


def save_pending(company: str, bills: list, as_on: date) -> dict:
    """Replace the stored Pending Bills of one Tally company with this snapshot."""
    sb = oe._sb()
    sb.schema("sales").from_("pending_bills").delete().eq("company", company).execute()
    rows = [{"company": company, "party": b["party"][:200], "ref_no": (b.get("ref_no") or "")[:80] or None,
             "bill_date": b["date"].isoformat() if b.get("date") else None, "pending": b["pending"], "as_on": as_on.isoformat()}
            for b in bills]
    for i in range(0, len(rows), 500):
        sb.schema("sales").from_("pending_bills").insert(rows[i:i + 500]).execute()
    return {"bills": len(rows), "company": company}


# ── ledgers that are not clients ─────────────────────────────────────────────────────────────────────────

INTER_COMPANY = "Inter-company"
CITIES = ("Mumbai", "Pune", "Bengaluru", "Delhi", "Hyderabad", "Rest of India")
UNIT_CHOICES = [f"{c} - {k}" for c in CITIES for k in ("B2B", "B2C", "Agent", "Key Agent")] + [INTER_COMPANY]


def party_units() -> dict:
    """{client_key(party): business unit} for ledgers an admin has placed."""
    rows = oe._fetch_all_pages(lambda a, b: oe._sb().schema("sales").from_("mis_party_units").select("party_key, business_unit")
                               .order("party_key").range(a, b))
    return {r["party_key"]: r["business_unit"] for r in rows}


def set_party_unit(party: str, unit: str) -> dict:
    party = " ".join(str(party or "").split())
    if not party:
        raise MisDataError("Name of the party is missing")
    sb = oe._sb().schema("sales").from_("mis_party_units")
    if not unit:
        sb.delete().eq("party_key", client_key(party)).execute()
        return {"party": party, "business_unit": None}
    if unit not in UNIT_CHOICES:
        raise MisDataError("That is not a business unit")
    sb.upsert({"party_key": client_key(party), "party": party[:200], "business_unit": unit}, on_conflict="party_key").execute()
    return {"party": party, "business_unit": unit}


def unmatched_parties(limit: int = 60) -> dict:
    """Saved Pending Bills whose party is neither an Order Desk client with a business unit nor placed by an admin:
    their money is in no row of the MIS report. Largest first."""
    sb = oe._sb()
    clients = oe._fetch_all_pages(lambda a, b: sb.schema("sales").from_("clients").select("business_name, business_unit")
                                  .not_.is_("business_unit", "null").order("id").range(a, b))
    known = {client_key(c["business_name"]) for c in clients} | set(party_units())
    bills = oe._fetch_all_pages(lambda a, b: sb.schema("sales").from_("pending_bills").select("party, pending").order("id").range(a, b))
    agg = {}
    for r in bills:
        k = client_key(r["party"])
        if k in known:
            continue
        x = agg.setdefault(k, {"party": r["party"], "pending": 0.0, "bills": 0})
        x["pending"] = round(x["pending"] + float(r["pending"]), 2)
        x["bills"] += 1
    rows = sorted(agg.values(), key=lambda x: -abs(x["pending"]))
    return {"total": round(sum(x["pending"] for x in rows), 2), "count": len(rows), "parties": rows[:limit], "choices": UNIT_CHOICES}
