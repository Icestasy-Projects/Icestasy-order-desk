"""Sales analysis for the MIS page: any period, compared with the one before or the same one last year, split by
business unit, city, salesperson, client, flavour, pack, product line or weekday, with drill-down filters, trend,
client analysis and an Excel export.

All sales figures are before GST. Sales are billable orders (approved, dispatched, delivered) by the Indian day the
order was created, the same rule as the rest of the MIS. Every order is spread over its item lines, and whatever the
lines do not explain becomes a "No item detail" line, so any split adds up to the same total.

`analyse`, `client_analysis` and `build_workbook` are pure functions of already-fetched rows so they are tested without a
database; the `load_*` functions fetch them from the read-only views `sales.v_order_facts` and `sales.v_line_facts`.
"""
import calendar
import io
import statistics
from datetime import date, timedelta

import order_engine as oe
import sales_history
from mis_sales import HEAD_ROLE_TO_BU_CITY, PRODUCT_LINES, label_for_bu, product_line

DIMENSIONS = {
    "bu": "Business unit", "city": "City", "rep": "Salesperson", "client": "Client", "product": "Product line",
    "flavour": "Flavour", "pack": "Pack", "weekday": "Weekday", "month": "Month",
}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
NO_DETAIL = "No item detail"
NOT_SET = "Not set"
HISTORY_DAYS = 400
MAX_ROWS = 300          # rows returned for one split
MAX_FACETS = 80
MAX_SPAN_DAYS = 1100    # longest period one request may ask for (about three years)
ITEM_DIMS = ('product', 'flavour', 'pack')
ITEM_DETAIL_DAYS = 400  # longer periods skip the item lines unless a split or filter needs them: much less to fetch


# ── dates ──────────────────────────────────────────────────────────────────────────────────────────────────

def parse_day(value, name="date") -> date:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be YYYY-MM-DD")


def _same_day_last_year(d: date) -> date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:      # 29 February
        return d.replace(year=d.year - 1, day=28)


def comparison_window(start: date, end: date, mode: str):
    """(start, end, label) of the period to compare with, or None."""
    if mode == "yoy":
        return _same_day_last_year(start), _same_day_last_year(end), "same period last year"
    if mode == "prev":
        days = (end - start).days + 1
        return start - timedelta(days=days), start - timedelta(days=1), "previous period"
    return None


def auto_grain(start: date, end: date) -> str:
    days = (end - start).days + 1
    return "day" if days <= 45 else ("week" if days <= 200 else "month")


def _bucket_starts(start: date, end: date, grain: str) -> list:
    if grain == "month":
        out, cur = [], start.replace(day=1)
        while cur <= end:
            out.append(cur)
            cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
        return out
    step = 1 if grain == "day" else 7
    return [start + timedelta(days=i) for i in range(0, (end - start).days + 1, step)]


def _bucket_index(d: date, start: date, grain: str) -> int:
    if grain == "month":
        return (d.year - start.year) * 12 + d.month - start.month
    return (d - start).days // (1 if grain == "day" else 7)


# ── facts ──────────────────────────────────────────────────────────────────────────────────────────────────

def client_key(name) -> str:
    """One client, however the name was spaced or capitalised in the old workbook and in Order Desk."""
    return " ".join(str(name or "").lower().split()) or "(no name)"


def _client_city_of(bu, client_city):
    if bu:
        return bu.split(" - ")[0]
    return (client_city or "").strip() or "Rest of India"


