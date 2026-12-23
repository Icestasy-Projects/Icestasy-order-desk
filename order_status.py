"""Single source of truth for sales.orders.status.

Lifecycle (simplified):

    draft -> approved -> dispatched -> delivered
       \\-> hold (auto/manual, released back to draft)
    draft / hold -> cancelled        (a rejected order is a cancelled order)

Payment is NOT an order status. Whether an order is unpaid / partly paid / paid is derived
from the `payments` table (see order_engine payment summaries).

Old rows and some external importers (Excel / Google Form / sheet syncs) wrote other values.
Existing rows were rewritten to canonical values on 2026-12-23 (see
migrations/link_types_dispatch_fk_status_check.sql) and the table now has a check constraint
that allows only the six canonical values. LEGACY_TO_CANONICAL still says what each old value
means: reads use statuses_for() so nothing breaks, and the database trigger
sales.normalize_order_status() maps old values from importers on any new write and rejects
unknown ones.
Keep LEGACY_TO_CANONICAL in sync with migrations/add_order_status_normalizer.sql.
"""

DRAFT = "draft"
HOLD = "hold"
APPROVED = "approved"
DISPATCHED = "dispatched"
DELIVERED = "delivered"
CANCELLED = "cancelled"

CANONICAL = (DRAFT, HOLD, APPROVED, DISPATCHED, DELIVERED, CANCELLED)

LEGACY_TO_CANONICAL = {
    "pending_approval": DRAFT,
    "confirmed": APPROVED,      # Google Form imports
    "in_production": APPROVED,
    "invoiced": APPROVED,       # never set by the app; an invoice is not an order state
    "rejected": CANCELLED,
    "unpaid": DELIVERED,        # Tally-origin Excel imports (invoice already issued)
    "partially_paid": DELIVERED,
    "paid": DELIVERED,
}


def normalize(status):
    """Canonical status for any status string (unknown values are returned unchanged)."""
    return LEGACY_TO_CANONICAL.get(status, status)


def statuses_for(*canonical):
    """All stored values (canonical + legacy aliases) that mean one of `canonical`.
    Use this in queries and membership tests so old rows keep behaving correctly."""
    wanted = set(canonical)
    out = set(wanted)
    out.update(k for k, v in LEGACY_TO_CANONICAL.items() if v in wanted)
    return out


# Orders that count as real sales: invoice PDFs, client dues, city stock usage.
BILLABLE = statuses_for(APPROVED, DISPATCHED, DELIVERED)
# Orders that can no longer be approved, rejected or cancelled.
FINAL_FOR_APPROVAL = statuses_for(APPROVED, DISPATCHED, DELIVERED, CANCELLED)
# Orders that cannot be marked delivered.
COMPLETION_BLOCKED = statuses_for(DELIVERED, CANCELLED, HOLD)
# Orders still waiting for a decision.
PENDING = statuses_for(DRAFT, HOLD)
CANCELLED_LIKE = statuses_for(CANCELLED)
