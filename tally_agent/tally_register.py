"""Read vouchers out of a TallyPrime XML export (Day Book / voucher register). Standard library only, so the same
file runs inside the small agent on the Tally machine and inside Order Desk for an uploaded export."""
import re
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation

# Characters XML forbids (Tally writes some of them as numeric references, e.g. &#4;).
_BAD_REF = re.compile(r"&#(x[0-9a-fA-F]+|\d+);")


def _strip_bad_refs(text: str) -> str:
    def fix(m):
        raw = m.group(1)
        code = int(raw[1:], 16) if raw[0] == "x" else int(raw)
        return "" if code < 32 and code not in (9, 10, 13) else m.group(0)
    return _BAD_REF.sub(fix, text)


def _text(el, *tags):
    for tag in tags:
        found = el.find(tag)
        if found is not None and (found.text or "").strip():
            return re.sub(r"\s+", " ", found.text).strip()
    return ""


def _amount(text):
    """Tally writes a debit as a negative number; money here is always a positive amount."""
    cleaned = re.sub(r"[^0-9.\-]", "", text or "")
    try:
        return abs(Decimal(cleaned)).quantize(Decimal("0.01")) if cleaned not in ("", "-", ".") else None
    except InvalidOperation:
        return None


def _voucher_amount(v, party):
    entries = v.findall("LEDGERENTRIES.LIST") + v.findall("ALLLEDGERENTRIES.LIST")
    for e in entries:
        if (e.findtext("ISPARTYLEDGER") or "").strip().lower() == "yes":
            amt = _amount(e.findtext("AMOUNT"))
            if amt is not None:
                return amt
    for e in entries:
        if party and (e.findtext("LEDGERNAME") or "").strip() == party:
            amt = _amount(e.findtext("AMOUNT"))
            if amt is not None:
                return amt
    return None


def parse_register_xml(data) -> list:
    """[{voucher_type, voucher_no, date (YYYY-MM-DD), party, amount (Decimal or None), narration, guid, cancelled}]"""
    text = data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data)
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():  # a Tally export has neither; refuse entity tricks
        raise ValueError("Not a Tally voucher export")
    root = ET.fromstring(_strip_bad_refs(text).encode("utf-8"))
    rows = []
    for v in root.iter("VOUCHER"):
        no = _text(v, "VOUCHERNUMBER")
        raw_date = _text(v, "DATE")
        if not no or not re.fullmatch(r"\d{8}", raw_date):
            continue
        party = _text(v, "PARTYLEDGERNAME", "PARTYNAME")
        rows.append({
            "voucher_type": _text(v, "VOUCHERTYPENAME") or (v.get("VCHTYPE") or "").strip(),
            "voucher_no": no,
            "date": f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}",
            "party": party,
            "amount": _voucher_amount(v, party),
            "narration": _text(v, "NARRATION"),
            "guid": _text(v, "GUID"),
            "cancelled": (_text(v, "ISCANCELLED") or "").lower() == "yes",
        })
    return rows
