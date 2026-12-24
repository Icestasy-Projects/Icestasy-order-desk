"""Exact GST arithmetic for the Tally export.

All money is Decimal and rounds half-up (the way Tally and GST invoices round),
never Python's float round(), which rounds half to even and drifts by a paisa.

Tax is rounded per line (half-up) and the lines are added up, which is how Tally does it,
so the order total here matches the Tally invoice.
"""
from decimal import ROUND_HALF_UP, Decimal

PAISE = Decimal("0.01")
RUPEE = Decimal("1")
# The Tally voucher layout (ledger "Sales Gst Local - 5%", columns "CGST 2.5% - Sale")
# is built for 5% GST only. Anything else must be refused, not silently mis-booked.
SUPPORTED_GST_RATES = (Decimal("5"),)


def D(value) -> Decimal:
    """Convert a DB/JSON number to Decimal without float noise (0.1 -> Decimal('0.1'))."""
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def q2(value: Decimal) -> Decimal:
    return value.quantize(PAISE, rounding=ROUND_HALF_UP)


def q0(value: Decimal) -> Decimal:
    return value.quantize(RUPEE, rounding=ROUND_HALF_UP)


class UnsupportedGstRate(ValueError):
    pass


def compute_order_tax(lines: list, interstate: bool) -> dict:
    """Return per-line tax plus order totals.

    `lines` items need `line_total` (taxable value) and optional `gst_rate` (default 5).
    Result:
      {"lines": [{"taxable", "rate", "cgst", "sgst", "igst"}, ...],   # same order as input
       "taxable", "cgst", "sgst", "igst", "raw_total", "grand_total", "round_off"}
    Raises UnsupportedGstRate for any rate other than 5%.
    """
    items = []
    for idx, ln in enumerate(lines):
        rate = D(ln.get("gst_rate") if ln.get("gst_rate") is not None else 5)
        if rate not in SUPPORTED_GST_RATES:
            raise UnsupportedGstRate(
                f"GST rate {rate}% is not supported by the Tally export (only 5%)."
            )
        items.append({"idx": idx, "rate": rate, "taxable": q2(D(ln.get("line_total")))})

    # Tax is rounded on each line, then added up: this is how Tally computes it, so the
    # voucher total here equals the Tally invoice to the rupee (checked on invoice HYD12/26-27/0409:
    # 4,197 + 2,299 -> CGST 104.93 + 57.48 = 162.41, not 162.40 on the 6,496 total).
    out = [None] * len(items)
    tot_taxable = tot_cgst = tot_sgst = tot_igst = Decimal("0")
    for it in items:
        rate, taxable = it["rate"], it["taxable"]
        if interstate:
            igst = q2(taxable * rate / 100)
            cgst = sgst = Decimal("0")
        else:
            half = rate / 2
            cgst = sgst = q2(taxable * half / 100)
            igst = Decimal("0")
        out[it["idx"]] = {"taxable": taxable, "rate": rate, "cgst": cgst, "sgst": sgst, "igst": igst}
        tot_taxable += taxable
        tot_cgst += cgst
        tot_sgst += sgst
        tot_igst += igst

    raw_total = tot_taxable + tot_cgst + tot_sgst + tot_igst
    grand_total = q0(raw_total)
    return {
        "lines": out,
        "taxable": tot_taxable, "cgst": tot_cgst, "sgst": tot_sgst, "igst": tot_igst,
        "raw_total": raw_total, "grand_total": grand_total,
        "round_off": grand_total - raw_total,
    }
