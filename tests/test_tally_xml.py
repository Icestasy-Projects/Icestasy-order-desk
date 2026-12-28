import sys
import xml.etree.ElementTree as ET
from decimal import Decimal as Dm
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tally_xml  # noqa: E402
from gst_calc import UnsupportedGstRate  # noqa: E402


def _line(flavour, qty, price, fmt="4L Bulk"):
    return {"flavour_name": flavour, "format_name": fmt, "quantity": qty, "unit_price": price,
            "line_total": qty * price, "gst_rate": 5.0}


def _order(oid=1, lines=None, status="approved", city="Hyderabad", **kw):
    o = {"id": oid, "order_no": f"HYD/26/12/{oid:04d}", "status": status, "city": city, "client_name": "Baron & Co - Tilak's",
         "created_at": "2026-12-24T06:56:09+00:00", "lines": lines if lines is not None else
         [_line("Amrood", 3, 1399), _line("Mysore Paak", 1, 2299)]}
    o.update(kw)
    return o


def _party(oid=1, consignee="", ship_state="Telangana"):
    addr = {"line1": "1-65/K/111, Kakateeya Hills", "line2": "Madhapur", "locality": "Hyderabad",
            "state": ship_state, "pincode": "500081", "gstin": ""}
    return {oid: {"order_no": f"HYD/26/12/{oid:04d}", "party_name": "Baron & Co - Tilak's", "party_gstin": "36AASFB4027C1ZN",
                  "bill": addr, "ship": addr, "consignee_name": consignee}}


def _vouchers(data):
    return ET.fromstring(data).findall(".//VOUCHER")


def test_one_voucher_per_billable_order_and_skips_the_rest():
    orders = [_order(1), _order(2, status="draft"), _order(3, status="cancelled"), _order(4, lines=[])]
    party = {**_party(1), **_party(2), **_party(3), **_party(4)}
    data, n = tally_xml.build_tally_xml(orders, party)
    assert n == 1 and len(_vouchers(data)) == 1


def test_entries_balance_and_match_gst_calc():
    data, _ = tally_xml.build_tally_xml([_order(1)], _party(1))
    v = _vouchers(data)[0]
    amounts = {le.findtext("LEDGERNAME"): Dm(le.findtext("AMOUNT")) for le in v.findall("LEDGERENTRIES.LIST")}
    assert amounts["Baron & Co - Tilak's"] == Dm("-6821.00")          # party owes the total
    assert amounts[tally_xml.CGST_LEDGER] == Dm("162.41")
    assert amounts[tally_xml.SGST_LEDGER] == Dm("162.41")
    assert amounts[tally_xml.ROUND_OFF_LEDGER] == Dm("0.18")
    items = sum(Dm(i.findtext("AMOUNT")) for i in v.findall("ALLINVENTORYENTRIES.LIST"))
    assert items == Dm("6496.00")
    assert sum(amounts.values()) + items == 0                          # the voucher balances


def test_round_off_is_negative_when_rounded_down():
    # taxable 100.10 + 2.50 + 2.50 = 105.10 -> 105, round off -0.10 (a debit)
    o = _order(1, lines=[_line("Amrood", 1, Dm("100.10"))])
    data, _ = tally_xml.build_tally_xml([o], _party(1))
    v = _vouchers(data)[0]
    ro = [le for le in v.findall("LEDGERENTRIES.LIST") if le.findtext("LEDGERNAME") == tally_xml.ROUND_OFF_LEDGER][0]
    assert Dm(ro.findtext("AMOUNT")) == Dm("-0.10")


def test_inventory_lines_name_godown_and_sales_ledger():
    data, _ = tally_xml.build_tally_xml([_order(1)], _party(1))
    inv = _vouchers(data)[0].findall("ALLINVENTORYENTRIES.LIST")
    assert inv[0].findtext("STOCKITEMNAME") == "Amrood - Bulk"
    assert inv[0].findtext("RATE") == "1399.00/Nos"
    assert inv[0].findtext("BILLEDQTY").strip() == "3 Nos"
    assert inv[0].findtext("BATCHALLOCATIONS.LIST/GODOWNNAME") == "Main Location"
    assert inv[0].findtext("BATCHALLOCATIONS.LIST/BATCHNAME") == "00"   # live stock is in batch 00, not Primary Batch
    assert inv[0].findtext("ACCOUNTINGALLOCATIONS.LIST/LEDGERNAME") == tally_xml.SALES_LEDGER