def build_facts(orders: list, lines: list) -> list:
    """One fact per item line, plus a "No item detail" line for any part of an order the lines do not explain."""
    by_order: dict = {}
    for l in lines:
        by_order.setdefault(l["order_id"], []).append(l)
    facts, names = [], {}
    for o in orders:
        key = client_key(o.get("client_name"))
        names.setdefault(key, o.get("client_name") or "(no name)")     # one display name per client
        base = {
            "order_id": o["order_id"], "date": str(o["order_date"])[:10], "client_id": key,
            "client": names[key], "bu": label_for_bu(o.get("business_unit")),
            "bu_raw": o.get("business_unit"), "bu_source": o.get("business_unit_source"),
            "city": _client_city_of(o.get("business_unit"), o.get("client_city")),
            "rep": o.get("salesperson_name") or NOT_SET,
        }
        explained = 0.0
        for l in by_order.get(o["order_id"], []):
            amount = float(l.get("line_total") or 0)
            explained += amount
            qty = float(l.get("quantity") or 0)
            vol = float(l.get("unit_volume_ml") or 0) * float(l.get("units_per_pack") or 1)
            facts.append({**base, "flavour": l.get("flavour") or NOT_SET, "pack": l.get("pack") or NOT_SET,
                          "product": product_line(l.get("flavour"), l.get("pack")), "qty": qty,
                          "litres": qty * vol / 1000.0, "amount": amount})
        rest = round(float(o.get("total_amount") or 0) - explained, 2)
        if abs(rest) >= 0.01:
            facts.append({**base, "flavour": NO_DETAIL, "pack": NO_DETAIL, "product": NO_DETAIL, "qty": 0.0,
                          "litres": 0.0, "amount": rest})
    return facts


def dim_value(f: dict, dim: str) -> str:
    if dim == "weekday":
        return WEEKDAYS[date.fromisoformat(f["date"]).weekday()]
    if dim == "month":
        return f["date"][:7]
    return str(f.get(dim) or NOT_SET)


def _scope(facts: list, role, picker) -> tuple:
    """A region head sees only their own city; anyone else may narrow with the location picker."""
    city = HEAD_ROLE_TO_BU_CITY.get(role or "") or oe.BU_REGION_NAME.get(picker or "")
    if city is None:
        return facts, "All regions"
    return [f for f in facts if (f["bu_raw"] and f["bu_raw"].split(" - ")[0] == city)], city


def apply_filters(facts: list, filters: dict) -> list:
    out = facts
    for dim, wanted in filters.items():
        if dim in DIMENSIONS and wanted:
            out = [f for f in out if dim_value(f, dim) in wanted]
    return out


# ── numbers ────────────────────────────────────────────────────────────────────────────────────────────────

def _totals(facts: list) -> dict:
    orders, clients = {f["order_id"] for f in facts}, {f["client_id"] for f in facts}
    sales = sum(f["amount"] for f in facts)
    return {"sales": round(sales, 2), "orders": len(orders), "clients": len(clients),
            "aov": round(sales / len(orders), 2) if orders else 0.0,
            "qty": round(sum(f["qty"] for f in facts), 2), "litres": round(sum(f["litres"] for f in facts), 1)}


def _delta(cur, prev):
    if prev is None:
        return {"cur": cur, "prev": None, "delta": None, "pct": None}
    d = round(cur - prev, 2)
    return {"cur": cur, "prev": prev, "delta": d, "pct": round(d / prev * 100, 1) if prev else None}


def _in_window(facts, start: date, end: date):
    lo, hi = start.isoformat(), end.isoformat()
    return [f for f in facts if lo <= f["date"] <= hi]


def _breakdown(cur: list, prev, group: str) -> dict:
    groups: dict = {}
    for f in cur:
        groups.setdefault(dim_value(f, group), []).append(f)
    prev_groups: dict = {}
    for f in prev or []:
        prev_groups.setdefault(dim_value(f, group), []).append(f)
    total = sum(f["amount"] for f in cur) or 0.0
    rows = []
    for key in set(groups) | set(prev_groups):
        t = _totals(groups.get(key, []))
        p = _totals(prev_groups.get(key, [])) if prev is not None else None
        row = {"key": key, "label": key, **{k: t[k] for k in ("sales", "orders", "clients", "aov", "qty", "litres")},
               "share": round(t["sales"] / total * 100, 1) if total else 0.0}
        if p is not None:
            row["prev_sales"] = p["sales"]
            row["delta"] = round(t["sales"] - p["sales"], 2)
            row["pct"] = round((t["sales"] - p["sales"]) / p["sales"] * 100, 1) if p["sales"] else None
        rows.append(row)
    if group == "weekday":
        rows.sort(key=lambda r: WEEKDAYS.index(r["key"]))
    elif group == "month":
        rows.sort(key=lambda r: r["key"])
    elif group == "product":
        order = {p: i for i, p in enumerate(PRODUCT_LINES)}
        rows.sort(key=lambda r: (order.get(r["key"], 99), -r["sales"]))
    else:
        rows.sort(key=lambda r: (-r["sales"], r["label"]))
    hidden = max(0, len(rows) - MAX_ROWS)
    return {"group": group, "group_label": DIMENSIONS[group], "rows": rows[:MAX_ROWS], "hidden_rows": hidden}


