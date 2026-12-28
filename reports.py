import io
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from decimal import Decimal

from gst_calc import D, compute_order_tax
from order_engine import _ist_date_str, _today_ist, is_interstate_supply

BRAND_FILL = PatternFill(start_color="1D4ED8", end_color="1D4ED8", fill_type="solid")
HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
TITLE_FONT = Font(bold=True, size=14, color="0F172A")
SUBTLE_FONT = Font(size=10, color="64748B", italic=True)
TOTAL_FONT = Font(bold=True)

STATUS_LABELS = {
    "draft": "Order Pending", "pending_approval": "In Progress", "approved": "In Progress",
    "in_production": "In Progress", "dispatched": "In Progress", "delivered": "Completed",
    "rejected": "Rejected", "cancelled": "Cancelled", "invoiced": "Invoiced",
    "hold": "On Hold",
    # legacy values still present on old rows (see order_status.LEGACY_TO_CANONICAL)
    "confirmed": "In Progress", "unpaid": "Completed", "partially_paid": "Completed", "paid": "Completed",
}
PAY_LABELS = {
    "received": "Payment Completed", "pending": "Payment Pending", "failed": "Payment Failed",
    "refunded": "Refunded", "not_recorded": "Not Recorded",
}

COLUMNS = [
    "Voucher Type Name", "Order ID", "Date", "Billing Name", "Consignee Name", "Product Info",
    "Qty", "Rate", "Taxable Value",
    "CGST %", "CGST 2.5% - Sale", "SGST %", "SGST 2.5% - Sale", "IGST %", "IGST Amt",
    "Round Off", "Total", "Godown", "Sales Ledger",
    "Ack No", "Ack Date", "IRN NO",
]
COLUMN_WIDTHS = [
    20, 12, 14, 28, 28, 30,
    10, 14, 16,
    8, 14, 8, 14, 8, 14,
    12, 16, 14, 22,
    14, 14, 20,
]

COMPANY_STATE = "Maharashtra"

TALLY_VOUCHER_TYPE = {
    "Mumbai": "Icecream Sale- Mumbai",
    "Pune": "Icecream Sale - Pune",
    "Delhi": "Icecream Sale - Rest of India",
}
TALLY_GODOWN = {
    "Mumbai": "Goregaon",
    "Pune": "Pune",
}
TALLY_SALES_LEDGER = "Sales Gst Local - 5%"

CLIENT_TYPE_LABELS = {"horeca": "B2B", "distributor": "Distributor", "retail": "Retail"}

# Mumbai Metropolitan Region: reported as a single "Mumbai" group, matching the dashboard's By City tab.
MMR_CITIES = {"Mumbai", "Vasai-Virar", "Thane", "Navi Mumbai"}

REPORT_TYPE_LABELS = {
    "all": "All Orders", "month": "Month on Month", "city": "City-wise",
    "client": "Client-wise", "salesperson": "Salesperson-wise",
    "flavour": "Flavour-wise", "sku": "SKU-wise",
}
GROUP_LABELS = {"month": "Month", "city": "City", "client": "Client", "salesperson": "Salesperson"}

LINE_GROUP_KEY_FUNCS = {
    "flavour": lambda l: l.get("flavour_name") or "—",
    "sku": lambda l: l.get("sku_code") or "—",
}
LINE_GROUP_LABELS = {"flavour": "Flavour", "sku": "SKU Code"}
LINE_COLUMNS = ["Date", "Flavour", "SKU Code", "City", "Quantity", "Revenue (INR)"]
LINE_COLUMN_WIDTHS = [14, 30, 16, 16, 12, 16]


def _neutralize_formulas(wb) -> None:
    """Staff-entered text (client names, notes...) that starts with "=" would be
    stored by openpyxl as a live formula; force such cells to plain strings so a
    crafted name can't execute when the export is opened in Excel."""
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"


def _format_date(created_at: str) -> str:
    d = _ist_date_str(created_at)
    try:
        return date.fromisoformat(d).strftime("%d-%m-%Y")
    except (ValueError, TypeError):
        return created_at or ""


def _month_label(created_at: str) -> str:
    d = _ist_date_str(created_at)
    try:
        return date.fromisoformat(d).strftime("%B %Y")
    except (ValueError, TypeError):
        return created_at or "—"


