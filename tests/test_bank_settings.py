import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import invoicing  # noqa: E402


class _Q:
    def __init__(self, rows): self.rows = rows
    def schema(self, _): return self
    def from_(self, _): return self
    def select(self, *_): return self
    def in_(self, *_): return self
    def execute(self):
        class R: pass
        r = R(); r.data = self.rows; return r


@pytest.fixture(autouse=True)
def _clear_cache():
    invoicing._bank_cache.update(at=0.0, value=None)
    yield
    invoicing._bank_cache.update(at=0.0, value=None)


def _rows(**kw):
    base = {k: "x" for k in invoicing.BANK_SETTING_KEYS}
    base.update(kw)
    return [{"key": k, "value": v} for k, v in base.items()]


def test_reads_settings_and_caches(monkeypatch):
    calls = {"n": 0}
    def fake_sb():
        calls["n"] += 1
        return _Q(_rows(upi_id="pay@bank"))
    monkeypatch.setattr(invoicing, "_sb", fake_sb)
    assert invoicing._bank_details()["upi_id"] == "pay@bank"
    invoicing._bank_details()
    assert calls["n"] == 1   # second call served from cache


def test_missing_setting_raises_instead_of_printing_blank(monkeypatch):
    rows = [r for r in _rows() if r["key"] != "ifsc"]
    monkeypatch.setattr(invoicing, "_sb", lambda: _Q(rows))
    with pytest.raises(ValueError, match="ifsc"):
        invoicing._bank_details()


def test_blank_value_counts_as_missing(monkeypatch):
    monkeypatch.setattr(invoicing, "_sb", lambda: _Q(_rows(bank_account_no="  ")))
    with pytest.raises(ValueError, match="bank_account_no"):
        invoicing._bank_details()


def test_code_has_no_payment_details_hardcoded():
    assert not set(invoicing.BANK_SETTING_KEYS) & set(invoicing.COMPANY)
