import order_engine as oe


class _Q:
    def __init__(self, total, start, end, log):
        self.total, self.start, self.end, self.log = total, start, end, log

    def execute(self):
        self.log.append(self.start)
        rows = [{"i": i} for i in range(self.start, min(self.end + 1, self.total))]
        return type("R", (), {"data": rows})()


def _build(total, log):
    return lambda start, end: _Q(total, start, end, log)


def test_pages_come_back_complete_and_in_order():
    for total in (0, 1, 999, 1000, 1001, 2000, 2427, 5000, 9000):
        log = []
        rows = oe._fetch_all_pages(_build(total, log))
        assert [r["i"] for r in rows] == list(range(total)), total


def test_a_short_first_page_makes_one_request():
    log = []
    oe._fetch_all_pages(_build(120, log))
    assert log == [0]


def test_client_list_is_cached_then_cleared(monkeypatch):
    calls = []
    monkeypatch.setattr(oe, "_load_clients_lite", lambda: calls.append(1) or [{"id": len(calls)}])
    oe.invalidate_clients_cache()
    first = oe.list_clients_lite()
    assert oe.list_clients_lite() is first and len(calls) == 1
    oe.invalidate_clients_cache()
    assert oe.list_clients_lite() != first and len(calls) == 2


def test_client_changes_clear_the_cache(monkeypatch):
    @oe.clears_clients_cache
    def change():
        raise ValueError("fails part-way")

    oe._clients_lite_cache["data"] = [{"id": 1}]
    try:
        change()
    except ValueError:
        pass
    assert oe._clients_lite_cache["data"] is None


def _client():
    import os, sys
    from pathlib import Path
    os.environ.setdefault("SECRET_KEY", "test-secret")
    os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
    os.environ.setdefault("SUPABASE_ANON_KEY", "x")
    os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import app as appmod
    return appmod.app.test_client()


def test_healthz_is_public_and_not_cached():
    r = _client().get("/healthz")
    assert r.status_code == 200 and r.get_json() == {"ok": True}
    assert "no-store" in r.headers["Cache-Control"]


def test_versioned_assets_are_cached_for_a_year():
    c = _client()
    versioned = c.get("/static/ui.css?v=abc")
    assert versioned.status_code == 200
    assert "immutable" in versioned.headers["Cache-Control"]
    assert "immutable" not in c.get("/static/ui.css").headers["Cache-Control"]
