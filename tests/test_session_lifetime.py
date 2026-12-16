import os
import sys
import time
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as appmod  # noqa: E402


def _check(session_values):
    with appmod.app.test_request_context("/"):
        for k, v in session_values.items():
            appmod.session[k] = v
        return appmod._session_still_valid()


def test_fresh_session_is_valid():
    assert _check({"login_at": time.time() - 3600, "revalidated_at": time.time()}) is True


def test_session_older_than_18h_is_rejected():
    assert _check({"login_at": time.time() - 18 * 3600 - 60, "revalidated_at": time.time()}) is False


def test_session_without_login_at_is_rejected():
    assert _check({"revalidated_at": time.time()}) is False


def test_cookie_lifetime_is_18_hours():
    assert appmod.app.config["PERMANENT_SESSION_LIFETIME"].total_seconds() == 18 * 3600
