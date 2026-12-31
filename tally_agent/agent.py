"""Icestasy Tally agent: reads vouchers from TallyPrime on this machine and sends them to Order Desk. Sales vouchers are
matched to their order by the order number in the voucher narration; Receipt vouchers become client payments.

Needs Python 3.9+ and nothing else installed. Tally must be open with the company loaded and its XML server on
(F1 Help > Settings > Connectivity > Client/Server configuration: TallyPrime acts as Server, port 9000).
It only reads from Tally. It sends vouchers whose narration starts with "Order Desk" and Receipt vouchers (use
--no-receipts to skip those), over HTTPS, outbound.

  set TALLY_API_KEY=...            (the same key Order Desk holds as TALLY_API_KEY)
  python agent.py --url https://<order desk address> --companies "Company A;Company B" --days 35

Run it from Windows Task Scheduler every 15 minutes. --dry-run shows what would be sent; --save-raw keeps Tally's raw answer.
After every run it also tells Order Desk it is alive and which companies it could read (POST /api/tally/heartbeat), so the
Tally panel can show "last heard from 4 minutes ago" and turn amber or red when it goes quiet. --no-heartbeat skips that.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tally_register import parse_register_xml  # noqa: E402

PREFIX = "order desk"
VERSION = "1.1"


def day_book_request(company: str, start: date, end: date) -> bytes:
    return (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Data</TYPE>"
        "<ID>Day Book</ID></HEADER><BODY><DESC><STATICVARIABLES>"
        f"<SVCURRENTCOMPANY>{escape(company)}</SVCURRENTCOMPANY>"
        "<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"
        f"<SVFROMDATE>{start:%Y%m%d}</SVFROMDATE><SVTODATE>{end:%Y%m%d}</SVTODATE>"
        "<EXPLODEFLAG>Yes</EXPLODEFLAG>"
        "</STATICVARIABLES></DESC></BODY></ENVELOPE>"
    ).encode("utf-8")


def ask_tally(url: str, body: bytes) -> bytes:
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "text/xml; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def send(url: str, key: str, company: str, rows: list, path: str = "/api/tally/vouchers", field: str = "vouchers"):
    payload = json.dumps({"company": company, field: rows}).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + path, data=payload,
                                 headers={"Content-Type": "application/json", "X-API-Key": key})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _mark_failed(report: list, company: str, message: str):
    """Record that this company could not be read (replacing a success entry added before a later step failed)."""
    report[:] = [r for r in report if r["name"] != company]
    report.append({"name": company, "ok": False, "error": message[:150], "vouchers": None, "receipts": None})


def heartbeat(url: str, key: str, report: list):
    """Tell Order Desk the agent ran and which companies it could read. Never stops the run if this fails."""
    payload = json.dumps({"version": VERSION, "companies": report}).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + "/api/tally/heartbeat", data=payload,
                                 headers={"Content-Type": "application/json", "X-API-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except Exception as e:
        print(f"Could not send the heartbeat ({type(e).__name__}: {e})", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True, help="Order Desk address, e.g. https://example.com")
    ap.add_argument("--companies", required=True, help="Tally company names exactly as in Tally, separated by ;")
    ap.add_argument("--tally", default="http://localhost:9000", help="Tally's XML server (default http://localhost:9000)")
    ap.add_argument("--days", type=int, default=35, help="how many days back to read (default 35)")
    ap.add_argument("--no-receipts", action="store_true", help="do not send Receipt vouchers (client payments)")
    ap.add_argument("--dry-run", action="store_true", help="read from Tally and show the count, send nothing")
    ap.add_argument("--no-heartbeat", action="store_true", help="do not report to Order Desk that the agent is alive")
    ap.add_argument("--save-raw", metavar="FILE", help="write Tally's raw answer for the first company to this file")
    args = ap.parse_args()
    key = os.environ.get("TALLY_API_KEY", "")
    if not key and not args.dry_run:
        sys.exit("Set TALLY_API_KEY first.")
    end = date.today()
    start = end - timedelta(days=args.days)
    failed = False
    report = []  # one entry per company for the heartbeat: name, ok, short error, counts
    for i, company in enumerate(c.strip() for c in args.companies.split(";") if c.strip()):
        try:
            raw = ask_tally(args.tally, day_book_request(company, start, end))
            if args.save_raw and i == 0:
                with open(args.save_raw, "wb") as f:
                    f.write(raw)
            everything = parse_register_xml(raw)
            rows = [r for r in everything if r["narration"].lower().startswith(PREFIX)]
            receipts = [] if args.no_receipts else [r for r in everything if r["voucher_type"].lower().startswith("receipt")]
            print(f"{company}: {len(rows)} Order Desk vouchers, {len(receipts)} receipts, {start} to {end}")
            entry = {"name": company, "ok": True, "error": None, "vouchers": len(rows), "receipts": len(receipts)}
            report.append(entry)
            if args.dry_run:
                continue
            for items, path, field in ((rows, "/api/tally/vouchers", "vouchers"), (receipts, "/api/tally/receipts", "receipts")):
                payload = [{**r, "amount": str(r["amount"]) if r["amount"] is not None else None} for r in items]
                for j in range(0, len(payload), 200):
                    result = send(args.url, key, company, payload[j:j + 200], path, field)
                    print(f"  sent {field}:", json.dumps(result.get("summary", result)))
        except (urllib.error.URLError, OSError) as e:
            failed = True
            _mark_failed(report, company, f"Could not reach Tally or Order Desk ({e})")
            print(f"{company}: could not reach Tally or Order Desk ({e})", file=sys.stderr)
        except Exception as e:  # keep going with the other companies
            failed = True
            _mark_failed(report, company, f"{type(e).__name__}: {e}")
            print(f"{company}: failed ({type(e).__name__}: {e})", file=sys.stderr)
    if key and not args.dry_run and not args.no_heartbeat:
        heartbeat(args.url, key, report)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