def test_consignee_is_separate_and_defaults_to_billing():
    same = _vouchers(tally_xml.build_tally_xml([_order(1)], _party(1))[0])[0]
    assert same.findtext("CONSIGNEEMAILINGNAME") == "Baron & Co - Tilak's"
    diff = _vouchers(tally_xml.build_tally_xml([_order(1)], _party(1, consignee="Kembara Asian Kitchen"))[0])[0]
    assert diff.findtext("PARTYLEDGERNAME") == "Baron & Co - Tilak's"
    assert diff.findtext("CONSIGNEEMAILINGNAME") == "Kembara Asian Kitchen"
    # Tally reads the Consignee Details screen from BASICBUYERNAME / BASICBUYERADDRESS.LIST
    assert diff.findtext("BASICBUYERNAME") == "Kembara Asian Kitchen"     # shows as Consignee (Ship to); no ledger is created
    assert diff.findtext("PARTYMAILINGNAME") == "Baron & Co - Tilak's"
    assert diff.findtext("BASICBUYERADDRESS.LIST/BASICBUYERADDRESS") == "1-65/K/111, Kakateeya Hills"
    assert diff.find("CONSIGNEEADDRESS.LIST") is None
    assert diff.findtext("CONSIGNEEGSTIN") is None          # does not borrow the buyer's GSTIN
    assert same.findtext("CONSIGNEEGSTIN") == "36AASFB4027C1ZN"
    assert diff.findtext("CONSIGNEEPINCODE") == "500081"


def test_special_characters_and_control_characters_are_safe():
    party = _party(1)
    party[1]["party_name"] = 'A & B <Cafe> "Q"'
    party[1]["bill"] = dict(party[1]["bill"], line1="1-65/K/111,KAKATEEYA _x000D_\nHILLS\x0b,")
    data, _ = tally_xml.build_tally_xml([_order(1)], party)
    v = _vouchers(data)[0]                     # parses, so it is well formed
    assert v.findtext("PARTYLEDGERNAME") == 'A & B <Cafe> "Q"'
    assert "_x000D_" not in data.decode() and "\x0b" not in data.decode()


def test_narration_carries_the_order_reference():
    v = _vouchers(tally_xml.build_tally_xml([_order(7)], _party(7))[0])[0]
    assert "HYD/26/12/0007" in v.findtext("NARRATION")


def test_one_file_per_company_when_split():
    orders = [_order(1, city="Hyderabad"), _order(2, city="Delhi"), _order(3, city="Mumbai")]
    party = {**_party(1), **_party(2), **_party(3)}
    files = tally_xml.build_tally_xml_files(orders, party, split_by_company=True, stamp="2026-12-24")
    names = [f[0] for f in files]
    assert len(files) == 3 and any("Hyderabad" in n for n in names) and any("Maharashtra" in n for n in names)
    one = tally_xml.build_tally_xml_files(orders, party, split_by_company=False, stamp="2026-12-24")
    assert len(one) == 1 and one[0][2] == 3


def test_refuses_non_5_percent():
    bad = _line("Amrood", 1, 100)
    bad["gst_rate"] = 18.0
    with pytest.raises(UnsupportedGstRate):
        tally_xml.build_tally_xml([_order(1, lines=[bad])], _party(1))


def test_consignee_ledger_switch(monkeypatch):
    monkeypatch.setattr(tally_xml, "CONSIGNEE_AS_LEDGER", False)
    v = _vouchers(tally_xml.build_tally_xml([_order(1)], _party(1, consignee="Kembara Asian Kitchen"))[0])[0]
    assert v.findtext("BASICBUYERNAME") == "Baron & Co - Tilak's"
    assert v.findtext("CONSIGNEEMAILINGNAME") == "Kembara Asian Kitchen"


