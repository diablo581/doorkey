import datetime
import os
import secrets

from fastapi import Cookie, Header, HTTPException
from sqlalchemy.exc import InvalidRequestError

from .clock import utcnow

# Login checks shared by the routers. A module of its own because admin.py and
# gui_auth.py would otherwise import each other.

ADMIN_API_KEY = os.environ.get("ADMIN_API_KEY", "changeme-admin")
if ADMIN_API_KEY.strip() in ("", "changeme-admin"):
    # Blank matters as much as the placeholder: a request with no key header
    # presents "", which would compare equal and be an admin.
    # Refuse to run with the well-known placeholder baked into
    # docker-compose.yml's default — silently falling back to it just
    # means every admin action on the network is gated by a key anyone
    # can read off this public repo. A misconfigured .env should fail
    # loudly at startup, not fail open.
    raise RuntimeError(
        "ADMIN_API_KEY is not set to a real value (still the 'changeme-admin' "
        "placeholder) - set a real secret in .env before starting the backend."
    )


def secret_equals(presented: str, expected: str) -> bool:
    """Constant-time comparison of a presented secret with the real one.
    Compared as bytes: secrets.compare_digest() raises TypeError on a str
    with any non-ASCII character, which turned a junk X-API-Key header (or
    claim_secret) into a 500 instead of a plain refusal."""
    return secrets.compare_digest(presented.encode("utf-8", "replace"), expected.encode("utf-8", "replace"))


# ---- GUI sessions -------------------------------------------------------
# Sessions are held in memory only, so restarting the backend signs everyone
# out. Roles: admin, approver, monitor (see _resolve_role).
SESSION_TTL = datetime.timedelta(days=7)  # since last use
SESSION_MAX_AGE = datetime.timedelta(days=30)  # since sign-in; an open tab polls, so it is always "in use"

# token -> {"expiry": datetime, "ends": datetime, "account_id": int, "role": "admin"|"approver", "username": str}
_sessions: dict[str, dict] = {}


def _prune_expired_sessions() -> None:
    """_get_session() only drops a token when that token is presented again,
    so a session abandoned without logging out would otherwise sit in
    memory until the process restarts. Called on each new login, which is
    the only time the table grows."""
    now = utcnow()
    for token in [t for t, s in list(_sessions.items()) if s["expiry"] < now]:
        _sessions.pop(token, None)


def create_session(account) -> str:
    _prune_expired_sessions()
    token = secrets.token_urlsafe(32)
    _sessions[token] = {
        "expiry": utcnow() + SESSION_TTL,
        "ends": utcnow() + SESSION_MAX_AGE,
        "account_id": account.id,
        "role": account.role,
        "username": account.username,
    }
    return token


def open_session(db, account) -> str | None:
    """create_session() for someone who has just proved who they are, or None
    if the account was deactivated, deleted or given another password while
    that was being checked. Re-read after the session exists, so whichever
    way it interleaves with drop_sessions_for_account() the session goes."""
    password_hash = account.password_hash
    token = create_session(account)
    try:
        db.refresh(account)
        still_valid = account.active and account.password_hash == password_hash
    except InvalidRequestError:  # row is gone
        still_valid = False
    if not still_valid:
        drop_session(token)
        return None
    return token


def _get_session(token: str) -> dict | None:
    session = _sessions.get(token)
    if not session or session["expiry"] < utcnow():
        _sessions.pop(token, None)
        return None
    session["expiry"] = min(utcnow() + SESSION_TTL, session["ends"])
    return session


def require_gui_session(x_gui_session: str = Header(default="")) -> dict:
    session = _get_session(x_gui_session)
    if not session:
        raise HTTPException(401, "invalid or expired session")
    return session


def drop_session(token: str) -> None:
    _sessions.pop(token, None)


