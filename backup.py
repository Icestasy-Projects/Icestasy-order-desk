"""Admin data backup: one zip with a JSON file per table of the `sales` schema.

Why: the database plan has no automatic backups, so an admin can take a copy by hand (Activity page,
"Download backup"). It is a plain copy of the rows, exactly as stored (types kept), so a person with database
access can load them back. It is read only: this module never writes to the live tables.

The zip holds `manifest.json` (when, how many rows per table) and `<table>.json` for each table. Staff
details and the company bank details are inside, so the file is confidential.

The table list is explicit on purpose. A table not listed here is not backed up; tests/test_backup.py fails
when a migration adds a table that is neither listed nor deliberately excluded.
"""
import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

PAGE_SIZE = 1000          # PostgREST returns at most this many rows per request
MAX_ZIP_BYTES = 4_000_000  # Vercel refuses a function response over 4.5 MB; stay under it
WORKERS = 6

# table -> columns that make its rows unique (used to page in a stable order)
BACKUP_TABLES = {
    # orders and what hangs off them
    "orders": ("id",), "order_lines": ("id",), "order_links": ("id",), "order_status_history": ("id",),
    "order_collateral": ("id",), "order_sequences": ("city_code", "fy"), "applied_discounts": ("id",),
    "sample_orders": ("id",), "sample_order_lines": ("id",), "sample_outcomes": ("id",),
    "stock_requests": ("id",), "stock_request_lines": ("id",),
    # money and Tally
    "receipts": ("id",), "payments": ("id",), "credit_notes": ("id",), "credit_note_orders": ("cn_id", "order_id"),
    "credit_note_counters": ("fy",), "tally_vouchers": ("id",), "tally_export_batches": ("id",),
    "tally_export_files": ("id",), "tally_export_orders": ("order_id",), "tally_receipt_review": ("id",),
    # clients, team and set-up
    "clients": ("id",), "addresses": ("id",), "client_requests": ("id",), "users": ("id",),
    "skus": ("id",), "sku_prices": ("id",), "flavours": ("id",), "pack_formats": ("id",),
    "discount_rules": ("id",), "scheme_rules": ("id",), "company_settings": ("key",),
    # typed and saved figures behind the MIS report (the daily outstandings grow with every Pending Bills upload)
    "mis_outstanding_daily": ("day",), "mis_pkg_misc": ("month",), "mis_inputs": ("key",), "mis_client_lists": ("id",), "mis_party_units": ("party_key",),
}

# Smaller downloads, used when everything in one file would be too big for one response.
PARTS = {
    "orders": ["orders", "order_lines", "order_links", "order_status_history", "order_collateral", "order_sequences",
               "applied_discounts", "sample_orders", "sample_order_lines", "sample_outcomes", "stock_requests",
               "stock_request_lines"],
    "money": ["receipts", "payments", "credit_notes", "credit_note_orders", "credit_note_counters", "tally_vouchers",
              "tally_export_batches", "tally_export_files", "tally_export_orders", "tally_receipt_review"],
    "setup": ["clients", "addresses", "client_requests", "users", "skus", "sku_prices", "flavours", "pack_formats",
              "discount_rules", "scheme_rules", "company_settings", "mis_outstanding_daily", "mis_pkg_misc", "mis_inputs",
              "mis_client_lists", "mis_party_units"],
}

# Tables in `sales` that are deliberately not in the backup: one-off safety copies made during old clean-ups,
# and the derived view. (Patterns are matched against the table name.)
EXCLUDED_TABLES = {"v_order_invoice_totals", "tally_agent_status", "history_invoices", "history_lines", "pending_bills"}  # pending bills are re-uploaded from Tally, and a view, a live status line, and past sales imported from the old workbook (the workbook is the source)
EXCLUDED_SUFFIX_MARKERS = ("_deleted_", "_backup_", "_before_", "_cleared_", "_twins_deleted_")


class BackupTooBig(Exception):
    """The zip would not fit in one response; the caller should ask for the parts one at a time."""


def tables_for(part: str) -> list:
    if part in (None, "", "all"):
        return list(BACKUP_TABLES)
    if part not in PARTS:
        raise ValueError("Unknown part")
    return list(PARTS[part])


def _fetch_table(sb, table: str) -> list:
    keys = BACKUP_TABLES[table]
    rows, start = [], 0
    while True:
        q = sb.schema("sales").from_(table).select("*")
        for k in keys:
            q = q.order(k)
        batch = q.range(start, start + PAGE_SIZE - 1).execute().data or []
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            return rows
        start += PAGE_SIZE


def build_backup(sb, part: str = "all", now: datetime | None = None) -> tuple:
    """(zip bytes, manifest). Raises BackupTooBig if the zip passes MAX_ZIP_BYTES, and lets a database
    error through: a backup that quietly misses a table is worse than none."""
    names = tables_for(part)
    now = now or datetime.now(timezone.utc)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        fetched = list(pool.map(lambda t: _fetch_table(sb, t), names))
    counts = {t: len(r) for t, r in zip(names, fetched)}
    manifest = {
        "app": "icestasy-order-desk", "schema": "sales", "part": part or "all",
        "taken_at": now.isoformat(timespec="seconds"),
        "tables": counts, "total_rows": sum(counts.values()),
        "note": "Plain copy of the rows as stored. Contains staff details and company bank details: keep it private.",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        for t, rows in zip(names, fetched):
            z.writestr(f"{t}.json", json.dumps(rows, ensure_ascii=False, default=str, separators=(",", ":")))
    data = buf.getvalue()
    if len(data) > MAX_ZIP_BYTES:
        raise BackupTooBig(f"{len(data)} bytes")
    manifest["bytes"] = len(data)
    return data, manifest


def file_name(part: str, now: datetime | None = None) -> str:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=5, minutes=30)))
    suffix = "" if part in (None, "", "all") else f"-{part}"
    return f"icestasy-backup-{now:%Y-%m-%d-%H%M}{suffix}.zip"


def last_backup() -> dict | None:
    """The latest backup download from the audit log: {at, who, part}, or None if there never was one."""
    from order_engine import _sb
    sb = _sb()
    rows = (sb.schema("public").table("audit_log").select("at, actor_auth_id, detail")
            .eq("action", "backup_downloaded").order("at", desc=True).limit(1).execute().data or [])
    if not rows:
        return None
    r = rows[0]
    who = ""
    if r.get("actor_auth_id"):
        u = (sb.schema("sales").from_("users").select("full_name").eq("auth_user_id", r["actor_auth_id"]).limit(1).execute().data or [])
        who = u[0]["full_name"] if u else ""
    return {"at": r["at"], "who": who, "part": (r.get("detail") or {}).get("part", "all")}
