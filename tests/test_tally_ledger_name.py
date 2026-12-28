import os
import sys
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import order_engine  # noqa: E402


def test_business_name_is_used_when_no_tally_name():
    assert order_engine.tally_party_name({"business_name": " Cafe Blue "}) == "Cafe Blue"
    assert order_engine.tally_party_name({"business_name": "Cafe Blue", "tally_ledger_name": "  "}) == "Cafe Blue"


def test_tally_name_wins_and_keeps_inner_spaces():
    c = {"business_name": "Cafe Blue - Banjara Hills", "tally_ledger_name": "Cafe Blue -  Banjara Hills "}
    assert order_engine.tally_party_name(c) == "Cafe Blue -  Banjara Hills"


def test_missing_name_is_blank_not_a_crash():
    assert order_engine.tally_party_name({}) == ""
