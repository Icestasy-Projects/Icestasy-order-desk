"""The downloadable MIS report: the old Excel MIS (business units, outstandings, external outstandings, product
groups, scheme and cloud-kitchen clients, two trend charts) made from Order Desk's own numbers.

Rules (copied from the old workbook; all figures pre-GST, net of credit notes, whole rupees shown, exact values stored):
- Sales per row = the month's invoices less credit notes, by business unit. B2C Customers = every "<city> - B2C".
- Projection = month to date x working days in the month / working days so far (Sundays are the only day off).
- Highest month = the best month ever for that row (past sales plus live orders).
- O/s = what Tally's Pending Bills say clients still owe, by the client's business unit.
- Days = O/s x 30 / (average of the last three completed months x 1.05).
- Happy Cloud = item lines whose flavour holds "FD"; Signature = flavour starts with Signature; 12 Square = 12 Cups pack.
Everything is computed by pure functions (`compute`) from rows already fetched, so it is tested without a database.
`generate` fetches, `build_workbook` draws the Excel file.
"""
import calendar
import io
from datetime import date, datetime, timedelta, timezone

import order_engine as oe
import mis_data
import sales_history
from insights import client_key, load_credit_notes, load_lines, load_orders
from mis_sales import B2C_LABEL, STANDARD_ROWS, label_for_bu, working_days

IST = timezone(timedelta(hours=5, minutes=30))
ROW_LABELS = [l for l, _ in STANDARD_ROWS] + [B2C_LABEL]
GROUPS = [("happy_cloud", "Happy Cloud"), ("signature", "Signature"), ("twelve", "12 Square")]
TREND_DAYS = 25
DAYS_FACTOR = 1.05
# Rows that feed the "Primary" O/s (the old sheet adds up its first seven rows and leaves out Key Distributors and B2C,
# then adds the B2C rows on their own below).
PRIMARY_OS_ROWS = ROW_LABELS[:7]


def month_start(d: date) -> date:
    return d.replace(day=1)


def prev_month(d: date) -> date:
    return (d.replace(day=1) - timedelta(days=1)).replace(day=1)


def month_text(d: date) -> str:
    return d.strftime("%b-%y")


def _add(store: dict, label, key, amount):
    d = store.setdefault(label, {})
    d[key] = d.get(key, 0.0) + float(amount or 0)


# ── pure computing ───────────────────────────────────────────────────────────────────────────────────────

