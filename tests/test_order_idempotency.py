import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import order_engine  # noqa: E402


class Res:
    def __init__(self, data):
        self.data = data


class Q:
    """Tiny in-memory stand-in for the supabase-py query chain."""
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self._insert, self._delete = [], None, False

    def select(self, *_a, **_k): return self
    def limit(self, *_a): return self
    def eq(self, col, val): self.filters.append((col, val)); return self
    def insert(self, rows): self._insert = rows; return self
    def delete(self): self._delete = True; return self

    def _match(self, row): return all(str(row.get(c)) == str(v) for c, v in self.filters)

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self._insert is not None:
            batch = self._insert if isinstance(self._insert, list) else [self._insert]
            out = []
            for r in batch:
                r = dict(r)
                if self.table == "orders":
                    rid = r.get("client_request_id")
                    if rid and any(x.get("client_request_id") == rid for x in rows):
                        raise Exception('duplicate key value violates unique constraint '
                                        '"orders_client_request_id_key" (23505)')
                    r["id"] = len(rows) + 1
                rows.append(r); out.append(r)
            return Res(out)
        if self._delete:
            self.db.tables[self.table] = [r for r in rows if not self._match(r)]
            return Res([])
        return Res([r for r in rows if self._match(r)])


class FakeSB:
    def __init__(self): self.tables = {}
    def schema(self, _s): return self
    def from_(self, t): return Q(self, t)


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    monkeypatch.setattr(order_engine, "_sb", lambda: fake)
    monkeypatch.setattr(order_engine, "_apply_catalog_prices", lambda *_a, **_k: None)
    counter = iter(range(1, 1000))
    monkeypatch.setattr(order_engine, "_next_order_no", lambda _sb, _c: f"MUM/26/12/{next(counter):04d}")
    monkeypatch.setattr(order_engine, "_order_city_code", lambda _p: "MUM")
    return fake


def _lines():
    return [{"sku_id": 1, "quantity": 2, "unit_price": 100.0, "sku_code": "X",
             "flavour_name": "Mango", "format_name": "4L Bulk"}]


def _place(rid, client_id=5):
    return order_engine.create_order(client_id=client_id, payment_mode="invoice", lines=_lines(),
                                     user_id=1, client_request_id=rid)


def test_retry_after_dropped_response_creates_one_order(sb):
    rid = str(uuid.uuid4())
    first = _place(rid)           # succeeds in the DB; pretend the browser never got the reply
    retry = _place(rid)           # user taps Place Order again
    assert len(sb.tables["orders"]) == 1
    assert len(sb.tables["order_lines"]) == 1
    assert retry["id"] == first["id"] and retry["order_no"] == first["order_no"]
    assert retry.get("duplicate") is True and not first.get("duplicate")
    assert retry["total"] == first["total"] == 200.0


def test_different_request_ids_create_separate_orders(sb):
    _place(str(uuid.uuid4())); _place(str(uuid.uuid4()))
    assert len(sb.tables["orders"]) == 2


def test_no_request_id_keeps_old_behaviour(sb):
    _place(None); _place(None)
    assert len(sb.tables["orders"]) == 2


def test_concurrent_attempts_unique_index_returns_original(sb, monkeypatch):
    rid = str(uuid.uuid4())
    first = _place(rid)
    # Simulate the race: the pre-insert lookup misses, the unique index then rejects the insert.
    real = order_engine._find_order_by_request_id
    calls = {"n": 0}
    def flaky(sbx, r):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(sbx, r)
    monkeypatch.setattr(order_engine, "_find_order_by_request_id", flaky)
    again = _place(rid)
    assert len(sb.tables["orders"]) == 1
    assert again["id"] == first["id"] and again["duplicate"] is True


def test_request_id_reused_for_other_client_is_rejected(sb):
    rid = str(uuid.uuid4())
    _place(rid, client_id=5)
    with pytest.raises(ValueError):
        _place(rid, client_id=6)


def test_non_uuid_request_id_is_rejected(sb):
    with pytest.raises(ValueError):
        _place("not-a-uuid")