def _trend(cur: list, prev, start, end, comp, grain) -> dict:
    n_cur = len(_bucket_starts(start, end, grain))
    cur_sales, cur_orders = [0.0] * n_cur, [0] * n_cur
    seen = [set() for _ in range(n_cur)]
    for f in cur:
        i = _bucket_index(date.fromisoformat(f["date"]), start, grain)
        if 0 <= i < n_cur:
            cur_sales[i] += f["amount"]
            seen[i].add(f["order_id"])
    prev_sales = None
    if prev is not None and comp:
        prev_sales = [0.0] * n_cur
        for f in prev:
            i = _bucket_index(date.fromisoformat(f["date"]), comp[0], grain)
            if 0 <= i < n_cur:
                prev_sales[i] += f["amount"]
    starts = _bucket_starts(start, end, grain)
    points = []
    for i, s in enumerate(starts):
        label = s.strftime("%b %Y") if grain == "month" else s.strftime("%d %b")
        points.append({"label": label, "start": s.isoformat(), "sales": round(cur_sales[i], 2), "orders": len(seen[i]),
                       "prev": round(prev_sales[i], 2) if prev_sales is not None else None})
    return {"grain": grain, "points": points}


def _quality(cur: list) -> dict:
    total = sum(f["amount"] for f in cur) or 0.0

    def pct(pred):
        return round(sum(f["amount"] for f in cur if pred(f)) / total * 100, 1) if total else 0.0
    return {
        "no_business_unit_pct": pct(lambda f: not f["bu_raw"]),
        "guessed_business_unit_pct": pct(lambda f: f["bu_raw"] and f["bu_source"] == "city_default"),
        "no_item_detail_pct": pct(lambda f: f["product"] == NO_DETAIL),
        "no_salesperson_pct": pct(lambda f: f["rep"] == NOT_SET),
    }


def _facets(facts: list) -> dict:
    out = {}
    for dim in ("bu", "city", "rep", "product", "flavour", "pack", "weekday"):
        totals: dict = {}
        for f in facts:
            v = dim_value(f, dim)
            totals[v] = totals.get(v, 0.0) + f["amount"]
        keys = sorted(totals, key=lambda k: -totals[k])[:MAX_FACETS]
        out[dim] = keys if dim != "weekday" else WEEKDAYS
    return out