def _report_city(o: dict) -> str:
    city = o.get("city")
    return "Mumbai" if city in MMR_CITIES else (city or "—")


# Tally keeps one company per state, so the Tally import sheet is split the same way.
# Mumbai and Pune share the Maharashtra company; every other city has its own.
_COMPANY_BY_CITY = {"Mumbai": "Maharashtra", "Pune": "Maharashtra", "Bengaluru": "Bengaluru",
                    "Bangalore": "Bengaluru", "Hyderabad": "Hyderabad", "Delhi": "Delhi"}
COMPANY_ORDER = ["Maharashtra", "Bengaluru", "Delhi", "Hyderabad", "Rest of India"]


def _report_company(o: dict) -> str:
    return _COMPANY_BY_CITY.get(_report_city(o), "Rest of India")


def filter_orders_by_city(orders: list, city_filter) -> list:
    """Keep the orders of one city, or of one Tally company ("Maharashtra" = Mumbai + Pune).
    "ROI" keeps the cities that are not one of the five own cities. No filter keeps everything."""
    if not city_filter:
        return orders
    if city_filter == "ROI":
        return [o for o in orders if _report_city(o) not in _COMPANY_BY_CITY]
    if city_filter == "Maharashtra":
        return [o for o in orders if _report_company(o) == "Maharashtra"]
    if city_filter == "Bengaluru":
        return [o for o in orders if _report_city(o) in ("Bengaluru", "Bangalore")]
    return [o for o in orders if _report_city(o) == city_filter]


GROUP_KEY_FUNCS = {
    "month": lambda o: _month_label(o.get("created_at", "")),
    "city": _report_city,
    "client": lambda o: o.get("client_name") or "—",
    "salesperson": lambda o: o.get("salesperson_name") or "—",
}


_IST = timezone(timedelta(hours=5, minutes=30))

def _month_key_ist(created_at: str) -> str:
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00")).astimezone(_IST)
        return dt.strftime("%Y-%m")
    except (ValueError, AttributeError):
        return "0000-00"


def _month_sheet_name(key: str) -> str:
    try:
        return datetime.strptime(key, "%Y-%m").strftime("%b %y")
    except ValueError:
        return "Other"


