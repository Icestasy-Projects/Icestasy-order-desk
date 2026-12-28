"""Sales MIS by business unit: month to date, today, projection, clients ordered, credit notes,
daily trend and product mix. All sales figures are pre-GST (orders.total_amount).

Business unit lives on sales.clients.business_unit as "<city> - <B2B|B2C|Agent|Key Agent>".
Sales count orders in a billable status (approved, dispatched, delivered), by the Indian day the
order was created. The projection is month-to-date sales per working day (Sundays excluded)
times the working days in the month.

`build_sales_mis` is a pure function of already-fetched rows so it can be tested without a
database; `sales_mis` does the fetching.
"""
import calendar
from datetime import date, datetime, timedelta, timezone

import order_engine as oe
from order_status import BILLABLE

# Rows of the main table, in order: (label, business unit). Rows with no sales still show.
STANDARD_ROWS = [
    ("Mumbai Clients", "Mumbai - B2B"),
    ("Pune Clients", "Pune - B2B"),
    ("Bengaluru Clients", "Bengaluru - B2B"),
    ("Delhi Clients", "Delhi - B2B"),
    ("Hyderabad Clients", "Hyderabad - B2B"),
    ("Rest of India Clients", "Rest of India - B2B"),
    ("Rest of India Distributors", "Rest of India - Agent"),
    ("Rest of India Key Distributors", "Rest of India - Key Agent"),
]
B2C_LABEL = "B2C Customers"
UNASSIGNED_LABEL = "Not assigned"
BU_BY_LABEL = {label: bu for label, bu in STANDARD_ROWS}

# Region heads see only their own city's business units.
HEAD_ROLE_TO_BU_CITY = {
    "mumbai_head": "Mumbai", "pune_head": "Pune", "bangalore_head": "Bengaluru",
    "hyderabad_head": "Hyderabad", "delhi_head": "Delhi", "roi_head": "Rest of India",
}

PRODUCT_LINES = ["Bulk 4L", "12 Cups", "Signature", "Other packs", "No item detail"]
TREND_DAYS = 14


def working_days(year: int, month: int, upto_day: int | None = None) -> int:
    """Days in the month (up to `upto_day`) that are not Sundays."""
    last = calendar.monthrange(year, month)[1]
    end = last if upto_day is None else min(upto_day, last)
    return sum(1 for d in range(1, end + 1) if date(year, month, d).weekday() != 6)


def label_for_bu(bu: str | None) -> str:
    if not bu:
        return UNASSIGNED_LABEL
    if bu.endswith(" - B2C"):
        return B2C_LABEL
    for label, known in STANDARD_ROWS:
        if known == bu:
            return label
    return bu   # an unusual combination still gets its own row so nothing is hidden


def product_line(flavour: str | None, pack: str | None) -> str:
    if (flavour or "").strip().lower().startswith("signature"):
        return "Signature"
    p = (pack or "").strip().lower()
    if p == "4l bulk":
        return "Bulk 4L"
    if p in ("12 cups", "12 pack"):
        return "12 Cups"
    return "Other packs"


def _bu_city(bu: str | None) -> str | None:
    return bu.split(" - ")[0] if bu else None


