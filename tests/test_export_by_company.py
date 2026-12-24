import io

from openpyxl import load_workbook

from reports import build_orders_workbook, filter_orders_by_city


def _order(oid, city, created="2026-12-10T10:00:00+00:00"):
    return {"id": oid, "created_at": created, "client_name": f"Client {oid}", "consignee_name": "",
            "shipping_state": "", "city": city, "total_amount": 1000.0, "status": "approved",
            "order_no": f"X/26/12/{oid:04d}", "amount_paid": 0.0,
            "lines": [{"flavour_name": "Mango", "format_name": "4L Bulk", "quantity": 1,
                       "unit_price": 1000.0, "line_total": 1000.0}]}


ORDERS = [_order(1, "Mumbai"), _order(2, "Pune"), _order(3, "Thane"), _order(4, "Bangalore"),
          _order(5, "Hyderabad"), _order(6, "Delhi"), _order(7, "Jaipur"),
          _order(8, "Mumbai", "2026-11-05T10:00:00+00:00")]


def _sheets(orders, **kw):
    buf = build_orders_workbook(orders, role_label="Admin", full_name="T", report_type="all", **kw)
    wb = load_workbook(io.BytesIO(buf.getvalue()))
    return {ws.title: ws for ws in wb.worksheets}


def _ids(ws):
    rows = [[c.value for c in r] for r in ws.iter_rows()]
    hdr_i = next(i for i, r in enumerate(rows) if "Billing Name" in r)
    col = rows[hdr_i].index("Billing Name")
    return sorted({r[col] for r in rows[hdr_i + 1:] if r[col] and str(r[col]).startswith("Client ")})


def test_all_cities_gives_one_sheet_per_company_and_month():
    sheets = _sheets(ORDERS, split_by_company=True)
    assert list(sheets) == ["Maharashtra Nov 26", "Maharashtra Dec 26", "Bengaluru Dec 26",
                            "Delhi Dec 26", "Hyderabad Dec 26", "Rest of India Dec 26"]
    assert _ids(sheets["Maharashtra Dec 26"]) == ["Client 1", "Client 2", "Client 3"]
    assert _ids(sheets["Bengaluru Dec 26"]) == ["Client 4"]
    assert _ids(sheets["Rest of India Dec 26"]) == ["Client 7"]


def test_single_city_keeps_month_sheets():
    sheets = _sheets(filter_orders_by_city(ORDERS, "Hyderabad"))
    assert list(sheets) == ["Dec 26"]


def test_maharashtra_filter_is_mumbai_and_pune():
    got = filter_orders_by_city(ORDERS, "Maharashtra")
    assert sorted(o["id"] for o in got) == [1, 2, 3, 8]
    assert [o["id"] for o in filter_orders_by_city(ORDERS, "Pune")] == [2]
    assert [o["id"] for o in filter_orders_by_city(ORDERS, "Bengaluru")] == [4]
    assert [o["id"] for o in filter_orders_by_city(ORDERS, "ROI")] == [7]
    assert len(filter_orders_by_city(ORDERS, "")) == len(ORDERS)