def compute(*, month: date, as_of: date, monthly: list, daily: list, products: list, pending: list, party_bu: dict,
            inputs: dict, pkg_misc: float, os_daily: list, lists: dict, client_sales: dict, updated_at: datetime,
            intercompany_sales: float = 0.0, pending_as_on: dict | None = None, no_snapshot: list | None = None) -> dict:
    """monthly: [(month, business_unit, net)], daily: [(day, business_unit, net)], products: [(month, bu, group, amount)],
    pending: [(party, amount)], party_bu: {client_key: business_unit}, client_sales: {client_key: month net},
    os_daily: [{day, primary, secondary}], lists: {list_name: [client names]}."""
    sales, sales_day, prod = {}, {}, {}
    other_sales = {}                     # labels that are not report rows (Agent units of the old distributors...)
    for m, bu, net in monthly:
        lab = label_for_bu(bu)
        (sales if lab in ROW_LABELS else other_sales).setdefault(lab, {})
        _add(sales if lab in ROW_LABELS else other_sales, lab, m, net)
    for d, bu, net in daily:
        lab = label_for_bu(bu)
        if lab in ROW_LABELS:
            _add(sales_day, lab, d, net)
    for m, bu, grp, amount in products:
        lab = label_for_bu(bu)
        if lab in ROW_LABELS:
            prod.setdefault(grp, {})
            _add(prod[grp], lab, m, amount)
    elapsed, total_days = max(working_days(month.year, month.month, as_of.day), 1), working_days(month.year, month.month)
    prev3 = [month_start(month)]
    for _ in range(3):
        prev3.append(prev_month(prev3[-1]))
    prev3 = prev3[1:]

    # outstanding by business unit
    os_by_bu, unmatched, inter_os = {}, {"count": 0, "amount": 0.0, "parties": {}}, 0.0
    for party, amt in pending:
        bu = party_bu.get(client_key(party))
        if bu == "Inter-company":                # the company's own branch companies: shown apart, in no row
            inter_os += amt
            continue
        if not bu:
            unmatched["count"] += 1
            unmatched["amount"] += amt
            unmatched["parties"][party] = unmatched["parties"].get(party, 0.0) + amt
            continue
        os_by_bu[bu] = os_by_bu.get(bu, 0.0) + amt
    os_label = {}
    for bu, amt in os_by_bu.items():
        lab = label_for_bu(bu)
        os_label[lab] = os_label.get(lab, 0.0) + amt

    def row(label):
        m = sales.get(label, {})
        mtd = m.get(month, 0.0)
        best_m = max(m, key=lambda k: m[k]) if m else None
        avg3 = sum(m.get(p, 0.0) for p in prev3) / 3
        os_ = os_label.get(label)
        return {"label": label, "mtd": mtd, "today": sales_day.get(label, {}).get(as_of, 0.0),
                "projection": mtd * total_days / elapsed, "best_month": month_text(best_m) if best_m else "",
                "best_sales": m[best_m] if best_m else 0.0, "os": os_, "avg3": avg3,
                "days": (os_ * 30 / (avg3 * DAYS_FACTOR)) if (os_ is not None and avg3) else None}

    rows = [row(l) for l in ROW_LABELS]
    allm = {}
    for lab in ROW_LABELS:
        for k, v in sales.get(lab, {}).items():
            allm[k] = allm.get(k, 0.0) + v
    best_all = max(allm, key=lambda k: allm[k]) if allm else None
    has_os = bool(pending)
    total_os = sum(r["os"] or 0 for r in rows) if has_os else None
    avg3_all = sum(allm.get(p, 0.0) for p in prev3) / 3
    total = {"label": "Total", "mtd": sum(r["mtd"] for r in rows), "today": sum(r["today"] for r in rows),
             "projection": sum(r["projection"] for r in rows),
             "best_month": month_text(best_all) if best_all else "", "best_sales": allm[best_all] if best_all else 0.0,
             "os": total_os, "avg3": avg3_all,
             "days": (total_os * 30 / (avg3_all * DAYS_FACTOR)) if (has_os and avg3_all) else None}

    inp = lambda k: float(inputs.get(k, 0) or 0)
    pune_agent_os = os_by_bu.get("Pune - Agent", 0.0) if has_os else None
    bengaluru_agent_os = os_by_bu.get("Bengaluru - Agent", 0.0) if has_os else None
    names = (lists.get("external_names") or []) + ["", "", ""]
    external = [
        {"name": names[0], "to_ippl": pune_agent_os, "from_mkt": inp("pune_distributor_market_b2b") + inp("pune_distributor_market_b2c"), "bad_debts": None},
        {"name": names[1], "to_ippl": bengaluru_agent_os, "from_mkt": inp("bengaluru_distributor_market_b2b") + inp("bengaluru_distributor_market_b2c"),
         "bad_debts": inp("bengaluru_distributor_bad_debts") or None},
        {"name": names[2], "to_ippl": intercompany_sales, "from_mkt": None, "bad_debts": None},
    ]
    avg_total = avg3_all * DAYS_FACTOR
    b2c_row = rows[-1]
    primary_os = None
    secondary_os = None
    if has_os:
        primary_os = (sum(r["os"] or 0 for r in rows if r["label"] in PRIMARY_OS_ROWS) + (pune_agent_os or 0) + (bengaluru_agent_os or 0)
                      + (b2c_row["os"] or 0))
        secondary_os = total_os + inp("pune_distributor_market_b2b") + inp("bengaluru_distributor_market_b2b")
    summary = []
    for name, os_ in (("Primary Total", primary_os), ("Secondary Total", secondary_os)):
        summary.append({"label": name, "mtd": total["mtd"] + pkg_misc, "today": total["today"], "projection": total["projection"] + pkg_misc,
                        "os": os_, "days": (os_ * 30 / avg_total) if (os_ is not None and avg_total) else None})

    # product table
    ptable = []
    for lab in ROW_LABELS + ["Total"]:
        r = {"label": lab}
        for g, _ in GROUPS:
            if lab == "Total":
                per = {}
                for l2 in ROW_LABELS:
                    for k, v in prod.get(g, {}).get(l2, {}).items():
                        per[k] = per.get(k, 0.0) + v
            else:
                per = prod.get(g, {}).get(lab, {})
            best = max(per, key=lambda k: per[k]) if per else None
            r[g] = {"mtd": per.get(month, 0.0), "best_month": month_text(best) if best else "", "best_sales": per[best] if best else 0.0}
        ptable.append(r)

    def client_list(names):
        out = [{"name": n, "amount": client_sales.get(client_key(n), 0.0)} for n in names]
        return out
    freezer = client_list(lists.get("freezer_scheme", []))
    cloud = client_list(lists.get("cloud_kitchen", []))

    days = [as_of - timedelta(days=i) for i in range(TREND_DAYS - 1, -1, -1)]
    day_total = {}
    for d, bu, net in daily:
        if label_for_bu(bu) in ROW_LABELS:
            day_total[d] = day_total.get(d, 0.0) + float(net or 0)
    sales_trend = [(d, day_total.get(d, 0.0)) for d in days]
    os_trend = [(date.fromisoformat(r["day"]), r["secondary"]) for r in os_daily
                if r.get("secondary") is not None and days[0] <= date.fromisoformat(r["day"]) <= as_of]

    checks = []
    if not has_os:
        checks.append("No Pending Bills have been uploaded yet, so O/s and Days are blank.")
    if unmatched["count"]:
        top = sorted(unmatched["parties"].items(), key=lambda kv: -abs(kv[1]))
        checks.append(f"{len(top)} Pending Bills parties (₹{unmatched['amount']:,.2f}) are not Order Desk clients with a business unit, so they are in no row. "
                      "Place them in MIS → Analysis → MIS report data. Largest: " + "; ".join(f"{n} ₹{v:,.0f}" for n, v in top[:25]))
    if inter_os:
        checks.append(f"The company's own branch companies owe ₹{inter_os:,.2f} in Pending Bills. It is in no row (the old sheet left it out too).")
    for company, d in sorted((pending_as_on or {}).items()):
        same_month = d[:7] == month.isoformat()[:7]
        checks.append(f"Pending Bills for {company} are as on {d}" + ("" if same_month else
                      f" (no snapshot was saved in {month.strftime('%B %Y')}, so the nearest earlier one is used)") + ".")
    for company in no_snapshot or []:
        checks.append(f"No Pending Bills snapshot of {company} exists on or before {month.strftime('%B %Y')}, so its clients have no O/s here.")
    for lab, v in sorted(other_sales.items()):
        if v.get(month):
            checks.append(f"Sales this month in \"{lab}\" (₹{v[month]:,.2f}) are not a row of this report and are left out of the total.")
    if not pkg_misc:
        checks.append("No packaging or misc amount is stored for this month, so Packaging & Misc Exp is 0.")
    return {"month": month, "as_of": as_of, "updated_at": updated_at, "rows": rows, "total": total, "pkg_misc": pkg_misc,
            "summary": summary, "external": external, "products": ptable, "freezer": freezer, "cloud": cloud,
            "sales_trend": sales_trend, "os_trend": os_trend, "checks": checks, "working_days": (elapsed, total_days)}


