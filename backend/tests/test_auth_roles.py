"""Which GUI role passes which gate. The web GUI hides tabs by role, but
these four dependencies are the real boundary."""

import datetime

import pytest
from fastapi import HTTPException

from app import auth
from app.clock import utcnow

GATES = {
    "require_admin": {"admin"},
    "require_admin_or_approver": {"admin", "approver"},
    "require_reader": {"admin", "monitor"},
    "require_viewer": {"admin", "approver", "monitor"},
}


def passes(gate: str, **headers) -> bool:
    try:
        getattr(auth, gate)(x_api_key=headers.get("key", ""), x_gui_session=headers.get("session", ""))
        return True
    except HTTPException as exc:
        assert exc.status_code == 401
        return False


@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("role", ["admin", "approver", "monitor"])
def test_role_matrix(db, make, gate, role):
    token = auth.create_session(make.account(f"{role}-user", role))
    assert passes(gate, session=token) is (role in GATES[gate])


@pytest.mark.parametrize("gate", GATES)
def test_raw_api_key_is_admin_everywhere(gate):
    assert passes(gate, key="test-admin-key")


@pytest.mark.parametrize("gate", GATES)
def test_nothing_or_garbage_is_refused(gate):
    assert not passes(gate)
    assert not passes(gate, key="wrong", session="not-a-session")


def test_cookie_gate_is_admin_only(db, make):
    admin = auth.create_session(make.account("a", "admin"))
    monitor = auth.create_session(make.account("m", "monitor"))
    assert auth.require_admin_cookie_ok(x_api_key="", gui_session=admin) == "admin"
    with pytest.raises(HTTPException):
        auth.require_admin_cookie_ok(x_api_key="", gui_session=monitor)
    with pytest.raises(HTTPException):
        auth.require_admin_cookie_ok(x_api_key="", gui_session="")


def test_expired_session_is_refused(db, make):
    token = auth.create_session(make.account("a", "admin"))
    auth._sessions[token]["expiry"] = utcnow() - datetime.timedelta(seconds=1)
    assert not passes("require_admin", session=token)
    assert token not in auth._sessions


def test_dropping_an_accounts_sessions_takes_effect_at_once(db, make):
    account = make.account("a", "admin")
    first, second = auth.create_session(account), auth.create_session(account)
    other = auth.create_session(make.account("b", "admin"))
    auth.drop_sessions_for_account(account.id)
    assert not passes("require_admin", session=first)
    assert not passes("require_admin", session=second)
    assert passes("require_admin", session=other)


def test_actor_names_the_account_or_the_key(db, make):
    token = auth.create_session(make.account("pat", "approver"))
    assert auth.get_actor(x_api_key="", x_gui_session=token) == "pat"
    assert auth.get_actor(x_api_key="test-admin-key", x_gui_session="") == "admin (api key)"
    assert auth.get_actor(x_api_key="", x_gui_session="") == "unknown"


def test_non_ascii_key_is_refused_not_an_error():
    """secrets.compare_digest() raises on a non-ASCII str; a junk header
    must be a 401 like any other wrong key, not a 500."""
    assert not auth.secret_equals("clé", "test-admin-key")
    assert auth.secret_equals("test-admin-key", "test-admin-key")
    with pytest.raises(HTTPException) as refused:
        auth.require_admin(x_api_key="clé-secrète", x_gui_session="")
    assert refused.value.status_code == 401
