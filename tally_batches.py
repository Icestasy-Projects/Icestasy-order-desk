"""Daily Tally export batches.

Each billable order goes into exactly one batch, so a daily file never repeats an order (a repeat would put a second
voucher into Tally). Only orders created on or after the start date (`tally_export_since` in company_settings) are
exported, so old or test orders that are already in Tally are never swept in. The generated files are stored, so a
download is always the file that was made. An order changed after it was exported is listed, never re-exported by itself.
"""
import io
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta, timezone

SINCE_KEY = "tally_export_since"
IST = timezone(timedelta(hours=5, minutes=30))
CHUNK = 500


def _sb():
    from order_engine import _sb as sb
    return sb()


def export_since():
    rows = (_sb().schema("sales").from_("company_settings").select("value").eq("key", SINCE_KEY).limit(1).execute().data or [])
    try:
        return date.fromisoformat(str(rows[0]["value"])[:10]) if rows else None
    except ValueError:
        return None


def set_export_since(d: date) -> None:
    _sb().schema("sales").from_("company_settings").upsert({"key": SINCE_KEY, "value": d.isoformat()}, on_conflict="key").execute()


def _ist_day(created_at: str):
    try:
        dt = datetime.fromisoformat(str(created_at).replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(IST).date()


def _exported_ids(sb, ids: list) -> set:
    done = set()
    for i in range(0, len(ids), CHUNK):
        for r in sb.schema("sales").from_("tally_export_orders").select("order_id").in_("order_id", ids[i:i + CHUNK]).execute().data or []:
            done.add(r["order_id"])
    return done


def pending_orders(since: date) -> list:
    """Billable orders created on or after `since` that are not in any batch yet (oldest first)."""
    from order_engine import list_dashboard_orders
    from order_status import BILLABLE
    sb = _sb()
    orders = [o for o in list_dashboard_orders(user_id=0, role="admin")
              if o.get("status") in BILLABLE and o.get("has_lines") and o.get("source") != "historical_import"
              and (_ist_day(o.get("created_at")) or date.min) >= since]
    done = _exported_ids(sb, [o["id"] for o in orders])
    return sorted((o for o in orders if o["id"] not in done), key=lambda o: (o["created_at"], o["id"]))


def _build_files(orders: list, stamp: str) -> list:
    from order_engine import fetch_report_order_lines, fetch_tally_party_details
    from tally_xml import build_tally_xml_files, tally_city
    ids = [o["id"] for o in orders]
    party = fetch_tally_party_details(ids)
    lines = fetch_report_order_lines(ids)
    prepared = [{**o, "city": tally_city(o, party.get(o["id"], {})), "lines": lines.get(o["id"], [])} for o in orders]
    return build_tally_xml_files(prepared, party, split_by_company=True, stamp=stamp)


def create_batch(created_by, trigger: str) -> dict:
    """Make one batch of every waiting order. Returns {ok, batch_id, order_count, voucher_count, by_file}, or ok False with why."""
    sb = _sb()
    since = export_since()
    if since is None:
        return {"ok": False, "error": "Set the export start date first, so older orders already in Tally are not sent again."}
    waiting = pending_orders(since)
    batch = sb.schema("sales").from_("tally_export_batches").insert(
        {"created_by": created_by, "trigger": trigger, "since": since.isoformat()}).execute().data[0]
    if not waiting:
        return {"ok": True, "batch_id": batch["id"], "order_count": 0, "voucher_count": 0, "by_file": []}
    claimed = []
    try:
        # One row per order, unique on the order: if another run claimed an order first, it is simply not ours.
        claim = [{"order_id": o["id"], "batch_id": batch["id"], "order_updated_at": None} for o in waiting]
        got = set()
        for i in range(0, len(claim), CHUNK):
            res = sb.schema("sales").from_("tally_export_orders").upsert(
                claim[i:i + CHUNK], on_conflict="order_id", ignore_duplicates=True).execute().data or []
            got |= {r["order_id"] for r in res}
        claimed = [o for o in waiting if o["id"] in got]
        files = _build_files(claimed, date.today().isoformat()) if claimed else []
        for name, data, n in files:
            sb.schema("sales").from_("tally_export_files").insert(
                {"batch_id": batch["id"], "filename": name, "voucher_count": n, "content": data.decode("utf-8")}).execute()
        vouchers = sum(n for _, _, n in files)
        sb.schema("sales").from_("tally_export_batches").update(
            {"order_count": len(claimed), "voucher_count": vouchers}).eq("id", batch["id"]).execute()
        _stamp_updated_at(sb, claimed)
        return {"ok": True, "batch_id": batch["id"], "order_count": len(claimed), "voucher_count": vouchers,
                "by_file": [{"file": name, "vouchers": n} for name, _, n in files]}
    except Exception as e:
        from gst_calc import UnsupportedGstRate
        sb.schema("sales").from_("tally_export_batches").delete().eq("id", batch["id"]).execute()  # cascades the claims
        if isinstance(e, UnsupportedGstRate):
            return {"ok": False, "error": f"Export blocked: {e} Fix the SKU's GST rate or contact accounts."}
        return {"ok": False, "error": "Could not make the Tally file"}


def _stamp_updated_at(sb, orders: list) -> None:
    """Remember each order's last-changed time at export, to spot later edits."""
    ids = [o["id"] for o in orders]
    stamps = {}
    for i in range(0, len(ids), CHUNK):
        for r in sb.schema("sales").from_("orders").select("id, updated_at").in_("id", ids[i:i + CHUNK]).execute().data or []:
            stamps[r["id"]] = r.get("updated_at")
    for oid, ts in stamps.items():
        if ts:
            sb.schema("sales").from_("tally_export_orders").update({"order_updated_at": ts}).eq("order_id", oid).execute()


def changed_after_export(limit_days: int = 45) -> list:
    """Order numbers edited after they went into a batch (recent batches only)."""
    sb = _sb()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=limit_days)).isoformat()
    batches = sb.schema("sales").from_("tally_export_batches").select("id").gte("created_at", cutoff).execute().data or []
    ids = [b["id"] for b in batches]
    rows = []
    for i in range(0, len(ids), CHUNK):
        rows += sb.schema("sales").from_("tally_export_orders").select("order_id, order_updated_at").in_("batch_id", ids[i:i + CHUNK]).execute().data or []
    stamped = {r["order_id"]: r["order_updated_at"] for r in rows if r.get("order_updated_at")}
    out = []
    oids = list(stamped)
    for i in range(0, len(oids), CHUNK):
        for o in sb.schema("sales").from_("orders").select("id, order_no, updated_at").in_("id", oids[i:i + CHUNK]).execute().data or []:
            if o.get("updated_at") and str(o["updated_at"]) > str(stamped[o["id"]]):
                out.append(o["order_no"])
    return sorted(out)


