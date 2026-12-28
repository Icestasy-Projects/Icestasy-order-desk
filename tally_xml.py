"""Tally XML import file for sales vouchers (first version, to be proven in a Tally test company).

One <VOUCHER> per order, in the layout Tally's "Import > Vouchers" reads: the billing party and the
consignee are separate fields, every line names its godown, and the CGST / SGST / round-off amounts are
the ones from gst_calc (Tally posts our values). Tax is rounded per line, as Tally does, so it raises no
"tax amount does not match" warning; only the final total is rounded to the rupee.

The file carries no company name: open the right Tally company first, then import. With "all cities" there is
one file per company, named after it.

Names below (ledgers, godowns, unit) must match Tally's masters exactly, spaces included. They are kept in one
place so a mismatch found in the test import is a one-line fix. The tag names are my reading of Tally's voucher
layout and have not been checked against a real export from your Tally yet (XML export gives empty files there).
"""
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from decimal import Decimal

from gst_calc import D, compute_order_tax, q2
from order_engine import city_for_place, is_interstate_supply
from order_status import BILLABLE
from reports import (COMPANY_ORDER, TALLY_GODOWN, TALLY_VOUCHER_TYPE, _COMPANY_BY_CITY, _format_date,
                     _report_city, _report_company, tally_item_name)

# Ledger and master names as spelled in Tally (copied from a real invoice; check the double spaces).
SALES_LEDGER = "Sales Gst  Local - 5%"
CGST_LEDGER = "CGST - Sale 5%"
SGST_LEDGER = "SGST -  Sale 5%"
IGST_LEDGER = "IGST - Sale 5%"          # not seen in a real voucher yet: confirm the spelling
ROUND_OFF_LEDGER = "Rounding Off"
# True puts the consignee's name in the "Consignee (Ship to)" field. Tested in Tally: it shows there as a party name and
# creates no ledger. False keeps the buyer's ledger in that field and sends the consignee only as mailing name and address.
CONSIGNEE_AS_LEDGER = True
UNIT = "Nos"
BATCH = "00"                            # the batch all live stock sits in; "Primary Batch" is a different, empty one
DEFAULT_GODOWN = "Main Location"        # Tally's own default godown, present in every company

# Godown per city. Mumbai and Pune follow the existing sheet; the other companies use Tally's default.
XML_GODOWN = {"Mumbai": TALLY_GODOWN.get("Mumbai", DEFAULT_GODOWN), "Pune": TALLY_GODOWN.get("Pune", DEFAULT_GODOWN)}

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|_x000D_")


def _clean(value) -> str:
    """Text safe for the file: no control characters, one line, trimmed."""
    return re.sub(r"\s+", " ", _CONTROL.sub(" ", str(value or ""))).strip()


def _amt(value: Decimal) -> str:
    return f"{q2(D(value)):.2f}"


def _tally_date(created_at: str) -> str:
    """20261224 from the order's creation moment, in IST like the rest of the app."""
    d, m, y = _format_date(created_at).split("-")
    return f"{y}{m}{d}"


def _add(parent, tag, text=None, **attrs):
    el = ET.SubElement(parent, tag, attrs)
    if text is not None:
        el.text = text
    return el


def _address_lines(addr: dict) -> list:
    lines = [_clean(addr.get("line1")), _clean(addr.get("line2"))]
    place = ", ".join(p for p in (_clean(addr.get("locality") or addr.get("city")), _clean(addr.get("pincode"))) if p)
    return [x for x in lines + [place] if x]


def _address_list(parent, tag, item_tag, addr: dict):
    lst = _add(parent, tag, TYPE="String")
    for line in _address_lines(addr):
        _add(lst, item_tag, line)


ROI = "Rest of India"


def tally_city(order: dict, party: dict) -> str:
    """The city that decides the Tally company, the voucher type and the godown: one of the cities Tally has a
    company for (Mumbai, Pune, Bengaluru/Bangalore, Hyderabad, Delhi), else "Rest of India". An order's own "city"
    can be a neighbourhood name (an address locality such as "Connaught Place") that is not a city at all, so a
    value Tally does not know is never used as it is: the address's real city column is tried next."""
    ship, bill = (party or {}).get("ship") or {}, (party or {}).get("bill") or {}
    tried = [order.get("city"), city_for_place(ship.get("city")) if ship.get("city") else None,
             city_for_place(ship.get("locality")) if ship.get("locality") else None,
             city_for_place(bill.get("city")) if bill.get("city") else None]
    for cand in tried:
        if cand:
            city = _report_city({"city": cand})
            if city in _COMPANY_BY_CITY:
                return city
    return ROI