def drop_sessions_for_account(account_id: int, keep_token: str = "") -> None:
    """Deactivating, deleting, or resetting the password on a GuiAccount
    must take effect immediately, not whenever her live session happens
    to expire - _get_session() slides the expiry forward on every use, so
    a session in regular use could otherwise stay valid indefinitely.
    Called from gui_auth.py's update_account()/delete_account()."""
    stale = [
        token for token, session in list(_sessions.items())  # copied: other threads add and drop
        if session["account_id"] == account_id and token != keep_token
    ]
    for token in stale:
        _sessions.pop(token, None)


def _resolve_role(x_api_key: str, x_gui_session: str) -> str | None:
    """The real ADMIN_API_KEY always resolves to "admin" regardless of
    any account — it's the master secret every GuiAccount is ultimately
    bootstrapped from (see the one-time setup flow in routers/gui_auth.py,
    which still needs it). Otherwise, a live GUI
    session resolves to its account's own role. None means neither
    checked out."""
    if secret_equals(x_api_key, ADMIN_API_KEY):
        return "admin"
    session = _get_session(x_gui_session)
    return session["role"] if session else None


def require_admin(x_api_key: str = Header(default=""), x_gui_session: str = Header(default="")) -> str:
    """The real ADMIN_API_KEY, or a live GUI session whose role is "admin". The
    key is still needed to create the first account and for scripting the API
    directly.
    """
    role = _resolve_role(x_api_key, x_gui_session)
    if role != "admin":
        raise HTTPException(status_code=401, detail="invalid admin API key or session")
    return role


def require_admin_cookie_ok(
    x_api_key: str = Header(default=""), gui_session: str = Cookie(default="")
) -> str:
    """Reads session from gui_session cookie instead of X-GUI-Session header.
    Required for third-party browser scripts (e.g., esp-web-install-button)
    that cannot attach custom headers. Browsers auto-attach same-origin
    cookies to fetch requests.
    """
    role = _resolve_role(x_api_key, gui_session)
    if role != "admin":
        raise HTTPException(status_code=401, detail="invalid admin API key or session")
    return role


def get_actor(x_api_key: str = Header(default=""), x_gui_session: str = Header(default="")) -> str:
    """Best-effort human-readable identity for audit logging.
    The raw ADMIN_API_KEY has no per-person identity, so it returns a fixed
    placeholder.
    Always pair with a require_admin[_or_approver] dependency for access
    control.
    """
    if secret_equals(x_api_key, ADMIN_API_KEY):
        return "admin (api key)"
    session = _get_session(x_gui_session)
    return session["username"] if session else "unknown"


def require_reader(x_api_key: str = Header(default=""), x_gui_session: str = Header(default="")) -> str:
    """Read-only access for the "monitor" role (plus admin): the Cardholders,
    Groups and Controllers listings. An approver deliberately does NOT
    pass - her job is the Updates review loop, not browsing everyone's
    badge values."""
    role = _resolve_role(x_api_key, x_gui_session)
    if role not in ("admin", "monitor"):
        raise HTTPException(status_code=401, detail="invalid admin API key or GUI session")
    return role


def require_viewer(x_api_key: str = Header(default=""), x_gui_session: str = Header(default="")) -> str:
    """Every role that may look at the doors list, the Events feed, the
    lightweight people list and the pending-updates list: admin, approver
    and monitor. Read-only endpoints only - never put this on a mutation."""
    role = _resolve_role(x_api_key, x_gui_session)
    if role not in ("admin", "approver", "monitor"):
        raise HTTPException(status_code=401, detail="invalid admin API key or GUI session")
    return role


def require_admin_or_approver(x_api_key: str = Header(default=""), x_gui_session: str = Header(default="")) -> str:
    """Like require_admin, but also passes an "approver" session — for
    the handful of endpoints that role is allowed to reach (see
    admin.py). Returns the effective role."""
    role = _resolve_role(x_api_key, x_gui_session)
    if role not in ("admin", "approver"):
        raise HTTPException(status_code=401, detail="invalid admin API key or GUI session")
    return role