def analyse(facts: list, credit_notes: list, start: date, end: date, compare: str = "prev", group: str = "bu",
            grain: str = "auto", filters: dict | None = None, role=None, picker=None, items: bool = True) -> dict:
    """facts: from build_facts for the period and the comparison period; credit_notes: {client_id, amount, date, bu_raw}."""
    if group not in DIMENSIONS:
        raise ValueError("Unknown way to split the sales")
    if end < start:
        raise ValueError("The end date is before the start date")
    if (end - start).days > MAX_SPAN_DAYS:
        raise ValueError(f"Choose a period of at most {MAX_SPAN_DAYS} days")
    filters = {k: set(v) for k, v in (filters or {}).items() if v}
    comp = comparison_window(start, end, compare)
    grain = auto_grain(start, end) if grain in (None, "", "auto") else grain
    if grain not in ("day", "week", "month"):
        raise ValueError("Unknown time step")

    scoped, scope_label = _scope(facts, role, picker)
    cur_all = _in_window(scoped, start, end)
    cur = apply_filters(cur_all, filters)
    prev = apply_filters(_in_window(scoped, comp[0], comp[1]), filters) if comp else None
    t_cur, t_prev = _totals(cur), (_totals(prev) if prev is not None else None)

    # Credit notes follow the client filters only: a credit note has no product or salesperson.
    cn_filters = {k: v for k, v in filters.items() if k in ("bu", "city", "client", "month")}
    product_or_rep_filter = any(k in filters for k in ("rep", "product", "flavour", "pack", "weekday"))

    def cn_total(lo, hi):
        if product_or_rep_filter:
            return None
        rows = [c for c in credit_notes if lo.isoformat() <= c["date"] <= hi.isoformat()]
        if role in HEAD_ROLE_TO_BU_CITY or picker in oe.BU_REGION_NAME:
            city = HEAD_ROLE_TO_BU_CITY.get(role or "") or oe.BU_REGION_NAME.get(picker or "")
            rows = [c for c in rows if c.get("bu_raw") and c["bu_raw"].split(" - ")[0] == city]
        for dim, wanted in cn_filters.items():
            if dim == "bu":
                rows = [c for c in rows if label_for_bu(c.get("bu_raw")) in wanted]
            elif dim == "city":
                rows = [c for c in rows if _client_city_of(c.get("bu_raw"), c.get("client_city")) in wanted]
            elif dim == "client":
                keys = {client_key(w) for w in wanted}
                rows = [c for c in rows if client_key(c.get("client")) in keys]
        return round(sum(float(c["amount"] or 0) for c in rows), 2)

    cn_cur = cn_total(start, end)
    cn_prev = cn_total(comp[0], comp[1]) if comp else None
    kpis = {k: _delta(t_cur[k], t_prev[k] if t_prev else None) for k in ("sales", "orders", "clients", "aov", "qty", "litres")}
    if not items:
        kpis["qty"] = kpis["litres"] = None
    kpis["credit_notes"] = _delta(cn_cur, cn_prev) if cn_cur is not None else None
    kpis["net"] = (_delta(round(t_cur["sales"] - cn_cur, 2), round(t_prev["sales"] - cn_prev, 2) if t_prev and cn_prev is not None else None)
                   if cn_cur is not None else None)
    return {
        "period": {"start": start.isoformat(), "end": end.isoformat(), "days": (end - start).days + 1},
        "compare": ({"mode": compare, "start": comp[0].isoformat(), "end": comp[1].isoformat(), "label": comp[2]} if comp else None),
        "scope": scope_label, "filters": {k: sorted(v) for k, v in filters.items()},
        "kpis": kpis, "items": items,
        "trend": _trend(cur, prev, start, end, comp, grain),
        "breakdown": _breakdown(cur, prev, group),
        "weekday": _breakdown(cur, prev, "weekday")["rows"],
        "quality": {**_quality(cur), **({} if items else {"no_item_detail_pct": 0.0})},
        "facets": _facets(cur_all),
        "dimensions": DIMENSIONS,
    }


# ── clients ────────────────────────────────────────────────────────────────────────────────────────────────

LATE_FACTOR, LOST_FACTOR = 1.5, 3.0
DORMANT_AFTER_DAYS = 180
MIN_ORDERS_FOR_RHYTHM = 3


