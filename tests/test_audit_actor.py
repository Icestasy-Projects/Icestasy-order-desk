"""Database changes made by the app carry the signed-in person: the client sends their login id with every call."""
import os
import sys
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "x")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from flask import Flask, session  # noqa: E402

import order_engine as oe  # noqa: E402

ACTOR = "6b1f3a52-0000-4000-8000-000000000001"


def _in_request(auth_id):
    app = Flask(__name__)
    app.secret_key = "t"
    return app, auth_id


def test_no_request_means_no_actor():
    assert oe._current_actor() is None


@pytest.mark.parametrize("raw,expected", [(ACTOR, ACTOR), (ACTOR.upper(), ACTOR), (None, None), ("", None),
                                          ("not-a-uuid", None), (ACTOR + "\r\nX-Evil: 1", None), ("1; drop table", None)])
def test_only_a_real_login_id_becomes_the_actor(raw, expected):
    app = Flask(__name__)
    app.secret_key = "t"
    with app.test_request_context("/"):
        session["auth_user_id"] = raw
        assert oe._current_actor() == expected


def test_client_sends_the_actor_header_and_is_reused():
    oe._sb_for.cache_clear()
    with_actor = oe._sb_for(ACTOR)
    assert with_actor.postgrest.session.headers.get(oe.ACTOR_HEADER) == ACTOR
    assert oe._sb_for(ACTOR) is with_actor
    plain = oe._sb_for(None)
    assert oe.ACTOR_HEADER not in plain.postgrest.session.headers and plain is not with_actor


def test_sb_picks_the_client_of_the_person_making_the_request():
    oe._sb_for.cache_clear()
    app = Flask(__name__)
    app.secret_key = "t"
    with app.test_request_context("/"):
        session["auth_user_id"] = ACTOR
        assert oe._sb().postgrest.session.headers.get(oe.ACTOR_HEADER) == ACTOR
    assert oe.ACTOR_HEADER not in oe._sb().postgrest.session.headers