def _with_tally_city(orders: list, party_by_order: dict) -> list:
    """Copies of the orders whose "city" is a city Tally has a company for (see tally_city)."""
    return [{**o, "city": tally_city(o, party_by_order.get(o.get("id"), {}))} for o in orders]


def _voucher(msg, order: dict, party: dict, interstate: bool):
    lines = order.get("lines") or []
    tax = compute_order_tax(lines, interstate)
    city = tally_city(order, party)
    vtype = TALLY_VOUCHER_TYPE.get(city, f"Icecream Sale - {city}")
    godown = XML_GODOWN.get(city, DEFAULT_GODOWN)
    date = _tally_date(order.get("created_at", ""))

    buyer = party.get("party_name") or _clean(order.get("client_name"))
    ship, bill = party.get("ship") or {}, party.get("bill") or {}
    consignee = party.get("consignee_name") or buyer
    ship_state = _clean(ship.get("state"))
    buyer_gstin = party.get("party_gstin") or ""
    # A different consignee does not inherit the buyer's GSTIN: only the ship-to address's own GSTIN is used.
    consignee_gstin = _clean(ship.get("gstin")) or (buyer_gstin if consignee == buyer else "")

    v = _add(msg, "VOUCHER", VCHTYPE=vtype, ACTION="Create", OBJVIEW="Invoice Voucher View")
    _add(v, "DATE", date)
    _add(v, "EFFECTIVEDATE", date)
    _add(v, "VOUCHERTYPENAME", vtype)
    _add(v, "PERSISTEDVIEW", "Invoice Voucher View")
    _add(v, "ISINVOICE", "Yes")
    _add(v, "NARRATION", f"Order Desk {party.get('order_no') or order.get('order_no') or ''} (id {order.get('id')})".strip())
    # Bill-to party: the ledger, its mailing name, GSTIN, state and address.
    _add(v, "PARTYLEDGERNAME", buyer)
    _add(v, "PARTYNAME", buyer)
    _add(v, "BASICBASEPARTYNAME", buyer)
    _add(v, "PARTYMAILINGNAME", buyer)
    if buyer_gstin:
        _add(v, "PARTYGSTIN", buyer_gstin)
    _add(v, "PLACEOFSUPPLY", ship_state)
    _add(v, "STATENAME", _clean(bill.get("state")) or ship_state)
    _add(v, "COUNTRYOFRESIDENCE", "India")
    _address_list(v, "ADDRESS.LIST", "ADDRESS", bill)
    # Consignee (ship-to). In Tally's voucher XML the Consignee Details screen is filled from BASICBUYERNAME and
    # BASICBUYERADDRESS.LIST (so these carry the ship-to, not the bill-to), plus the CONSIGNEE* fields.
    # BASICBUYERNAME is what Tally lists as "Consignee (Ship to)". A name that is not a ledger is kept on the voucher
    # as a party name only: the test import created no ledger (checked in Tally), same as typing it by hand.
    _add(v, "BASICBUYERNAME", consignee if CONSIGNEE_AS_LEDGER else buyer)
    _add(v, "CONSIGNEEMAILINGNAME", consignee)
    _add(v, "CONSIGNEESTATENAME", ship_state)
    _add(v, "CONSIGNEECOUNTRYNAME", "India")
    if consignee_gstin:
        _add(v, "CONSIGNEEGSTIN", consignee_gstin)
    if _clean(ship.get("pincode")):
        _add(v, "CONSIGNEEPINCODE", _clean(ship.get("pincode")))
    _address_list(v, "BASICBUYERADDRESS.LIST", "BASICBUYERADDRESS", ship)

    # Party owes the grand total (debit, negative); sales, tax and round-off are credits.
    pe = _add(v, "LEDGERENTRIES.LIST")
    _add(pe, "LEDGERNAME", buyer)
    _add(pe, "ISDEEMEDPOSITIVE", "Yes")
    _add(pe, "ISPARTYLEDGER", "Yes")
    _add(pe, "AMOUNT", "-" + _amt(tax["grand_total"]))

    for name, amount in ((CGST_LEDGER, tax["cgst"]), (SGST_LEDGER, tax["sgst"]), (IGST_LEDGER, tax["igst"])):
        if amount:
            le = _add(v, "LEDGERENTRIES.LIST")
            _add(le, "LEDGERNAME", name)
            _add(le, "ISDEEMEDPOSITIVE", "No")
            _add(le, "AMOUNT", _amt(amount))
    if tax["round_off"]:
        le = _add(v, "LEDGERENTRIES.LIST")
        _add(le, "LEDGERNAME", ROUND_OFF_LEDGER)
        _add(le, "ISDEEMEDPOSITIVE", "No")
        _add(le, "AMOUNT", _amt(tax["round_off"]))   # + when rounded up, - when rounded down

    for ln, lt in zip(lines, tax["lines"]):
        qty = D(ln.get("quantity"))
        qty_txt = f"{qty.normalize():f} {UNIT}"
        inv = _add(v, "ALLINVENTORYENTRIES.LIST")
        _add(inv, "STOCKITEMNAME", tally_item_name(ln))
        _add(inv, "ISDEEMEDPOSITIVE", "No")
        _add(inv, "RATE", f"{_amt(ln.get('unit_price'))}/{UNIT}")
        _add(inv, "AMOUNT", _amt(lt["taxable"]))
        _add(inv, "ACTUALQTY", f" {qty_txt}")
        _add(inv, "BILLEDQTY", f" {qty_txt}")
        ba = _add(inv, "BATCHALLOCATIONS.LIST")
        _add(ba, "GODOWNNAME", godown)
        _add(ba, "BATCHNAME", BATCH)
        _add(ba, "AMOUNT", _amt(lt["taxable"]))
        _add(ba, "ACTUALQTY", f" {qty_txt}")
        _add(ba, "BILLEDQTY", f" {qty_txt}")
        al = _add(inv, "ACCOUNTINGALLOCATIONS.LIST")
        _add(al, "LEDGERNAME", SALES_LEDGER)
        _add(al, "ISDEEMEDPOSITIVE", "No")
        _add(al, "AMOUNT", _amt(lt["taxable"]))