def client_analysis(orders: list, start: date, end: date, role=None, picker=None, compare: str = "prev") -> dict:
    """Top clients, new clients, clients who have gone quiet, and how concentrated the sales are.
    orders: order facts (order_id, order_date, client_id, client_name, business_unit, total_amount, ...) for the period,
    the comparison period and up to HISTORY_DAYS before the end."""
    scoped = []
    city = HEAD_ROLE_TO_BU_CITY.get(role or "") or oe.BU_REGION_NAME.get(picker or "")
    for o in orders:
        bu = o.get("business_unit")
        if city is None or (bu and bu.split(" - ")[0] == city):
            scoped.append({**o, "client_id": client_key(o.get("client_name")), "date": str(o["order_date"])[:10],
                           "amount": float(o.get("total_amount") or 0)})
    comp = comparison_window(start, end, compare)
    lo, hi = start.isoformat(), end.isoformat()
    in_period = [o for o in scoped if lo <= o["date"] <= hi]
    in_comp = [o for o in scoped if comp and comp[0].isoformat() <= o["date"] <= comp[1].isoformat()]

    def by_client(rows):
        out: dict = {}
        for o in rows:
            c = out.setdefault(o["client_id"], {"client_id": o["client_id"], "client": o.get("client_name") or "(no name)",
                                                "bu": label_for_bu(o.get("business_unit")), "sales": 0.0, "orders": 0})
            c["sales"] += o["amount"]
            c["orders"] += 1
        return out
    cur_c, prev_c = by_client(in_period), by_client(in_comp)
    total = sum(c["sales"] for c in cur_c.values())
    ranked = sorted(cur_c.values(), key=lambda c: -c["sales"])
    top = []
    for c in ranked[:15]:
        p = prev_c.get(c["client_id"])
        top.append({**c, "sales": round(c["sales"], 2), "share": round(c["sales"] / total * 100, 1) if total else 0.0,
                    "prev_sales": round(p["sales"], 2) if p else (0.0 if comp else None)})

    def share_of_top(n):
        return round(sum(c["sales"] for c in ranked[:n]) / total * 100, 1) if total else 0.0
    running, n80 = 0.0, 0
    for c in ranked:
        running += c["sales"]
        n80 += 1
        if total and running >= total * 0.8:
            break
    concentration = {"clients": len(ranked), "top1": share_of_top(1), "top5": share_of_top(5), "top10": share_of_top(10),
                     "clients_for_80pct": n80 if total else 0}

    # Order rhythm per client over the history we hold.
    dates_by_client: dict = {}
    names: dict = {}
    for o in scoped:
        if o["date"] <= hi:
            dates_by_client.setdefault(o["client_id"], []).append((o["date"], o["amount"]))
            names[o["client_id"]] = (o.get("client_name") or "(no name)", label_for_bu(o.get("business_unit")))
    first_data_day = min((o["date"] for o in scoped), default=None)
    history_days = (end - date.fromisoformat(first_data_day)).days if first_data_day else 0
    enough_for_new = history_days >= 60 and first_data_day is not None and date.fromisoformat(first_data_day) <= start - timedelta(days=30)
    enough_for_rhythm = history_days >= 90

    new, late, lost = [], [], []
    for cid, items in dates_by_client.items():
        items.sort()
        days = [date.fromisoformat(d) for d, _ in items]
        if enough_for_new and start <= days[0] <= end:
            new.append({"client_id": cid, "client": names[cid][0], "bu": names[cid][1], "first_order": days[0].isoformat(),
                        "orders": sum(1 for d in days if d <= end and d >= start),
                        "sales": round(sum(a for d, a in items if lo <= d <= hi), 2)})
        if not enough_for_rhythm or len(days) < MIN_ORDERS_FOR_RHYTHM:
            continue
        gaps = [(b - a).days for a, b in zip(days, days[1:]) if (b - a).days > 0]
        if not gaps:
            continue
        median_gap = statistics.median(gaps)
        since = (end - days[-1]).days
        # What they were worth while they were ordering: the 90 days up to their last order.
        recent = [a for d, a in items if date.fromisoformat(d) > days[-1] - timedelta(days=90)]
        row = {"client_id": cid, "client": names[cid][0], "bu": names[cid][1], "last_order": days[-1].isoformat(),
               "days_since": since, "usual_gap": round(median_gap, 1), "orders": len(days),
               "monthly_value": round(sum(recent) / 3.0, 2)}
        if since > DORMANT_AFTER_DAYS:
            continue                     # gone long ago: not news, and it would bury the recent ones
        if since >= 45 and since > LOST_FACTOR * median_gap:
            lost.append(row)
        elif since >= 14 and since > LATE_FACTOR * median_gap:
            late.append(row)
    new.sort(key=lambda r: -r["sales"])
    late.sort(key=lambda r: -r["monthly_value"])
    lost.sort(key=lambda r: -r["monthly_value"])
    return {
        "top": top, "concentration": concentration, "new": new[:30], "new_count": len(new),
        "late": late[:30], "late_count": len(late), "lost": lost[:30], "lost_count": len(lost),
        "history": {"first_order": first_data_day, "days": history_days,
                    "enough_for_new": bool(enough_for_new), "enough_for_rhythm": bool(enough_for_rhythm)},
        "value_at_risk": round(sum(r["monthly_value"] for r in late + lost), 2),
    }


# ── Excel ──────────────────────────────────────────────────────────────────────────────────────────────────

