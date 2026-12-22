import parser as p


def _one(text):
    items = p._keyword_extract(text)["items"]
    assert len(items) == 1, items
    return items[0]


def test_150ml_is_a_format_not_a_quantity():
    it = _one("Amrood 150ml 3")
    assert it["format_id"] == 9 and it["qty"] == 3


def test_150_ml_with_space():
    it = _one("Amrood 150 ml 2")
    assert it["format_id"] == 9 and it["qty"] == 2


def test_500ml_still_works():
    it = _one("Amrood 500ml 2")
    assert it["format_id"] == 6 and it["qty"] == 2


def test_12_cups_is_the_12_pack():
    for text in ("Amrood 12 cups 2", "Amrood 12cups 2", "Amrood 12 cup 2"):
        it = _one(text)
        assert it["format_id"] == 2 and it["qty"] == 2, text


def test_12_square_still_understood():
    it = _one("Amrood 12 square 2")
    assert it["format_id"] == 2 and it["qty"] == 2


def test_12_cups_of_150ml_is_not_a_150ml_order():
    it = _one("Amrood 12 cups of 150ml 2")
    assert it["format_id"] == 2 and it["qty"] == 2


def test_4_litre_unchanged():
    it = _one("Amrood 4 ltr 2")
    assert it["format_id"] == 1 and it["qty"] == 2
