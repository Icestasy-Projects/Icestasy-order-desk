from order_engine import city_for_place, _order_city_code, _region_role_for_city, price_region_for_city


def test_telangana_in_city_field_resolves_to_hyderabad():
    assert city_for_place("Telangana") == "Hyderabad"
    assert _region_role_for_city("Telangana") == "hyderabad_head"
    assert _order_city_code("Telangana") == "HYD"
    assert price_region_for_city("Telangana") == "hyderabad"


def test_delhi_and_hyderabad_order_codes():
    assert _order_city_code("Delhi") == "DEL"
    assert _order_city_code("Hyderabad") == "HYD"
    assert _order_city_code("Jubilee Hills") == "HYD"
