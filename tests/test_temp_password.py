import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import order_engine  # noqa: E402


def test_temp_password_is_random_and_not_the_old_default():
    pws = {order_engine._generate_temp_password() for _ in range(200)}
    assert len(pws) == 200
    assert "test@123" not in pws
    assert all(len(p) == 12 and p.isalnum() for p in pws)
    assert not set("0OIl1") & set("".join(pws))
