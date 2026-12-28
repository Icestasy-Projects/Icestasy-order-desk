"""The location picker at the top of the dashboard narrows every page, not only Orders."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import order_engine as oe  # noqa: E402


@pytest.mark.parametrize("city,bu,expected", [
    ("Thane", "mumbai", True), ("Navi Mumbai", "mumbai", True), ("Pune", "mumbai", False),
    ("Bangalore", "bengaluru", True), ("Bengaluru", "bengaluru", True), ("Delhi", "delhi", True),
    ("Hyderabad", "pune", False), ("Chennai", "roi", True), ("", "roi", True), (None, "roi", True),
    ("Pune", "roi", False), ("Bangalore", "roi", False), (None, "pune", False),
    ("Pune", "all", True), (None, "all", True), ("Pune", None, True), ("Pune", "nonsense", False),
])
def test_city_in_bu(city, bu, expected):
    assert oe.city_in_bu(city, bu) is expected


def test_every_location_choice_has_a_region_name():
    assert set(oe.BU_REGION_NAME) == set(oe.BU_CITIES) | {"roi"}