def _last_12_months_range() -> tuple:
    today = _today_ist()
    month_index = today.year * 12 + (today.month - 1) - 11
    start = date(month_index // 12, month_index % 12 + 1, 1)
    return start.isoformat(), today.isoformat()


def _in_range(created_at: str, date_from: str, date_to: str) -> bool:
    # Compare the "YYYY-MM-DD" prefix directly instead of parsing to a datetime —
    # created_at comes back from Postgres with varying offset formats (e.g. "+00"
    # vs "+00:00") depending on the client/runtime, which previously made
    # datetime.fromisoformat() silently reject rows on some Python versions.
    # Plain ISO-date-string comparison sorts identically to real dates and sidesteps
    # that entirely.
    # Compared as an IST calendar day so orders placed 00:00-05:30 IST aren't
    # filed under the previous day (created_at is stored in UTC).
    date_str = _ist_date_str(created_at)
    if not date_str:
        return True
    if date_from and date_str < date_from:
        return False
    if date_to and date_str > date_to:
        return False
    return True


def _sheet_header(ws, title_text: str, subtitle_text: str, last_col_letter: str):
    pass


def _write_summary_sheet(ws, orders: list, report_type: str, subtitle_text: str):
    group_func = GROUP_KEY_FUNCS[report_type]
    group_label = GROUP_LABELS[report_type]
    columns = [group_label, "Orders", "Total Value (INR)"]
    last_col_letter = get_column_letter(len(columns))

    _sheet_header(ws, f"Icestasy Order Desk — {REPORT_TYPE_LABELS[report_type]} Report", subtitle_text, last_col_letter)

    header_row = 1
    for col, title in enumerate(columns, start=1):
        cell = ws.cell(row=header_row, column=col, value=title)
        cell.font = HEADER_FONT
        cell.fill = BRAND_FILL
        cell.alignment = Alignment(horizontal="center")

    totals = {}
    for o in orders:
        key = group_func(o) or "—"
        entry = totals.setdefault(key, {"count": 0, "value": 0.0})
        entry["count"] += 1
        entry["value"] += o.get("total_amount", 0) or 0

    row = header_row + 1
    grand_total = 0.0
    for name, entry in sorted(totals.items(), key=lambda kv: kv[1]["value"], reverse=True):
        ws.cell(row=row, column=1, value=name)
        ws.cell(row=row, column=2, value=entry["count"])
        amount_cell = ws.cell(row=row, column=3, value=entry["value"])
        amount_cell.number_format = "#,##0.00"
        grand_total += entry["value"]
        row += 1

    ws.cell(row=row, column=1, value="Total").font = TOTAL_FONT
    total_cell = ws.cell(row=row, column=3, value=grand_total)
    total_cell.font = TOTAL_FONT
    total_cell.number_format = "#,##0.00"

    for i, width in enumerate([28, 12, 20], start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = f"A{header_row + 1}"
    ws.auto_filter.ref = f"A{header_row}:{last_col_letter}{header_row}"


def tally_item_name(line: dict) -> str:
    """The stock item name Tally knows a line by, e.g. "Amrood - Bulk"."""
    name = line.get("flavour_name") or ""
    name = name.replace("(FD)", "(Frozen Dessert)")
    name = re.sub(r"\s*\((?!Frozen Dessert)[^)]*\)", "", name).strip()
    fmt_name = line.get("format_name") or ""
    if fmt_name == "4L Bulk":
        fmt_name = "Bulk"
    if fmt_name and fmt_name != "—":
        name = f"{name} - {fmt_name}" if name else fmt_name
    return name


def _write_orders_sheet(ws, orders: list, subtitle_text: str):
    last_col_letter = get_column_letter(len(COLUMNS))
    _sheet_header(ws, "Icestasy Order Desk — Orders Report", subtitle_text, last_col_letter)

    header_row = 1
    for col, title in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=header_row, column=col, value=title)
        cell.font = HEADER_FONT
        cell.fill = BRAND_FILL
        cell.alignment = Alignment(horizontal="center")

    row = header_row + 1
    total_qty = Decimal("0")
    total_taxable = Decimal("0")
    total_cgst = Decimal("0")
    total_sgst = Decimal("0")
    total_igst = Decimal("0")
    total_round_off = Decimal("0")
    total_grand = Decimal("0")

    for o in orders:
        order_id = o.get("id") or ""
        order_date = _format_date(o.get("created_at", ""))
        city = _report_city(o)
        client = o.get("client_name") or ""
        consignee = (o.get("consignee_name") or "").strip() or client
        voucher_type = TALLY_VOUCHER_TYPE.get(city, f"Icecream Sale - {city}")
        godown = TALLY_GODOWN.get(city, city)
        sales_ledger = TALLY_SALES_LEDGER
        shipping_state = (o.get("shipping_state") or "").strip()
        is_interstate = is_interstate_supply(shipping_state)

        lines = o.get("lines") or []
        if not lines:
            # An order with no lines is not a voucher: Tally would see a header with no
            # items and no Total. Leave it out of the file.
            continue

        # Tax is computed per rate bucket with exact half-up Decimal rounding.
        # Raises UnsupportedGstRate if any line is not 5%: the voucher layout is 5% only.
        tax = compute_order_tax(lines, is_interstate)

        line_rows_start = row
        for ln, lt in zip(lines, tax["lines"]):
            qty = D(ln.get("quantity"))
            rate = D(ln.get("unit_price"))
            taxable = lt["taxable"]
            half_rate = lt["rate"] / 2
            if is_interstate:
                cgst_pct = sgst_pct = Decimal("0")
                igst_pct = lt["rate"]
            else:
                cgst_pct = sgst_pct = half_rate
                igst_pct = Decimal("0")
            cgst_amt, sgst_amt, igst_amt = lt["cgst"], lt["sgst"], lt["igst"]

            product_info = tally_item_name(ln)

            values = [
                voucher_type, order_id, order_date, client, consignee, product_info,
                qty, rate, taxable,
                cgst_pct, cgst_amt, sgst_pct, sgst_amt, igst_pct, igst_amt,
                "", "", godown, sales_ledger, "", "", "",
            ]
            for col, val in enumerate(values, start=1):
                cell = ws.cell(row=row, column=col, value=val)
                if col == 7:
                    cell.number_format = "#,##0"
                elif col in (8, 9, 11, 13, 15, 17):
                    cell.number_format = "#,##0.00"
                elif col in (10, 12, 14):
                    cell.number_format = "0.0"

            total_qty += qty
            row += 1

        order_taxable, order_cgst = tax["taxable"], tax["cgst"]
        order_sgst, order_igst = tax["sgst"], tax["igst"]
        order_grand, order_round_off = tax["grand_total"], tax["round_off"]

        if order_round_off != 0:
            ro_cell = ws.cell(row=line_rows_start, column=16, value=order_round_off)
            ro_cell.number_format = "#,##0.00"

        total_cell = ws.cell(row=line_rows_start, column=17, value=order_grand)
        total_cell.number_format = "#,##0.00"

        total_taxable += order_taxable
        total_cgst += order_cgst
        total_sgst += order_sgst
        total_igst += order_igst
        total_round_off += order_round_off
        total_grand += order_grand

    # Totals row
    ws.cell(row=row, column=6, value="Total").font = TOTAL_FONT
    for col, val, fmt in [
        (7, total_qty, "#,##0"),
        (9, total_taxable, "#,##0.00"),
        (11, total_cgst, "#,##0.00"),
        (13, total_sgst, "#,##0.00"),
        (15, total_igst, "#,##0.00"),
        (16, total_round_off, "#,##0.00"),
        (17, total_grand, "#,##0.00"),
    ]:
        c = ws.cell(row=row, column=col, value=val)
        c.font = TOTAL_FONT
        c.number_format = fmt

    for i, width in enumerate(COLUMN_WIDTHS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width

    ws.freeze_panes = f"A{header_row + 1}"
    ws.auto_filter.ref = f"A{header_row}:{last_col_letter}{header_row}"


def _write_flavour_summary_sheet(ws, lines: list, report_type: str, subtitle_text: str):
    group_func = LINE_GROUP_KEY_FUNCS[report_type]
    group_label = LINE_GROUP_LABELS[report_type]
    columns = [group_label, "Qty Sold", "Revenue (INR)"]
    last_col_letter = get_column_letter(len(columns))

    _sheet_header(ws, f"Icestasy Order Desk — {REPORT_TYPE_LABELS[report_type]} Report", subtitle_text, last_col_letter)

    header_row = 1
    for col, title in enumerate(columns, start=1):
        cell = ws.cell(row=header_row, column=col, value=title)
        cell.font = HEADER_FONT
        cell.fill = BRAND_FILL
        cell.alignment = Alignment(horizontal="center")

    totals = {}
    for l in lines:
        key = group_func(l) or "—"
        entry = totals.setdefault(key, {"qty": 0.0, "revenue": 0.0})
        entry["qty"] += l.get("quantity", 0) or 0
        entry["revenue"] += l.get("revenue", 0) or 0

    row = header_row + 1
    grand_qty = 0.0
    grand_revenue = 0.0
    for name, entry in sorted(totals.items(), key=lambda kv: kv[1]["qty"], reverse=True):
        ws.cell(row=row, column=1, value=name)
        qty_cell = ws.cell(row=row, column=2, value=entry["qty"])
        qty_cell.number_format = "#,##0"
        rev_cell = ws.cell(row=row, column=3, value=entry["revenue"])
        rev_cell.number_format = "#,##0.00"
        grand_qty += entry["qty"]
        grand_revenue += entry["revenue"]
        row += 1

    ws.cell(row=row, column=1, value="Total").font = TOTAL_FONT
    qty_total_cell = ws.cell(row=row, column=2, value=grand_qty)
    qty_total_cell.font = TOTAL_FONT
    qty_total_cell.number_format = "#,##0"
    rev_total_cell = ws.cell(row=row, column=3, value=grand_revenue)
    rev_total_cell.font = TOTAL_FONT
    rev_total_cell.number_format = "#,##0.00"

    for i, width in enumerate([30, 12, 16], start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = f"A{header_row + 1}"
    ws.auto_filter.ref = f"A{header_row}:{last_col_letter}{header_row}"


def _write_flavour_detail_sheet(ws, lines: list, subtitle_text: str):
    last_col_letter = get_column_letter(len(LINE_COLUMNS))
    _sheet_header(ws, "Icestasy Order Desk — Flavour Sales Detail", subtitle_text, last_col_letter)

    header_row = 1
    for col, title in enumerate(LINE_COLUMNS, start=1):
        cell = ws.cell(row=header_row, column=col, value=title)
        cell.font = HEADER_FONT
        cell.fill = BRAND_FILL
        cell.alignment = Alignment(horizontal="center")

    row = header_row + 1
    total_qty = 0.0
    total_revenue = 0.0
    for l in sorted(lines, key=lambda x: x.get("created_at") or ""):
        values = [
            _format_date(l.get("created_at", "")), l.get("flavour_name"), l.get("sku_code"),
            l.get("city"), l.get("quantity", 0), l.get("revenue", 0),
        ]
        for col, val in enumerate(values, start=1):
            cell = ws.cell(row=row, column=col, value=val)
            if col == 5:
                cell.number_format = "#,##0"
            if col == 6:
                cell.number_format = "#,##0.00"
        total_qty += l.get("quantity", 0) or 0
        total_revenue += l.get("revenue", 0) or 0
        row += 1

    ws.cell(row=row, column=4, value="Total").font = TOTAL_FONT
    qty_cell = ws.cell(row=row, column=5, value=total_qty)
    qty_cell.font = TOTAL_FONT
    qty_cell.number_format = "#,##0"
    rev_cell = ws.cell(row=row, column=6, value=total_revenue)
    rev_cell.font = TOTAL_FONT
    rev_cell.number_format = "#,##0.00"

    for i, width in enumerate(LINE_COLUMN_WIDTHS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = f"A{header_row + 1}"
    ws.auto_filter.ref = f"A{header_row}:{last_col_letter}{header_row}"


def build_flavour_sales_workbook(lines: list, role_label: str, full_name: str,
                                  report_type: str = "flavour", date_from: str = None, date_to: str = None,
                                  orders_without_lines: int = 0, value_without_lines: float = 0.0) -> io.BytesIO:
    if report_type not in ("flavour", "sku"):
        report_type = "flavour"
    if date_from or date_to:
        lines = [l for l in lines if _in_range(l.get("created_at", ""), date_from, date_to)]

    generated = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    range_text = f" · {date_from or '…'} to {date_to or '…'}" if (date_from or date_to) else ""
    total_qty = sum(l.get("quantity", 0) or 0 for l in lines)
    subtitle_text = f"{full_name} · {role_label} · Generated {generated} · {total_qty:.0f} units sold{range_text}"
    if orders_without_lines:
        subtitle_text += (f" · Pre-tax product revenue; excludes {orders_without_lines} orders "
                           f"(₹{value_without_lines:,.2f}) with no recorded line items")

    wb = Workbook()
    summary_ws = wb.active
    summary_ws.title = "Summary"
    _write_flavour_summary_sheet(summary_ws, lines, report_type, subtitle_text)
    detail_ws = wb.create_sheet("Detail")
    _write_flavour_detail_sheet(detail_ws, lines, subtitle_text)

    _neutralize_formulas(wb)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


CLIENT_SUMMARY_COLUMNS = ["Client", "City", "Orders", "Total Amount (INR)", "Amount Paid (INR)", "Amount Pending (INR)"]
CLIENT_SUMMARY_WIDTHS = [30, 16, 10, 20, 20, 20]


def _write_client_summary_sheet(ws, orders: list, subtitle_text: str):
    columns = CLIENT_SUMMARY_COLUMNS
    last_col_letter = get_column_letter(len(columns))
    _sheet_header(ws, "Icestasy Order Desk — Client Summary", subtitle_text, last_col_letter)

    header_row = 1
    for col, title in enumerate(columns, start=1):
        cell = ws.cell(row=header_row, column=col, value=title)
        cell.font = HEADER_FONT
        cell.fill = BRAND_FILL
        cell.alignment = Alignment(horizontal="center")

    clients = {}
    for o in orders:
        name = o.get("client_name") or "—"
        entry = clients.setdefault(name, {"city": o.get("city") or "—", "count": 0, "total": 0.0, "paid": 0.0})
        entry["count"] += 1
        entry["total"] += o.get("total_amount", 0) or 0
        entry["paid"] += o.get("amount_paid", 0) or 0

    row = header_row + 1
    grand_total = grand_paid = grand_pending = 0.0
    grand_count = 0
    for name, e in sorted(clients.items(), key=lambda kv: kv[1]["total"], reverse=True):
        pending = e["total"] - e["paid"]
        ws.cell(row=row, column=1, value=name)
        ws.cell(row=row, column=2, value=e["city"])
        ws.cell(row=row, column=3, value=e["count"])
        for col, val in [(4, e["total"]), (5, e["paid"]), (6, pending)]:
            c = ws.cell(row=row, column=col, value=val)
            c.number_format = "#,##0.00"
        grand_count += e["count"]
        grand_total += e["total"]
        grand_paid += e["paid"]
        grand_pending += pending
        row += 1

    ws.cell(row=row, column=1, value="Total").font = TOTAL_FONT
    ws.cell(row=row, column=3, value=grand_count).font = TOTAL_FONT
    for col, val in [(4, grand_total), (5, grand_paid), (6, grand_pending)]:
        c = ws.cell(row=row, column=col, value=val)
        c.font = TOTAL_FONT
        c.number_format = "#,##0.00"

    for i, width in enumerate(CLIENT_SUMMARY_WIDTHS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = f"A{header_row + 1}"
    ws.auto_filter.ref = f"A{header_row}:{last_col_letter}{header_row}"


def build_orders_workbook(orders: list, role_label: str, full_name: str,
                           report_type: str = "all", date_from: str = None, date_to: str = None,
                           split_by_company: bool = False) -> io.BytesIO:
    if report_type not in REPORT_TYPE_LABELS:
        report_type = "all"
    if report_type == "month" and not date_from and not date_to:
        date_from, date_to = _last_12_months_range()
    if date_from or date_to:
        orders = [o for o in orders if _in_range(o.get("created_at", ""), date_from, date_to)]

    generated = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    range_text = f" · {date_from or '…'} to {date_to or '…'}" if (date_from or date_to) else ""
    subtitle_text = f"{full_name} · {role_label} · Generated {generated} · {len(orders)} orders{range_text}"

    wb = Workbook()
    if report_type == "all":
        # One sheet per month, or per company and month when the report covers all cities,
        # so each Tally company gets its own import sheet.
        month_groups = defaultdict(list)
        for o in orders:
            company = _report_company(o) if split_by_company else ""
            month_groups[(COMPANY_ORDER.index(company) if company else 0, company,
                          _month_key_ist(o.get("created_at", "")))].append(o)
        first = True
        for key in sorted(month_groups.keys()):
            month_orders = month_groups[key]
            _, company, month_key = key
            sheet_name = _month_sheet_name(month_key)
            if company:
                sheet_name = f"{company} {sheet_name}"[:31]
            if first:
                ws = wb.active
                ws.title = sheet_name
                first = False
            else:
                ws = wb.create_sheet(sheet_name)
            month_sub = f"{full_name} · {role_label} · Generated {generated} · {len(month_orders)} orders · {sheet_name}"
            _write_orders_sheet(ws, month_orders, month_sub)
        if first:
            ws = wb.active
            ws.title = "Orders"
            _write_orders_sheet(ws, [], subtitle_text)
    else:
        summary_ws = wb.active
        summary_ws.title = "Summary"
        _write_summary_sheet(summary_ws, orders, report_type, subtitle_text)
        detail_ws = wb.create_sheet("Orders")
        _write_orders_sheet(detail_ws, orders, subtitle_text)

    _neutralize_formulas(wb)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


CLIENT_COLUMNS = ["Business Name", "Type", "Contact Name", "Phone", "GSTIN", "FSSAI No",
                  "City", "Locality", "State", "Address"]
CLIENT_COLUMN_WIDTHS = [28, 14, 22, 18, 20, 18, 16, 20, 16, 40]


def build_clients_workbook(clients: list) -> io.BytesIO:
    generated = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    subtitle_text = f"Generated {generated} · {len(clients)} clients"
    last_col_letter = get_column_letter(len(CLIENT_COLUMNS))

    wb = Workbook()
    ws = wb.active
    ws.title = "Clients"

    _sheet_header(ws, "Icestasy Order Desk — Client List", subtitle_text, last_col_letter)

    header_row = 1
    for col, title in enumerate(CLIENT_COLUMNS, start=1):
        cell = ws.cell(row=header_row, column=col, value=title)
        cell.font = HEADER_FONT
        cell.fill = BRAND_FILL
        cell.alignment = Alignment(horizontal="center")

    row = header_row + 1
    for c in clients:
        addrs = c.get("addresses") or []
        default_addr = next((a for a in addrs if a.get("is_default")), addrs[0] if addrs else None)
        addr = default_addr or {}
        addr_parts = [p for p in [addr.get("line1"), addr.get("line2")] if p]
        addr_text = ", ".join(addr_parts)

        ws.cell(row=row, column=1, value=c.get("business_name") or "")
        ws.cell(row=row, column=2, value=c.get("client_type") or "")
        ws.cell(row=row, column=3, value=c.get("primary_contact_name") or "")
        ws.cell(row=row, column=4, value=c.get("primary_contact_phone") or "")
        ws.cell(row=row, column=5, value=c.get("gstin") or "")
        ws.cell(row=row, column=6, value=c.get("fssai_no") or "")
        ws.cell(row=row, column=7, value=c.get("city") or "")
        ws.cell(row=row, column=8, value=addr.get("locality") or c.get("place") or "")
        ws.cell(row=row, column=9, value=addr.get("state") or c.get("state") or "")
        ws.cell(row=row, column=10, value=addr_text)
        row += 1

    for col, width in enumerate(CLIENT_COLUMN_WIDTHS, start=1):
        ws.column_dimensions[get_column_letter(col)].width = width

    ws.freeze_panes = f"A{header_row + 1}"
    ws.auto_filter.ref = f"A{header_row}:{last_col_letter}{header_row}"

    _neutralize_formulas(wb)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


CREDIT_NOTE_COLUMNS = ["Credit Note No", "Date", "Status", "Client", "City", "Invoice No", "Invoice Date",
                       "Discount %", "Amount", "Reason", "Issued By", "Cancel Reason"]
CREDIT_NOTE_COLUMN_WIDTHS = [18, 14, 12, 30, 14, 18, 14, 12, 14, 30, 20, 30]


def build_credit_notes_workbook(notes: list, subtitle: str = "") -> io.BytesIO:
    wb = Workbook()
    ws = wb.active
    ws.title = "Credit notes"
    generated = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    last = get_column_letter(len(CREDIT_NOTE_COLUMNS))
    _sheet_header(ws, "Icestasy Order Desk — Credit Notes",
                  f"Generated {generated} · {len(notes)} credit notes{(' · ' + subtitle) if subtitle else ''}", last)
    for col, title in enumerate(CREDIT_NOTE_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col, value=title)
        cell.font = HEADER_FONT
        cell.fill = BRAND_FILL
        cell.alignment = Alignment(horizontal="center")
    row = 2
    for n in notes:
        values = [n["cn_no"], _format_date(n["created_at"]), n["status"].title(), n["client_name"], n["city"],
                  n["order_no"], _format_date(n["invoice_date"]) if n.get("invoice_date") else "",
                  n["discount_pct"], n["amount"], n["reason"], n["issued_by"], n.get("cancel_reason") or ""]
        for col, v in enumerate(values, start=1):
            ws.cell(row=row, column=col, value=v)
        ws.cell(row=row, column=9).number_format = "#,##0.00"
        row += 1
    total_issued = sum(n["amount"] for n in notes if n["status"] == "issued")
    ws.cell(row=row, column=8, value="Total issued").font = Font(bold=True)
    c = ws.cell(row=row, column=9, value=round(total_issued, 2))
    c.font = Font(bold=True)
    c.number_format = "#,##0.00"
    for col, width in enumerate(CREDIT_NOTE_COLUMN_WIDTHS, start=1):
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{last}{max(row - 1, 1)}"
    _neutralize_formulas(wb)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
