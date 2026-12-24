import pytest
import order_engine as oe


def test_address_key_ignores_case_and_spacing():
    a = oe.address_key("Unit 2, Shop 7-8 ", "Raidurga Village", "500084")
    b = oe.address_key("unit 2,  shop 7-8", "RAIDURGA   VILLAGE", " 500084")
    assert a == b
    assert a != oe.address_key("Unit 3, Shop 7-8", "Raidurga Village", "500084")


def test_create_address_refuses_the_same_address_twice(monkeypatch):
    class NoInsert:
        def schema(self, *_):
            pytest.fail("must not insert")
    monkeypatch.setattr(oe, "_sb", lambda: NoInsert())
    monkeypatch.setattr(oe, "get_client_addresses",
                        lambda cid: [{"line1": "12 Main Road", "line2": None, "pincode": "400001"}])
    with pytest.raises(ValueError, match="already has that address"):
        oe.create_address(1, {"line1": "12  main road", "city": "Mumbai", "state": "Maharashtra", "pincode": "400001"})