# ── fetching ─────────────────────────────────────────────────────────────────────────────────────────────

def _pages(table, cols, build=None, order="id"):
    sb = oe._sb()

    def q(a, b):
        x = sb.schema("sales").from_(table).select(cols)
        if build:
            x = build(x)
        return x.order(order).range(a, b)
    return oe._fetch_all_pages(q)


def _d(v):
    return date.fromisoformat(str(v)[:10])


def gather(as_of: date) -> dict:
    """Everything `compute` needs, from the database. History (up to its last day) plus Order Desk's own orders after it."""
    month = month_start(as_of)
    units = mis_data.party_units()
    inter_keys = {k for k, u in units.items() if u == mis_data.INTER_COMPANY}
    cutoff = sales_history.history_through()
    trend_from = min(month, as_of - timedelta(days=TREND_DAYS - 1))
    hist_monthly = [(_d(r["month"]), r["business_unit"], float(r["net"])) for r in _pages("v_history_net_monthly", "month, business_unit, net", order="month")]
    hist_daily = [(_d(r["day"]), r["business_unit"], float(r["net"])) for r in
                  _pages("v_history_net_daily", "day, business_unit, net", lambda x: x.gte("day", trend_from.isoformat()), order="day")]
    hist_prod = [(_d(r["month"]), r["business_unit"], r["grp"], float(r["amount"])) for r in
                 _pages("v_history_product_monthly", "month, business_unit, grp, amount", order="month")]
    daily = list(hist_daily)
    monthly = [x for x in hist_monthly if x[0] <= month]             # a past month is shown as it stood: nothing after it
    products = [x for x in hist_prod if x[0] <= month]
    client_net, inter_sales = {}, 0.0
    for r in _pages("history_invoices", "invoice_date, client_name, billing_party, billed_by, pre_gst, is_credit",
                    lambda x: x.gte("invoice_date", month.isoformat()).lte("invoice_date", as_of.isoformat()), order="id"):
        if client_key(r.get("billing_party")) in inter_keys:           # invoices raised to the company's own branches
            inter_sales += float(r["pre_gst"])
        b = (r.get("billed_by") or "").lower()
        if b.startswith("icestasy") or b.startswith("credit note"):
            k = client_key(r.get("client_name"))
            client_net[k] = client_net.get(k, 0.0) + float(r["pre_gst"])
    live_from = (cutoff + timedelta(days=1)) if cutoff else date(2016, 1, 1)
    if live_from <= as_of:
        orders = load_orders(live_from, as_of)
        cns = load_credit_notes(live_from, as_of)
        lines = load_lines(live_from, as_of)
        by_month, by_day = {}, {}
        for o in orders:
            d, bu, amt = _d(o["order_date"]), o.get("business_unit"), float(o.get("total_amount") or 0)
            by_month[(month_start(d), bu)] = by_month.get((month_start(d), bu), 0.0) + amt
            by_day[(d, bu)] = by_day.get((d, bu), 0.0) + amt
            if d >= month:
                k = client_key(o.get("client_name"))
                client_net[k] = client_net.get(k, 0.0) + amt
        for c in cns:
            d, bu, amt = _d(c["date"]), c.get("bu_raw"), -float(c.get("amount") or 0)
            by_month[(month_start(d), bu)] = by_month.get((month_start(d), bu), 0.0) + amt
            by_day[(d, bu)] = by_day.get((d, bu), 0.0) + amt
            if d >= month:
                k = client_key(c.get("client"))
                client_net[k] = client_net.get(k, 0.0) + amt
        monthly += [(m, bu, v) for (m, bu), v in by_month.items()]
        daily += [(d, bu, v) for (d, bu), v in by_day.items() if d >= trend_from]
        bu_of_order = {o["order_id"]: (_d(o["order_date"]), o.get("business_unit")) for o in orders}
        pm = {}
        for l in lines:
            d, bu = bu_of_order.get(l["order_id"], (None, None))
            if d is None:
                continue
            fl, pack, amt = l.get("flavour") or "", (l.get("pack") or "").lower(), float(l.get("line_total") or 0)
            for g, hit in (("happy_cloud", "FD" in fl), ("signature", fl.lower().startswith("signature")), ("twelve", pack == "12 cups")):
                if hit:
                    pm[(month_start(d), bu, g)] = pm.get((month_start(d), bu, g), 0.0) + amt
        products += [(m, bu, g, v) for (m, bu, g), v in pm.items()]
    clients = _pages("clients", "business_name, business_unit", lambda x: x.not_.is_("business_unit", "null"), order="id")
    party_bu = {client_key(c["business_name"]): c["business_unit"] for c in clients}
    party_bu.update(units)                                                   # an admin's placement wins
    # each Tally company's snapshot as on the end of the month shown (or the latest before it)
    end = month.replace(day=calendar.monthrange(month.year, month.month)[1]).isoformat()
    snaps = _pages("v_pending_snapshots", "company, as_on", order="as_on")
    pending_as_on, after_only = {}, set()
    for sn in snaps:
        if sn["as_on"] <= end:
            pending_as_on[sn["company"]] = max(sn["as_on"], pending_as_on.get(sn["company"], ""))
        else:
            after_only.add(sn["company"])
    pending = []
    for company, as_on in pending_as_on.items():
        pending += [(x["party"], float(x["pending"])) for x in
                    _pages("pending_bills", "party, pending", lambda q, c=company, d=as_on: q.eq("company", c).eq("as_on", d))]
    missing_months = sorted(after_only - set(pending_as_on))
    inputs = {r["key"]: float(r["amount"]) for r in _pages("mis_inputs", "key, amount", order="key")}
    pk = _pages("mis_pkg_misc", "month, pkg, misc", lambda x: x.eq("month", month.isoformat()), order="month")
    lists = {}
    for r in _pages("mis_client_lists", "list_name, position, client_name", order="position"):
        lists.setdefault(r["list_name"], []).append(r["client_name"])
    os_daily = [{"day": r["day"], "secondary": float(r["secondary_os"]) if r["secondary_os"] is not None else None}
                for r in _pages("mis_outstanding_daily", "day, secondary_os",
                                lambda x: x.gte("day", (as_of - timedelta(days=TREND_DAYS)).isoformat()), order="day")]
    return {"month": month, "as_of": as_of, "monthly": monthly, "daily": daily, "products": products, "pending": pending,
            "party_bu": party_bu, "inputs": inputs, "pkg_misc": float(pk[0]["pkg"] + pk[0]["misc"]) if pk else 0.0,
            "os_daily": os_daily, "lists": lists, "client_sales": client_net,
            "intercompany_sales": round(inter_sales, 2), "pending_as_on": pending_as_on,
            "no_snapshot": missing_months}