def _locality_party(oid, locality, city="Delhi", state="Delhi"):
    addr = {"line1": "N-19", "line2": "", "locality": locality, "city": city, "state": state, "pincode": "110001", "gstin": ""}
    return {oid: {"order_no": f"DEL/26/12/{oid:04d}", "party_name": "Client", "party_gstin": "", "bill": addr, "ship": addr,
                  "consignee_name": ""}}


def test_a_neighbourhood_name_never_becomes_the_voucher_type():
    # The order's own city is the address locality, which is not a city Tally has a company for.
    order = _order(1, city="Connaught Place")
    party = _locality_party(1, "Connaught Place")
    assert tally_xml.tally_city(order, party[1]) == "Delhi"
    v = _vouchers(tally_xml.build_tally_xml([order], party)[0])[0]
    assert v.get("VCHTYPE") == "Icecream Sale - Rest of India" == v.findtext("VOUCHERTYPENAME")


def test_neighbourhood_orders_land_in_their_citys_company_file():
    orders = [_order(1, city="Connaught Place"), _order(2, city="Hyderabad")]
    party = {**_locality_party(1, "Connaught Place"), **_party(2)}
    files = tally_xml.build_tally_xml_files(orders, party, split_by_company=True, stamp="2026-12-24")
    assert sorted(f[0].split("vouchers-")[1].rsplit("-", 3)[0] for f in files) == ["Delhi", "Hyderabad"]


def test_unknown_city_uses_the_rest_of_india_voucher_type():
    order = _order(1, city="Jaipur")
    party = _locality_party(1, "C Scheme", city="Jaipur", state="Rajasthan")
    assert tally_xml.tally_city(order, party[1]) == "Rest of India"
    v = _vouchers(tally_xml.build_tally_xml([order], party)[0])[0]
    assert v.get("VCHTYPE") == "Icecream Sale - Rest of India"


def test_known_localities_still_resolve():
    assert tally_xml.tally_city({"city": "Thane"}, {}) == "Mumbai"
    assert tally_xml.tally_city({"city": "Pune"}, {}) == "Pune"


def test_unknown_neighbourhood_gets_the_citys_order_code_and_region():
    import order_engine as oe
    addr = {"locality": "Connaught Place", "city": "Delhi"}
    assert oe.address_place(addr) == "Delhi"
    assert oe._order_city_code(oe.address_place(addr)) == "DEL"
    assert oe._region_role_for_city(oe.address_place(addr)) == "delhi_head"
    # a known locality still wins, and a missing locality falls back to the city
    assert oe.address_place({"locality": "Kondapur", "city": "Hyderabad"}) == "Kondapur"
    assert oe.address_place({"locality": None, "city": "Pune"}) == "Pune"
    assert oe.address_place({"locality": "Bandra West", "city": "Mumbai"}) == "Bandra West"
    assert oe.address_place({}) is None


def test_dashboard_orders_use_the_address_city_for_an_unknown_neighbourhood(monkeypatch):
    import order_engine as oe

    class _Rpc:
        def __init__(self, rows): self.rows = rows
        def execute(self): return type("R", (), {"data": self.rows})()

    rows = [{"id": 1, "order_no": "DEL/26/12/0001", "status": "approved", "total_amount": 10, "created_at": "2026-12-28T00:00:00+00:00",
             "place": "Connaught Place", "addr_city": "Delhi"},
            {"id": 2, "order_no": "ROI/26/12/0001", "status": "approved", "total_amount": 10, "created_at": "2026-12-28T00:00:00+00:00",
             "place": "C Scheme", "addr_city": "Jaipur"},
            {"id": 3, "order_no": "DEL/26/12/0002", "status": "approved", "total_amount": 10, "created_at": "2026-12-28T00:00:00+00:00",
             "place": "Kondapur"}]
    fake = type("S", (), {"rpc": lambda self, name, args: _Rpc(rows)})()
    monkeypatch.setattr(oe, "_sb", lambda: fake)
    cities = {o["id"]: o["city"] for o in oe.list_dashboard_orders(1, "admin")}
    assert cities == {1: "Delhi", 2: "Jaipur", 3: "Hyderabad"}
