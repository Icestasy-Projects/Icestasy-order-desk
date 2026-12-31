"""Turn the old outstandings and sales workbooks into one JSON file for the MIS report's data ("MIS data" card).

    python scripts/convert_mis_workbooks.py "Outstandings Collation.xlsx" "Combined Sales DMS.xlsx" mis_data.json

Reads (never writes) the two workbooks:
  - outstandings workbook, tabs "P Vs S (Os)" (daily primary and secondary outstanding) and "MPBDH (Os - Days)"
    (daily days by city) -> os_daily
  - sales workbook, tab "Pkg & Misc" (monthly packaging and misc totals) -> pkg_misc; tab "Reports (X)":
    the two client lists (Freezer Scheme, Cloud Kitchen) -> lists, and the old distributors' outstandings that
    nobody changes (two old distributors, and bad debts) -> inputs

The output holds real figures and client names: never commit it. Run it with `python -I` on files you trust.
"""
import json
import sys
from datetime import date, datetime

import openpyxl

DAY_COLS = ["mumbai", "pune", "bengaluru", "delhi", "hyderabad", "total"]


def _d(v):
    return v.date().isoformat() if isinstance(v, datetime) else (v.isoformat() if isinstance(v, date) else None)


def _num(v):
    return round(float(v), 2) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def read_os_daily(wb) -> list:
    """-> [{day, primary, secondary, days: {mumbai.., total}}] newest data wins when a day is in both blocks."""
    out = {}

    def block(ws, c0, width, header_rows=2):
        for r in ws.iter_rows(min_row=header_rows + 1, values_only=True):
            row = tuple(r[c0:c0 + width])
            row += (None,) * (width - len(row))   # the older block has no total column
            if isinstance(row[0], datetime):
                yield row

    ps = wb["P Vs S (Os)"]
    for c0 in (1, 8):  # two blocks side by side: Date, Day, Week, Primary, Secondary
        for row in block(ps, c0, 5):
            p, s = _num(row[3]), _num(row[4])
            if p is not None or s is not None:
                out.setdefault(_d(row[0]), {})["primary"], out[_d(row[0])]["secondary"] = p, s
    dd = wb["MPBDH (Os - Days)"]
    for c0, width in ((1, 7), (10, 7)):  # Date + five cities + total
        for row in block(dd, c0, width, 1):
            days = {k: _num(v) for k, v in zip(DAY_COLS, row[1:])}
            if any(v is not None for v in days.values()):
                out.setdefault(_d(row[0]), {})["days"] = days
    return [{"day": d, "primary": v.get("primary"), "secondary": v.get("secondary"), "days": v.get("days")}
            for d, v in sorted(out.items()) if v.get("primary") or v.get("secondary")]


def read_pkg_misc(wb) -> list:
    out = []
    for r in wb["Pkg & Misc"].iter_rows(min_row=4, values_only=True):
        if isinstance(r[1], datetime):
            out.append({"month": r[1].date().replace(day=1).isoformat(), "pkg": _num(r[18]) or 0, "misc": _num(r[19]) or 0})
    return out


def read_reports_x(wb) -> tuple:
    ws = wb["Reports (X)"]
    rows = list(ws.iter_rows(min_row=1, max_row=40, values_only=True))
    col = openpyxl.utils.column_index_from_string
    freezer = [str(r[col("AI") - 1]).strip() for r in rows[3:18] if r[col("AI") - 1] and str(r[col("AI") - 1]).strip() != "Grand Total"]
    cloud = [str(r[col("AR") - 1]).strip() for r in rows[16:19] if r[col("AR") - 1]]
    g = lambda c, i: _num(rows[i - 1][col(c) - 1]) or 0
    inputs = {  # the old distributors' market outstandings: they only change when someone asks for it
        "pune_distributor_market_b2b": g("BU", 24), "pune_distributor_market_b2c": g("BU", 28),
        "bengaluru_distributor_market_b2b": g("BZ", 25), "bengaluru_distributor_market_b2c": g("BZ", 29), "bengaluru_distributor_bad_debts": g("BZ", 35),
    }
    # the names of the three External Outstandings rows are typed in the sheet (B20:B22): they travel as data, not code
    lists = {"freezer_scheme": freezer, "cloud_kitchen": cloud,
             "external_names": [str(rows[i][col("B") - 1]).strip() for i in (19, 20, 21) if rows[i][col("B") - 1]]}
    return lists, inputs


def main(os_path, sales_path, out_path):
    wo = openpyxl.load_workbook(os_path, read_only=True, data_only=True)
    ws = openpyxl.load_workbook(sales_path, read_only=True, data_only=True)
    lists, inputs = read_reports_x(ws)
    data = {"os_daily": read_os_daily(wo), "pkg_misc": read_pkg_misc(ws), "lists": lists, "inputs": inputs}
    with open(out_path, "w") as f:
        json.dump(data, f)
    print({k: (len(v) if isinstance(v, (list, dict)) else v) for k, v in data.items()})


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:])