def last_data_day(today: date) -> date:
    """The latest day up to `today` with any sales (imported or live)."""
    sb = oe._sb()
    best = None
    h = sb.schema("sales").from_("history_invoices").select("invoice_date").lte("invoice_date", today.isoformat()).order("invoice_date", desc=True).limit(1).execute().data
    if h:
        best = _d(h[0]["invoice_date"])
    o = sb.schema("sales").from_("v_order_facts").select("order_date").lte("order_date", today.isoformat()).order("order_date", desc=True).limit(1).execute().data
    if o and (best is None or _d(o[0]["order_date"]) > best):
        best = _d(o[0]["order_date"])
    return best or today


def generate(month: date | None = None) -> tuple:
    """The report for `month` (its first day; default the current month) as of the last day that has sales."""
    now = datetime.now(IST)
    if month is None:
        as_of = last_data_day(now.date())
    else:
        end = month.replace(day=calendar.monthrange(month.year, month.month)[1])
        as_of = last_data_day(min(end, now.date()))
        if month_start(as_of) != month_start(month):
            as_of = min(end, now.date())                                    # a month with no sales yet
    data = gather(as_of)
    rep = compute(updated_at=now, **data)
    return build_workbook(rep), as_of


# ── Excel ────────────────────────────────────────────────────────────────────────────────────────────────

