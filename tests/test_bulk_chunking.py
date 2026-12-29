"""Bulk city move and bulk delete send ids in chunks. Invented data only."""
import os
import sys
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import order_engine as oe  # noqa: E402


class Res:
    def __init__(self, data): self.data = data


class Q:
    def __init__(self, db, table): self.db, self.table, self.f, self.op, self.val = db, table, [], "select", None
    def select(self, *_a): self.op = "select"; return self
    def update(self, v): self.op, self.val = "update", v; return self
    def delete(self): self.op = "delete"; return self
    def in_(self, c, vs):
        vs = set(vs)
        self.db.in_sizes.append(len(vs))
        self.f.append(lambda r: r.get(c) in vs)
        return self

    def execute(self):
        rows = self.db.tables[self.table]
        hit = [r for r in rows if all(f(r) for f in self.f)]
        if self.op == "update":
            for r in hit:
                r.update(self.val)
        elif self.op == "delete":
            self.db.deleted.append((self.table, len(hit)))
            self.db.tables[self.table] = [r for r in rows if r not in hit]
        return Res([dict(r) for r in hit])


class FakeSB:
    def __init__(self):
        self.tables = {"clients": [], "addresses": [], "orders": [], "sample_orders": []}
        self.in_sizes, self.deleted = [], []
    def schema(self, _s): return self
    def from_(self, t): return Q(self, t)


@pytest.fixture
def sb(monkeypatch):
    fake = FakeSB()
    fake.tables["clients"] = [{"id": i, "city": "Pune"} for i in range(1, 451)]
    fake.tables["addresses"] = [{"id": i, "client_id": i} for i in range(1, 451)]
    monkeypatch.setattr(oe, "_sb", lambda *a, **k: fake)
    return fake


def test_city_move_is_chunked_and_counts_all(sb):
    n = oe.bulk_update_clients_city(list(range(1, 451)), " Delhi ")
    assert n == 450
    assert sb.in_sizes == [200, 200, 50]
    assert {r["city"] for r in sb.tables["clients"]} == {"Delhi"}


def test_city_move_blank_clears_city(sb):
    assert oe.bulk_update_clients_city([1, 2], "  ") == 2
    assert [r["city"] for r in sb.tables["clients"][:2]] == [None, None]


def test_delete_chunked_removes_all(sb):
    out = oe.bulk_delete_clients(list(range(1, 451)))
    assert out == {"deleted": 450}
    assert sb.tables["clients"] == [] and sb.tables["addresses"] == []


def test_delete_refused_before_anything_is_removed(sb):
    sb.tables["orders"] = [{"id": 9, "client_id": 430}]  # in the last chunk
    with pytest.raises(ValueError, match="existing orders"):
        oe.bulk_delete_clients(list(range(1, 451)))
    assert sb.deleted == []
    assert len(sb.tables["clients"]) == 450


def test_delete_refused_for_sample_orders(sb):
    sb.tables["sample_orders"] = [{"id": 1, "client_id": 5}]
    with pytest.raises(ValueError, match="sample orders"):
        oe.bulk_delete_clients([4, 5, 6])
    assert sb.deleted == []