def build_workbook(result: dict, clients: dict | None = None) -> io.BytesIO:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    bold = Font(bold=True)
    ws = wb.active
    ws.title = "Summary"
    p, c = result["period"], result.get("compare")
    ws.append(["Sales analysis (before GST)"]); ws["A1"].font = Font(bold=True, size=13)
    ws.append(["Period", f"{p['start']} to {p['end']}"])
    ws.append(["Compared with", f"{c['start']} to {c['end']} ({c['label']})" if c else "nothing"])
    ws.append(["Scope", result["scope"]])
    for dim, vals in result["filters"].items():
        ws.append([f"Filter: {DIMENSIONS.get(dim, dim)}", ", ".join(vals)])
    ws.append([])
    ws.append(["Measure", "This period", "Compared", "Change", "Change %"])
    for cell in ws[ws.max_row]:
        cell.font = bold
    labels = {"sales": "Sales", "orders": "Orders", "clients": "Clients ordered", "aov": "Average order", "qty": "Quantity",
              "litres": "Litres", "credit_notes": "Credit notes", "net": "Net of credit notes"}
    for k, name in labels.items():
        v = result["kpis"].get(k)
        if v:
            ws.append([name, v["cur"], v["prev"], v["delta"], v["pct"]])
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 30

    b = result["breakdown"]
    ws2 = wb.create_sheet(f"By {b['group_label']}"[:31])
    head = [b["group_label"], "Sales", "Share %", "Orders", "Clients", "Average order", "Quantity", "Litres"]
    if c:
        head += ["Compared sales", "Change", "Change %"]
    ws2.append(head)
    for cell in ws2[1]:
        cell.font = bold
    for r in b["rows"]:
        row = [r["label"], r["sales"], r["share"], r["orders"], r["clients"], r["aov"], r["qty"], r["litres"]]
        if c:
            row += [r.get("prev_sales"), r.get("delta"), r.get("pct")]
        ws2.append(row)
    ws2.column_dimensions["A"].width = 34

    ws3 = wb.create_sheet("Trend")
    ws3.append(["Period start", "Sales", "Orders"] + (["Compared sales"] if c else []))
    for cell in ws3[1]:
        cell.font = bold
    for pt in result["trend"]["points"]:
        ws3.append([pt["start"], pt["sales"], pt["orders"]] + ([pt["prev"]] if c else []))

    if clients:
        ws4 = wb.create_sheet("Top clients")
        ws4.append(["Client", "Business unit", "Sales", "Share %", "Orders", "Compared sales"])
        for cell in ws4[1]:
            cell.font = bold
        for t in clients["top"]:
            ws4.append([t["client"], t["bu"], t["sales"], t["share"], t["orders"], t.get("prev_sales")])
        ws4.column_dimensions["A"].width = 34
        for title, key in (("Gone quiet", "late"), ("Probably lost", "lost")):
            if clients.get(key):
                w = wb.create_sheet(title)
                w.append(["Client", "Business unit", "Last order", "Days since", "Usual gap (days)", "Orders", "Monthly value (90 days up to last order)"])
                for cell in w[1]:
                    cell.font = bold
                for r in clients[key]:
                    w.append([r["client"], r["bu"], r["last_order"], r["days_since"], r["usual_gap"], r["orders"], r["monthly_value"]])
                w.column_dimensions["A"].width = 34
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return out


# ── loading ────────────────────────────────────────────────────────────────────────────────────────────────

def _fetch(view: str, cols: str, lo: date, hi: date, order_col: str) -> list:
    sb = oe._sb()
    return oe._fetch_all_pages(lambda a, b: (
        sb.schema("sales").from_(view).select(cols)
        .gte("order_date", lo.isoformat()).lte("order_date", hi.isoformat()).order(order_col).range(a, b)))


ORDER_COLS = ("order_id, order_date, client_id, client_name, client_city, business_unit, business_unit_source, "
              "salesperson_name, total_amount, source")
LINE_COLS = "line_id, order_id, flavour, pack, units_per_pack, unit_volume_ml, quantity, line_total"
HIST_ORDER_COLS = "order_id, order_date, client_name, client_city, business_unit, business_unit_source, salesperson_name, total_amount"
HIST_LINE_COLS = "line_id, order_id, flavour, pack, quantity, line_total"
# Packs in the old workbook: (ml per unit, units per pack). Packs not listed (18 Pack, 36 Pack, UP Tubs...) count no litres.
HISTORY_PACKS = {"4L Bulk": (4000, 1), "12 Cups": (150, 12), "500ml": (500, 1), "450ml": (450, 1), "150ml": (150, 1), "100ml": (100, 1)}