def build_tally_xml(orders: list, party_by_order: dict) -> tuple:
    """(file bytes, voucher count) for these orders, all for the same Tally company. Orders that are not
    billable, or have no lines, are left out. Raises UnsupportedGstRate for any rate other than 5%."""
    env = ET.Element("ENVELOPE")
    hdr = _add(env, "HEADER")
    _add(hdr, "TALLYREQUEST", "Import Data")
    body = _add(env, "BODY")
    imp = _add(body, "IMPORTDATA")
    desc = _add(imp, "REQUESTDESC")
    _add(desc, "REPORTNAME", "Vouchers")
    data = _add(imp, "REQUESTDATA")
    msg = _add(data, "TALLYMESSAGE")
    msg.set("xmlns:UDF", "TallyUDF")
    count = 0
    orders = _with_tally_city(orders, party_by_order)
    for o in sorted(orders, key=lambda x: (x.get("created_at", ""), x.get("id", 0))):
        if o.get("status") not in BILLABLE or not (o.get("lines") or []):
            continue
        party = party_by_order.get(o["id"], {})
        ship_state = _clean((party.get("ship") or {}).get("state")) or _clean(o.get("shipping_state"))
        _voucher(msg, o, party, is_interstate_supply(ship_state))
        count += 1
    ET.indent(env, space="  ")
    xml = ET.tostring(env, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + xml + "\n").encode("utf-8"), count


def build_tally_xml_files(orders: list, party_by_order: dict, split_by_company: bool, stamp: str) -> list:
    """[(filename, bytes, voucher_count)]: one file per Tally company, or one file when a single company was asked for."""
    groups = defaultdict(list)
    for o in _with_tally_city(orders, party_by_order):
        groups[_report_company(o) if split_by_company else ""].append(o)
    files = []
    for company in sorted(groups, key=lambda c: COMPANY_ORDER.index(c) if c in COMPANY_ORDER else 99):
        data, count = build_tally_xml(groups[company], party_by_order)
        if count:
            tag = f"-{company.replace(' ', '-')}" if company else ""
            files.append((f"icestasy-tally-vouchers{tag}-{stamp}.xml", data, count))
    return files
