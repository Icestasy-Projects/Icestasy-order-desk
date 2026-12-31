"""Turn the old sales workbook ("Combined" sheet plus the E_Fix client sheet) into the file the
Sales history import page accepts: one JSON array per line. Run it on your own computer; the output
holds real sales and must never be committed.

    python scripts/convert_dms_workbook.py "Combined Icestasy Sales DMS (2026).xlsx" sales_history.jsonl

Invoice line:  ["i", id, "YYYY-MM-DD", business_unit, invoice_no, billing_party, client, rep, billed_by, is_credit, qty, pre_gst, post_gst]
Item line:     ["l", invoice_id, flavour, pack, product, qty, amount_pre_gst]

The sheet has, per invoice, one total row (blank flavour) followed by its item rows. Older invoices
have items only; for those a total row is made from the items. Credit notes are in the same sheet
(Billed By starts with "Credit Note", amounts negative) and are flagged is_credit.
"""
import collections
import json
import re
import sys
from datetime import datetime

import openpyxl

PACKS = {"4 ltrs": "4L Bulk", "12 square": "12 Cups", "12 pack": "12 Cups"}
BU_FIX = {"Rest Of India": "Rest of India"}
SHEET, CLIENT_SHEET = "Combined (X)", "E_Fix"


def clean_bu(bu):
    for a, b in BU_FIX.items():
        if bu.startswith(a):
            return b + bu[len(a):]
    return bu


def split_flavour(text):
    m = re.match(r"(.*?)\s+-\s+(.*)$", text.strip())
    flavour, pack = (m.group(1), m.group(2)) if m else (text.strip(), "")
    return flavour, PACKS.get(pack.lower(), pack)


def num(v):
    return float(v) if isinstance(v, (int, float)) else 0.0


def read_reps(ws):
    reps = {}
    for r in ws.iter_rows(min_row=2, values_only=True):
        client, exe = (r[6] if len(r) > 6 else None), (r[8] if len(r) > 8 else None)
        if client and exe:
            reps[str(client).strip().lower()] = str(exe).strip()
    return reps


def convert(src, dst):
    wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
    reps = read_reps(wb[CLIENT_SHEET])
    groups = collections.OrderedDict()
    blank = 0
    for r in wb[SHEET].iter_rows(min_row=3, values_only=True):
        if not r[1] or not isinstance(r[2], datetime):
            blank += 1
            if blank > 500:
                break
            continue
        blank = 0
        key = (str(r[3] or ""), r[2].date().isoformat(), clean_bu(str(r[1]).strip()), str(r[11] or "").strip())
        g = groups.setdefault(key, {"head": [], "lines": [], "billing": r[4], "client": r[5]})
        (g["head"] if r[6] in ("", None) else g["lines"]).append(r)
    n_inv = n_lines = 0
    with open(dst, "w") as out:
        for key, g in sorted(groups.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            inv_no, day, bu, billed_by = key
            credit = billed_by.lower().startswith("credit note")
            if g["head"]:
                qty, pre, post = (sum(num(h[c]) for h in g["head"]) for c in (7, 8, 9))
            else:
                qty, pre = sum(num(x[7]) for x in g["lines"]), sum(num(x[8]) for x in g["lines"])
                post = pre
            n_inv += 1
            client = str(g["client"] or "").strip()
            out.write(json.dumps(["i", n_inv, day, bu, inv_no, str(g["billing"] or "").strip(), client,
                                  reps.get(client.lower()), billed_by, 1 if credit else 0,
                                  round(qty, 2), round(pre, 2), round(post, 2)], separators=(",", ":")) + "\n")
            for x in g["lines"]:
                flavour, pack = split_flavour(str(x[6]))
                out.write(json.dumps(["l", n_inv, flavour, pack, str(x[12] or "").strip(), round(num(x[7]), 2),
                                      round(num(x[8]), 2)], separators=(",", ":")) + "\n")
                n_lines += 1
    return n_inv, n_lines


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    inv, lines = convert(sys.argv[1], sys.argv[2])
    print(f"{inv} invoices, {lines} item lines written to {sys.argv[2]}")