def _live_after(cutoff, lo: date) -> date:
    """Live orders count only after the imported history ends, so a day is never counted twice."""
    return max(lo, cutoff + timedelta(days=1)) if cutoff else lo


def load_orders(lo: date, hi: date) -> list:
    cutoff = sales_history.history_through()
    out = []
    if cutoff and lo <= cutoff:
        for o in _fetch("v_history_order_facts", HIST_ORDER_COLS, lo, min(hi, cutoff), "order_id"):
            out.append({**o, "order_id": f"h{o['order_id']}", "client_id": None})
    start = _live_after(cutoff, lo)
    if start <= hi:
        out += _fetch("v_order_facts", ORDER_COLS, start, hi, "order_id")
    return out


def load_lines(lo: date, hi: date) -> list:
    cutoff = sales_history.history_through()
    out = []
    if cutoff and lo <= cutoff:
        for l in _fetch("v_history_line_facts", HIST_LINE_COLS, lo, min(hi, cutoff), "line_id"):
            ml, per = HISTORY_PACKS.get(l.get("pack"), (0, 1))
            out.append({**l, "order_id": f"h{l['order_id']}", "line_id": f"h{l['line_id']}", "unit_volume_ml": ml, "units_per_pack": per})
    start = _live_after(cutoff, lo)
    if start <= hi:
        out += _fetch("v_line_facts", LINE_COLS, start, hi, "line_id")
    return out


def _client_rows(ids: list) -> dict:
    sb = oe._sb()
    out = {}
    for i in range(0, len(ids), 200):
        for c in (sb.schema("sales").from_("clients").select("id, business_name, city, business_unit")
                  .in_("id", ids[i:i + 200]).execute().data or []):
            out[c["id"]] = {"business_unit": c.get("business_unit"), "client_city": c.get("city"), "client_name": c.get("business_name")}
    return out


def load_credit_notes(lo: date, hi: date, client_info=None) -> list:
    """Credit notes in the period: imported ones up to the end of the history, Order Desk's own after it."""
    cutoff = sales_history.history_through()
    out = []
    if cutoff and lo <= cutoff:
        for r in _fetch("v_history_credit_facts", "id, order_date, client_name, client_city, business_unit, amount", lo, min(hi, cutoff), "id"):
            out.append({"client_id": None, "amount": r["amount"], "date": str(r["order_date"])[:10], "bu_raw": r["business_unit"],
                        "client_city": r["client_city"], "client": r["client_name"]})
    start = _live_after(cutoff, lo)
    if start <= hi:
        sb = oe._sb()
        rows = oe._fetch_all_pages(lambda a, b: (
            sb.schema("sales").from_("credit_notes").select("client_id, amount, created_at")
            .neq("status", "cancelled").gte("created_at", f"{start.isoformat()}T00:00:00+05:30")
            .lte("created_at", f"{hi.isoformat()}T23:59:59.999+05:30").order("id").range(a, b)))
        info = _client_rows(sorted({r["client_id"] for r in rows if r.get("client_id")}))
        for r in rows:
            c = info.get(r["client_id"], {})
            out.append({"client_id": r["client_id"], "amount": r["amount"], "date": oe._ist_date_str(r["created_at"]),
                        "bu_raw": c.get("business_unit"), "client_city": c.get("client_city"), "client": c.get("client_name")})
    return out


def sales_analysis(start: date, end: date, compare="prev", group="bu", grain="auto", filters=None, role=None, picker=None) -> dict:
    comp = comparison_window(start, end, compare)
    lo = min(start, comp[0]) if comp else start
    items = ((end - start).days <= ITEM_DETAIL_DAYS or group in ITEM_DIMS
             or any(k in ITEM_DIMS and v for k, v in (filters or {}).items()))
    orders = load_orders(lo, end)
    lines = load_lines(lo, end) if items else []
    facts = build_facts(orders, lines)
    cns = load_credit_notes(lo, end)
    return analyse(facts, cns, start, end, compare, group, grain, filters, role, picker, items=items)


def clients_analysis(start: date, end: date, compare="prev", role=None, picker=None) -> dict:
    comp = comparison_window(start, end, compare)
    lo = min(start, comp[0] if comp else start, end - timedelta(days=HISTORY_DAYS))
    return client_analysis(load_orders(lo, end), start, end, role=role, picker=picker, compare=compare)