def build_sales_mis(day: date, orders: list, lines: list, credit_notes: list,
                    client_bu: dict, role: str | None = None, bu: str | None = None) -> dict:
    """orders: {id, client_id, status, total_amount, created_at}; lines: {order_id, line_total,
    flavour, pack}; credit_notes: {client_id, amount, created_at}; client_bu: {client_id: bu|None}."""
    month_start = day.replace(day=1)
    wd_total = working_days(day.year, day.month)
    wd_elapsed = working_days(day.year, day.month, day.day)
    # A region head is always limited to their own city; anyone else can narrow to the location picked on the page.
    head_city = HEAD_ROLE_TO_BU_CITY.get(role or "") or oe.BU_REGION_NAME.get(bu or "")

    def in_scope(client_id) -> bool:
        if head_city is None:
            return True
        return _bu_city(client_bu.get(client_id)) == head_city

    sold = [o for o in orders if o["status"] in BILLABLE and in_scope(o["client_id"])]
    for o in sold:
        o["_day"] = oe._ist_date_str(o["created_at"])

    rows: dict[str, dict] = {}

    def row(label):
        return rows.setdefault(label, {"label": label, "mtd": 0.0, "today": 0.0, "clients": set(),
                                       "credit_notes": 0.0, "products": {}})

    trend_start = day - timedelta(days=TREND_DAYS - 1)
    trend: dict[str, float] = {(trend_start + timedelta(days=i)).isoformat(): 0.0 for i in range(TREND_DAYS)}
    order_label: dict[int, str] = {}
    for o in sold:
        d = o["_day"]
        amount = float(o["total_amount"] or 0)
        if d in trend:
            trend[d] += amount
        if not (month_start.isoformat() <= d <= day.isoformat()):
            continue
        label = label_for_bu(client_bu.get(o["client_id"]))
        r = row(label)
        r["mtd"] += amount
        if d == day.isoformat():
            r["today"] += amount
        r["clients"].add(o["client_id"])
        order_label[o["id"]] = label

    # Product mix: each order's items; whatever the items don't explain goes to "No item detail"
    # so every row adds up to its month-to-date sales.
    by_order: dict[int, float] = {}
    for l in lines:
        label = order_label.get(l["order_id"])
        if label is None:
            continue
        amount = float(l["line_total"] or 0)
        by_order[l["order_id"]] = by_order.get(l["order_id"], 0.0) + amount
        p = rows[label]["products"]
        key = product_line(l.get("flavour"), l.get("pack"))
        p[key] = p.get(key, 0.0) + amount
    for o in sold:
        label = order_label.get(o["id"])
        if label is None:
            continue
        rest = round(float(o["total_amount"] or 0) - by_order.get(o["id"], 0.0), 2)
        if abs(rest) >= 0.01:
            p = rows[label]["products"]
            p["No item detail"] = p.get("No item detail", 0.0) + rest

    for c in credit_notes:
        if not in_scope(c["client_id"]):
            continue
        d = oe._ist_date_str(c["created_at"])
        if month_start.isoformat() <= d <= day.isoformat():
            row(label_for_bu(client_bu.get(c["client_id"])))["credit_notes"] += float(c["amount"] or 0)

    # Row order: the standard rows (all of them for Admin, only the head's city for a head),
    # B2C, then anything unusual, then clients without a business unit.
    wanted = []
    for label, bu in STANDARD_ROWS:
        if head_city is None or _bu_city(bu) == head_city:
            wanted.append(label)
    if B2C_LABEL in rows:
        wanted.append(B2C_LABEL)
    extra = sorted(l for l in rows if l not in wanted and l != UNASSIGNED_LABEL)
    wanted += extra
    if UNASSIGNED_LABEL in rows:
        wanted.append(UNASSIGNED_LABEL)

    def finish(r):
        mtd = round(r["mtd"], 2)
        return {
            "label": r["label"], "mtd": mtd, "today": round(r["today"], 2),
            "projection": round(mtd / wd_elapsed * wd_total, 2) if wd_elapsed else 0.0,
            "clients": len(r["clients"]), "credit_notes": round(r["credit_notes"], 2),
            "net": round(mtd - r["credit_notes"], 2),
            "products": {k: round(v, 2) for k, v in r["products"].items()},
        }

    out_rows = [finish(rows.get(l) or row(l)) for l in wanted]
    all_clients = set()
    for r in rows.values():
        all_clients |= r["clients"]
    total_mtd = round(sum(r["mtd"] for r in out_rows), 2)
    total_products: dict[str, float] = {}
    for r in out_rows:
        for k, v in r["products"].items():
            total_products[k] = round(total_products.get(k, 0.0) + v, 2)
    total = {
        "label": "Total", "mtd": total_mtd,
        "today": round(sum(r["today"] for r in out_rows), 2),
        "projection": round(total_mtd / wd_elapsed * wd_total, 2) if wd_elapsed else 0.0,
        "clients": len(all_clients),
        "credit_notes": round(sum(r["credit_notes"] for r in out_rows), 2),
        "net": round(sum(r["net"] for r in out_rows), 2),
        "products": total_products,
    }
    return {
        "date": day.isoformat(), "month_label": day.strftime("%B %Y"),
        "working_days": {"total": wd_total, "elapsed": wd_elapsed},
        "rows": out_rows, "total": total,
        "trend": [{"date": d, "sales": round(v, 2)} for d, v in trend.items()],
        "product_lines": PRODUCT_LINES,
        "scope": head_city or "All regions",
    }


def _ist_bounds(start: date, end: date) -> tuple[str, str]:
    return f"{start.isoformat()}T00:00:00+05:30", f"{end.isoformat()}T23:59:59.999+05:30"


def sales_mis(day: date, role: str | None = None, bu: str | None = None) -> dict:
    sb = oe._sb()
    month_start = day.replace(day=1)
    fetch_start = min(month_start, day - timedelta(days=TREND_DAYS - 1))
    lo, hi = _ist_bounds(fetch_start, day)
    orders = oe._fetch_all_pages(lambda a, b: (
        sb.schema("sales").from_("orders")
        .select("id, client_id, status, total_amount, created_at")
        .gte("created_at", lo).lte("created_at", hi).order("id").range(a, b)))

    month_lo, _ = _ist_bounds(month_start, day)
    month_order_ids = [o["id"] for o in orders
                       if o["status"] in BILLABLE and oe._ist_date_str(o["created_at"]) >= month_start.isoformat()]
    lines = []
    for i in range(0, len(month_order_ids), 600):
        for l in (sb.schema("sales").from_("order_lines")
                  .select("order_id, line_total, skus(pack_formats(name), flavours(name))")
                  .in_("order_id", month_order_ids[i:i + 600])
                  .in_("status", ["active", "delivered"]).execute().data or []):
            sku = l.get("skus") or {}
            lines.append({"order_id": l["order_id"], "line_total": l["line_total"],
                          "flavour": (sku.get("flavours") or {}).get("name"),
                          "pack": (sku.get("pack_formats") or {}).get("name")})

    cns = oe._fetch_all_pages(lambda a, b: (
        sb.schema("sales").from_("credit_notes")
        .select("client_id, amount, created_at")
        .neq("status", "cancelled").gte("created_at", month_lo).lte("created_at", hi)
        .order("id").range(a, b)))

    client_ids = sorted({o["client_id"] for o in orders} | {c["client_id"] for c in cns})
    client_bu = {}
    for i in range(0, len(client_ids), 600):
        for c in (sb.schema("sales").from_("clients").select("id, business_unit")
                  .in_("id", client_ids[i:i + 600]).execute().data or []):
            client_bu[c["id"]] = c.get("business_unit")
    return build_sales_mis(day, orders, lines, cns, client_bu, role, bu)
