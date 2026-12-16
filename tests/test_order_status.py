import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import order_status as os_  # noqa: E402


def test_every_legacy_value_maps_to_a_canonical_status():
    assert set(os_.LEGACY_TO_CANONICAL.values()) <= set(os_.CANONICAL)
    assert not set(os_.LEGACY_TO_CANONICAL) & set(os_.CANONICAL)


def test_live_statuses_are_all_understood():
    # every status currently stored in the database (Dec 2026)
    live = {"delivered", "draft", "unpaid", "confirmed", "paid", "partially_paid"}
    assert all(os_.normalize(s) in os_.CANONICAL for s in live)


def test_billable_covers_legacy_imports_and_dispatched():
    for s in ("approved", "dispatched", "delivered", "confirmed", "unpaid", "paid", "partially_paid", "invoiced"):
        assert s in os_.BILLABLE
    for s in ("draft", "hold", "cancelled", "rejected", "pending_approval"):
        assert s not in os_.BILLABLE


def test_pending_and_cancelled_sets():
    assert os_.PENDING == {"draft", "hold", "pending_approval"}
    assert os_.CANCELLED_LIKE == {"cancelled", "rejected"}
    assert "approved" in os_.FINAL_FOR_APPROVAL and "draft" not in os_.FINAL_FOR_APPROVAL
    assert "hold" in os_.COMPLETION_BLOCKED and "approved" not in os_.COMPLETION_BLOCKED


def test_sql_trigger_mapping_matches_python():
    sql = (ROOT / "migrations" / "add_order_status_normalizer.sql").read_text()
    pairs = dict(re.findall(r"WHEN '(\w+)'\s+THEN '(\w+)'", sql))
    assert pairs == os_.LEGACY_TO_CANONICAL
    canon = set(re.search(r"NOT IN \(([^)]*)\)", sql).group(1).replace("'", "").replace(" ", "").split(","))
    assert canon == set(os_.CANONICAL)


def test_no_hardcoded_billable_lists_left_in_code():
    for f in ("order_engine.py", "invoicing.py"):
        src = (ROOT / f).read_text()
        assert '"invoiced"' not in src, f