def overview() -> dict:
    sb = _sb()
    since = export_since()
    waiting = pending_orders(since) if since else []
    from tally_xml import tally_city
    from order_engine import fetch_tally_party_details
    party = fetch_tally_party_details([o["id"] for o in waiting]) if waiting else {}
    by_city = Counter(tally_city(o, party.get(o["id"], {})) for o in waiting)
    batches = (sb.schema("sales").from_("tally_export_batches")
               .select("id, created_at, trigger, order_count, voucher_count, mail_status")
               .order("created_at", desc=True).limit(15).execute().data or [])
    return {"ok": True, "since": since.isoformat() if since else None, "waiting": len(waiting),
            "waiting_by_city": dict(by_city), "changed_after_export": changed_after_export(), "batches": batches}


def batch_download(batch_id: int):
    """(filename, bytes, mimetype) for a batch: the one XML, or a zip of several. None when it has no files."""
    files = (_sb().schema("sales").from_("tally_export_files").select("filename, content").eq("batch_id", batch_id)
             .order("id").execute().data or [])
    if not files:
        return None
    if len(files) == 1:
        return files[0]["filename"], files[0]["content"].encode("utf-8"), "application/xml"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.writestr(f["filename"], f["content"])
    return f"icestasy-tally-batch-{batch_id}.zip", buf.getvalue(), "application/zip"


def notice_text(result: dict, base_url: str, changed: list) -> tuple:
    """(subject, body) for the daily mail. Counts and a link only."""
    n = result.get("order_count", 0)
    if not result.get("ok"):
        return "Icestasy Tally export: needs attention", f"The daily Tally export did not run: {result.get('error', 'unknown problem')}\n"
    lines = [f"{n} order{'s' if n != 1 else ''} ready for Tally." if n else "No new orders for Tally today."]
    for f in result.get("by_file", []):
        lines.append(f"  {f['file']}: {f['vouchers']} voucher{'s' if f['vouchers'] != 1 else ''}")
    if changed:
        lines.append(f"\n{len(changed)} order(s) were changed after they were sent to Tally, check them by hand: " + ", ".join(changed[:15]))
    if n and base_url:
        lines.append(f"\nSign in to download the file: {base_url.rstrip('/')}/orders (Orders > Tally invoices).")
    return (f"Icestasy Tally export: {n} order{'s' if n != 1 else ''}" if n else "Icestasy Tally export: nothing new today"), "\n".join(lines) + "\n"
