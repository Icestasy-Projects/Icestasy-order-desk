from reports import TALLY_VOUCHER_TYPE


def _voucher(city):
    return TALLY_VOUCHER_TYPE.get(city, f"Icecream Sale - {city}")


def test_delhi_uses_rest_of_india_voucher():
    assert _voucher("Delhi") == "Icecream Sale - Rest of India"


def test_hyderabad_uses_city_voucher():
    assert _voucher("Hyderabad") == "Icecream Sale - Hyderabad"


def test_mumbai_and_pune_unchanged():
    assert _voucher("Mumbai") == "Icecream Sale- Mumbai"
    assert _voucher("Pune") == "Icecream Sale - Pune"
