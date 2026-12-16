"""Exact GST arithmetic for the Tally export.

All money is Decimal and rounds half-up (the way Tally and GST invoices round),
never Python's float round(), which rounds half to even and drifts by a paisa.

Tax is computed once per rate bucket (sum of taxable values at that rate), then
spread back onto the lines so the per-line columns foot exactly to the bucket.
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

    buckets: dict = {}
    for it in items:
        buckets.setdefault(it["rate"], []).append(it)

    out = [None] * len(items)
    tot_taxable = tot_cgst = tot_sgst = tot_igst = Decimal("0")

    for rate, members in buckets.items():
        bucket_taxable = sum((m["taxable"] for m in members), Decimal("0"))
        if interstate:
            bucket_igst = q2(bucket_taxable * rate / 100)
            bucket_cgst = bucket_sgst = Decimal("0")
        else:
            half = rate / 2
            bucket_cgst = bucket_sgst = q2(bucket_taxable * half / 100)
            bucket_igst = Decimal("0")

        # Spread the bucket tax over its lines; the last line absorbs the residue.
        left_cgst, left_sgst, left_igst = bucket_cgst, bucket_sgst, bucket_igst
        for pos, m in enumerate(members):
            last = pos == len(members) - 1
            if interstate:
                igst = left_igst if last else q2(m["taxable"] * rate / 100)
                cgst = sgst = Decimal("0")
                left_igst -= igst
            else:
                half = rate / 2
                cgst = left_cgst if last else q2(m["taxable"] * half / 100)
                sgst = left_sgst if last else q2(m["taxable"] * half / 100)
                igst = Decimal("0")
                left_cgst -= cgst
                left_sgst -= sgst
            out[m["idx"]] = {"taxable": m["taxable"], "rate": rate,
                             "cgst": cgst, "sgst": sgst, "igst": igst}

        tot_taxable += bucket_taxable
        tot_cgst += bucket_cgst
        tot_sgst += bucket_sgst
        tot_igst += bucket_igst

    raw_total = tot_taxable + tot_cgst + tot_sgst + tot_igst
    grand_total = q0(raw_total)
    return {
        "lines": out,
        "taxable": tot_taxable, "cgst": tot_cgst, "sgst": tot_sgst, "igst": tot_igst,
        "raw_total": raw_total, "grand_total": grand_total,
        "round_off": grand_total - raw_total,
    }