INR = r"[>=10000000]##\,##\,##\,##0;[>=100000]##\,##\,##0;##,##0"   # whole rupees, Indian grouping (the cell keeps the exact amount)
WHOLE = "0"


def build_workbook(rep: dict) -> io.BytesIO:
    from openpyxl import Workbook
    from openpyxl.chart import LineChart, Reference
    from openpyxl.chart.axis import DateAxis
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    head_fill = PatternFill("solid", fgColor="1F3864")
    sub_fill = PatternFill("solid", fgColor="D9E1F2")
    tot_fill = PatternFill("solid", fgColor="F2F2F2")
    white, bold = Font(bold=True, color="FFFFFF"), Font(bold=True)
    thin = Side(style="thin", color="BFBFBF")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    centre = Alignment(horizontal="center", vertical="center", wrap_text=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "MIS (1)"

    def put(sheet, r, c, v, fmt=None, font=None, fill=None, align=None, border=True):
        cell = sheet.cell(row=r, column=c, value=v)
        if fmt and isinstance(v, (int, float)):
            cell.number_format = fmt
        if font:
            cell.font = font
        if fill:
            cell.fill = fill
        if align:
            cell.alignment = align
        if border:
            cell.border = box
        return cell

    def header(sheet, r, c0, labels):
        for i, t in enumerate(labels):
            put(sheet, r, c0 + i, t, font=white, fill=head_fill, align=centre)

    updated = rep["updated_at"].strftime("%d-%b-%y %I:%M %p").lstrip("0").lower()
    last_box = ("Last Updated", f"{rep['as_of'].strftime('%d-%b-%y')}  (sales to this day; downloaded {updated})")

    # ── page 1 ──
    put(ws, 1, 1, f"MIS Report - {rep['month'].strftime('%B %Y')}", font=Font(bold=True, size=14), border=False)
    header(ws, 3, 1, ["Business Unit", "Sales pre-gst (MTD)", "Sales pre-gst (Today)", "Projection for Month", "Highest Month",
                      "Highest Month Sales", "O/s Post-gst", "Days"])
    r = 4

    def table_row(r, x, style=None, month_cols=True):
        put(ws, r, 1, x["label"], font=style, fill=tot_fill if style else None)
        for c, k in ((2, "mtd"), (3, "today"), (4, "projection")):
            put(ws, r, c, x.get(k), INR, style, tot_fill if style else None)
        if month_cols:
            put(ws, r, 5, x.get("best_month", ""), font=style, fill=tot_fill if style else None, align=Alignment(horizontal="center"))
            put(ws, r, 6, x.get("best_sales"), INR, style, tot_fill if style else None)
        else:
            put(ws, r, 5, "", fill=tot_fill)
            put(ws, r, 6, "", fill=tot_fill)
        put(ws, r, 7, x.get("os"), INR, style, tot_fill if style else None)
        put(ws, r, 8, x.get("days"), WHOLE, style, tot_fill if style else None)

    for x in rep["rows"]:
        table_row(r, x)
        r += 1
    r += 1                                   # a blank row, as in the old sheet
    table_row(r, rep["total"], bold)
    r += 1
    put(ws, r, 1, "Packaging & Misc Exp")
    put(ws, r, 2, rep["pkg_misc"], INR)
    for c in range(3, 9):
        put(ws, r, c, "")
    r += 1
    for x in rep["summary"]:
        table_row(r, x, bold, month_cols=False)
        r += 1
    put(ws, r + 1, 1, "All figures are pre-gst", font=Font(italic=True), border=False)

    # Last Updated box
    put(ws, 1, 10, last_box[0], font=white, fill=head_fill, align=centre)
    put(ws, 2, 10, last_box[1], align=Alignment(wrap_text=True, vertical="top"))
    ws.row_dimensions[2].height = 48

    # external outstandings
    er = r + 4
    put(ws, er - 1, 1, "External Outstandings", font=Font(bold=True, size=12), border=False)
    header(ws, er, 1, ["", "To IPPL", "From Mkt", "Bad Debts"])
    for i, x in enumerate(rep["external"], 1):
        put(ws, er + i, 1, x["name"])
        for c, k in ((2, "to_ippl"), (3, "from_mkt"), (4, "bad_debts")):
            v = x[k]
            put(ws, er + i, c, v if v is not None else "-", INR, align=Alignment(horizontal="right"))

    # chart data (own sheet, so the charts have real cells to read)
    cd = wb.create_sheet("Chart data")
    put(cd, 1, 1, "Date", font=bold)
    put(cd, 1, 2, "Sales (pre-gst, net)", font=bold)
    for i, (d, v) in enumerate(rep["sales_trend"], 2):
        cd.cell(row=i, column=1, value=d).number_format = "d-mmm"
        cd.cell(row=i, column=2, value=v).number_format = INR
    put(cd, 1, 4, "Date", font=bold)
    put(cd, 1, 5, "Outstandings (secondary)", font=bold)
    for i, (d, v) in enumerate(rep["os_trend"], 2):
        cd.cell(row=i, column=4, value=d).number_format = "d-mmm"
        cd.cell(row=i, column=5, value=v).number_format = INR
    cd.column_dimensions["A"].width = cd.column_dimensions["D"].width = 12
    cd.column_dimensions["B"].width = cd.column_dimensions["E"].width = 24

    def line(title, col_date, col_val, n, anchor):
        ch = LineChart()
        ch.title = title
        ch.height, ch.width = 7.5, 15
        ch.legend = None
        ch.y_axis.number_format = '#,##0'
        ch.y_axis.delete = False
        data = Reference(cd, min_col=col_val, min_row=1, max_row=n + 1)
        ch.add_data(data, titles_from_data=True)
        ch.set_categories(Reference(cd, min_col=col_date, min_row=2, max_row=n + 1))
        ch.x_axis = DateAxis(crossAx=100)
        ch.x_axis.number_format = "d-mmm"
        ch.x_axis.majorTimeUnit = "days"
        ch.x_axis.delete = False
        ch.y_axis.crossAx = 500
        ch.series[0].smooth = False
        ws.add_chart(ch, anchor)

    chart_row = er + len(rep["external"]) + 3
    if rep["sales_trend"]:
        line("Sales Trend", 1, 2, len(rep["sales_trend"]), f"A{chart_row}")
    if rep["os_trend"]:
        line("Outstandings Trend", 4, 5, len(rep["os_trend"]), f"F{chart_row}")

    for col, w in zip("ABCDEFGHIJ", (34, 20, 20, 20, 15, 20, 18, 9, 3, 44)):
        ws.column_dimensions[col].width = w

    # ── page 2 ──
    p2 = wb.create_sheet("MIS (2)", 1)
    put(p2, 1, 1, f"MIS Report - {rep['month'].strftime('%B %Y')}", font=Font(bold=True, size=14), border=False)
    put(p2, 3, 1, "Freezer Scheme - By Client", font=white, fill=head_fill)
    put(p2, 3, 2, "Amt", font=white, fill=head_fill, align=centre)
    rr = 4
    for x in rep["freezer"]:
        put(p2, rr, 1, x["name"])
        put(p2, rr, 2, x["amount"], INR)
        rr += 1
    put(p2, rr, 1, "Grand Total", font=bold, fill=tot_fill)
    put(p2, rr, 2, sum(x["amount"] for x in rep["freezer"]), INR, bold, tot_fill)

    c0 = 4                                   # product table, to the right of the client list
    put(p2, 3, c0, "MTD Sales", font=white, fill=head_fill, align=centre)
    p2.merge_cells(start_row=3, start_column=c0, end_row=4, end_column=c0)
    for i, (_, gname) in enumerate(GROUPS):
        col = c0 + 1 + i * 3
        put(p2, 3, col, gname, font=white, fill=head_fill, align=centre)
        for cc in (col + 1, col + 2):
            put(p2, 3, cc, "", fill=head_fill)
        p2.merge_cells(start_row=3, start_column=col, end_row=3, end_column=col + 2)
        for j, t in enumerate(("MTD", "Highest Month", "Highest Month Sales")):
            put(p2, 4, col + j, t, font=bold, fill=sub_fill, align=centre)
    pr = 5
    for x in rep["products"]:
        is_total = x["label"] == "Total"
        put(p2, pr, c0, x["label"], font=bold if is_total else None, fill=tot_fill if is_total else None)
        for i, (g, _) in enumerate(GROUPS):
            col = c0 + 1 + i * 3
            put(p2, pr, col, x[g]["mtd"], INR, bold if is_total else None, tot_fill if is_total else None)
            put(p2, pr, col + 1, x[g]["best_month"], font=bold if is_total else None, fill=tot_fill if is_total else None, align=Alignment(horizontal="center"))
            put(p2, pr, col + 2, x[g]["best_sales"], INR, bold if is_total else None, tot_fill if is_total else None)
        pr += 1
    pr += 2
    put(p2, pr, c0, "Cloud Kitchen - By Client", font=white, fill=head_fill)
    put(p2, pr, c0 + 1, "Amt", font=white, fill=head_fill, align=centre)
    for x in rep["cloud"]:
        pr += 1
        put(p2, pr, c0, x["name"])
        put(p2, pr, c0 + 1, x["amount"], INR)
    put(p2, 1, c0 + 11, last_box[0], font=white, fill=head_fill, align=centre)
    put(p2, 2, c0 + 11, last_box[1], align=Alignment(wrap_text=True, vertical="top"))
    p2.row_dimensions[2].height = 48
    put(p2, max(rr, pr) + 2, 1, "All figures are pre-gst", font=Font(italic=True), border=False)
    p2.column_dimensions["A"].width = 46
    p2.column_dimensions["B"].width = 16
    p2.column_dimensions["C"].width = 3
    p2.column_dimensions["D"].width = 34
    for i in range(5, 5 + 9):
        p2.column_dimensions[p2.cell(row=1, column=i).column_letter].width = 17
    p2.column_dimensions[p2.cell(row=1, column=c0 + 11).column_letter].width = 44

    # ── checks ──
    ck = wb.create_sheet("Checks")
    put(ck, 1, 1, "How this report was made, and what to look at", font=Font(bold=True, size=12), border=False)
    notes = [
        "Sales are pre-GST and net of credit notes, by the business unit of the client. Past sales are used up to the last imported day; Order Desk's own approved, dispatched and delivered orders count after it.",
        f"Projection = month to date x {rep['working_days'][1]} working days in the month / {rep['working_days'][0]} so far (Sundays are the only day off).",
        "Days = O/s x 30 / (average sales of the last three completed months x 1.05).",
        "O/s comes from the latest Pending Bills uploaded for each Tally company, matched to clients by name.",
        "Primary Total O/s = the first seven rows + To IPPL of the two old distributors + B2C. Secondary Total O/s = Total + the old distributors' market B2B outstandings. (As in the old sheet.)",
        "The third External Outstandings row = this month's invoices raised to the company's own branch companies (ledgers placed as Inter-company in MIS report data). Months loaded from the old workbook do not carry those invoices, so earlier months show 0 there.",
        "Freezer Scheme and Cloud Kitchen amounts = each listed client's net sales this month (matched by name).",
        "Sales Trend = daily net sales of the last 25 days. Outstandings Trend = the stored daily secondary outstanding.",
    ] + rep["checks"]
    for i, t in enumerate(notes, 3):
        c = put(ck, i, 1, t, border=False, align=Alignment(wrap_text=True, vertical="top"))
    ck.column_dimensions["A"].width = 130

    for sheet in (ws, p2):               # print each page on one landscape sheet
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
