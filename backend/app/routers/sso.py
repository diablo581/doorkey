"""Single sign-on for the web GUI over OpenID Connect.

One provider (models.SsoSettings). SSO never creates accounts; sign-in
succeeds only when the provider's email matches an active GuiAccount.email
(case ignored). Accounts marked GuiAccount.sso_only have no password.

Flow: /start redirects to the provider with a fresh state, nonce and PKCE
verifier (state also in a short-lived cookie). /callback swaps the code for an
ID token over TLS, checks the token's signature against the provider's
published keys plus issuer, audience, expiry and nonce, finds the account,
opens a normal GUI session and sends the browser to /#sso=<one-time code>. The
page trades that code for the session token at /exchange, so the token itself
never appears in a URL. Pending logins and codes live in memory (auth.py): a
backend restart cancels a login in progress.
"""

import base64
import hashlib
import logging
import secrets
import threading
import time
import urllib.parse

import httpx
import jwt
from fastapi import APIRouter, Cookie, Depends, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import auth, models, schemas, services
from ..auth import get_actor, require_admin
from ..database import get_db

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/gui/sso", tags=["sso"])
admin_router = APIRouter(prefix="/api/admin/sso", tags=["sso"])

DEFAULT_ISSUER = "https://accounts.google.com"
DEFAULT_LABEL = "Sign in with Google"
CALLBACK_PATH = "/api/gui/sso/callback"
STATE_COOKIE = "dk_sso_state"
STATE_TTL_S = 600
HANDOFF_TTL_S = 60
# /start needs no sign-in, so what it stores is bounded; past this the oldest
# unfinished sign-ins are forgotten.
MAX_PENDING = 2000
DISCOVERY_TTL_S = 3600
HTTP_TIMEOUT_S = 10
ID_TOKEN_ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256"]

_lock = threading.Lock()
_pending: dict[str, dict] = {}   # state -> {"nonce", "verifier", "expires"}
_handoff: dict[str, dict] = {}   # one-time code -> {"token", "role", "username", "expires"}
_discovery_cache: dict[str, tuple[float, dict]] = {}
_jwk_clients: dict[str, jwt.PyJWKClient] = {}


class SsoError(Exception):
    """A sign-in that can't go ahead. `key` goes to the page in the URL
    fragment (#sso_error=<key>), which turns it into a message."""

    def __init__(self, key: str, log_detail: str = ""):
        super().__init__(log_detail or key)
        self.key = key


# ---- settings helpers -------------------------------------------------------


def _settings(db: Session) -> models.SsoSettings | None:
    return db.get(models.SsoSettings, 1)


def _issuer(settings: models.SsoSettings) -> str:
    return (settings.issuer_url or DEFAULT_ISSUER).strip().rstrip("/")


def redirect_uri(db: Session) -> str | None:
    """Built from the Door Access URL (Settings → Email): the
    backend can't otherwise know the address browsers reach it at behind
    the reverse proxy."""
    smtp = db.get(models.SmtpSettings, 1)
    return f"{smtp.gui_url}{CALLBACK_PATH}" if smtp and smtp.gui_url else None


def is_ready(settings: models.SsoSettings | None) -> bool:
    return bool(settings and settings.enabled and settings.client_id and settings.client_secret)


def _prune(now: float) -> None:
    for table in (_pending, _handoff):
        for key in [k for k, v in table.items() if v["expires"] < now]:
            table.pop(key, None)


# ---- provider calls (patched in tests) ------------------------------------


def _discover(issuer: str) -> dict:
    now = time.monotonic()
    cached = _discovery_cache.get(issuer)
    if cached and now - cached[0] < DISCOVERY_TTL_S:
        return cached[1]
    try:
        resp = httpx.get(f"{issuer}/.well-known/openid-configuration", timeout=HTTP_TIMEOUT_S)
        resp.raise_for_status()
        doc = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SsoError("provider_unreachable", f"discovery for {issuer} failed: {exc}") from exc
    for field in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not doc.get(field):
            raise SsoError("provider_unreachable", f"discovery for {issuer} has no {field}")
    _discovery_cache[issuer] = (now, doc)
    return doc


def _exchange_code(token_endpoint: str, data: dict) -> dict:
    try:
        resp = httpx.post(token_endpoint, data=data, timeout=HTTP_TIMEOUT_S)
    except httpx.HTTPError as exc:
        raise SsoError("provider_unreachable", f"token request failed: {exc}") from exc
    if resp.status_code != 200:
        raise SsoError("token_rejected", f"token endpoint answered {resp.status_code}: {resp.text[:300]}")
    try:
        return resp.json()
    except ValueError as exc:
        raise SsoError("token_rejected", "token endpoint returned something other than JSON") from exc


def _signing_key(jwks_uri: str, id_token: str):
    client = _jwk_clients.get(jwks_uri)
    if client is None:
        client = jwt.PyJWKClient(jwks_uri, timeout=HTTP_TIMEOUT_S)
        _jwk_clients[jwks_uri] = client
    try:
        return client.get_signing_key_from_jwt(id_token).key
    except jwt.PyJWKClientError as exc:
        raise SsoError("token_invalid", f"no usable signing key: {exc}") from exc


# ---- the checks -----------------------------------------------------------


def verify_id_token(id_token: str, discovery: dict, settings: models.SsoSettings, nonce: str) -> str:
    """Return the verified, lower-cased email from an ID token, or raise."""
    try:
        claims = jwt.decode(
            id_token,
            _signing_key(discovery["jwks_uri"], id_token),
            algorithms=ID_TOKEN_ALGORITHMS,
            audience=settings.client_id,
            issuer=discovery["issuer"],
            leeway=60,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise SsoError("token_invalid", f"ID token rejected: {exc}") from exc
    if not auth.secret_equals(str(claims.get("nonce", "")), nonce):
        raise SsoError("token_invalid", "nonce mismatch")
    email = str(claims.get("email") or "").strip().lower()
    if not email:
        raise SsoError("no_email", "ID token has no email claim")
    # Google always sends email_verified=true for Workspace accounts. Refuse
    # an address the provider itself says it hasn't verified.
    if claims.get("email_verified") in (False, "false"):
        raise SsoError("email_unverified", f"{email} is not verified by the provider")
    domain = (settings.allowed_domain or "").strip().lower().lstrip("@")
    if domain:
        if not email.endswith("@" + domain):
            raise SsoError("wrong_domain", f"{email} is outside {domain}")
        if "hd" in claims and str(claims["hd"]).lower() != domain:
            raise SsoError("wrong_domain", f"hd={claims['hd']} is not {domain}")
    # Google vouches for an address only if it is a Gmail one or the token has
    # an hd (Workspace) claim. Without that it is a personal Google account
    # somebody once opened under this address, maybe a former owner of it.
    if discovery["issuer"] == DEFAULT_ISSUER and not claims.get("hd") and not email.endswith("@gmail.com"):
        raise SsoError("wrong_domain", f"{email} is a personal Google account, not a Workspace one")
    return email


def account_for_email(db: Session, email: str) -> models.GuiAccount:
    matches = (
        db.query(models.GuiAccount)
        .filter(func.lower(models.GuiAccount.email) == email, models.GuiAccount.active.is_(True))
        .all()
    )
    if len(matches) != 1:
        raise SsoError("no_account", f"{email}: {len(matches)} active accounts")
    return matches[0]


# ---- endpoints ------------------------------------------------------------


def _error_redirect(key: str) -> RedirectResponse:
    response = RedirectResponse(f"/#sso_error={urllib.parse.quote(key)}", status_code=302)
    response.delete_cookie(STATE_COOKIE, path="/api/gui/sso")
    return response


@router.get("/start")
def start(db: Session = Depends(get_db)):
    settings = _settings(db)
    callback = redirect_uri(db)
    if not is_ready(settings) or not callback:
        return _error_redirect("not_configured")
    try:
        discovery = _discover(_issuer(settings))
    except SsoError as exc:
        log.warning("SSO start: %s", exc)
        return _error_redirect(exc.key)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    now = time.monotonic()
    with _lock:
        _prune(now)
        while len(_pending) >= MAX_PENDING:
            _pending.pop(next(iter(_pending)))
        _pending[state] = {"nonce": nonce, "verifier": verifier, "expires": now + STATE_TTL_S}
    params = {
        "response_type": "code",
        "client_id": settings.client_id,
        "redirect_uri": callback,
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if settings.allowed_domain:
        params["hd"] = settings.allowed_domain.strip().lstrip("@")  # Google: skip the account picker for other domains
    response = RedirectResponse(f"{discovery['authorization_endpoint']}?{urllib.parse.urlencode(params)}", status_code=302)
    # SameSite=Lax, not Strict: the provider brings the browser back with a
    # cross-site top-level GET, which Strict would strip the cookie from.
    response.set_cookie(
        STATE_COOKIE, state, max_age=STATE_TTL_S, path="/api/gui/sso",
        httponly=True, secure=True, samesite="lax",
    )
    return response


@router.get("/callback")
def callback(
    code: str = "",
    state: str = "",
    error: str = "",
    dk_sso_state: str = Cookie(default=""),
    db: Session = Depends(get_db),
):
    with _lock:
        pending = _pending.pop(state, None) if state else None
    try:
        if error:
            raise SsoError("cancelled" if error == "access_denied" else "provider_error", f"provider error: {error}")
        if not pending or pending["expires"] < time.monotonic():
            raise SsoError("expired", "unknown or expired state")
        if not dk_sso_state or not auth.secret_equals(dk_sso_state, state):
            raise SsoError("expired", "state cookie missing or different")
        if not code:
            raise SsoError("provider_error", "no code in callback")
        settings = _settings(db)
        callback_uri = redirect_uri(db)
        if not is_ready(settings) or not callback_uri:
            raise SsoError("not_configured")
        discovery = _discover(_issuer(settings))
        tokens = _exchange_code(
            discovery["token_endpoint"],
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": callback_uri,
                "client_id": settings.client_id,
                "client_secret": settings.client_secret,
                "code_verifier": pending["verifier"],
            },
        )
        if not tokens.get("id_token"):
            raise SsoError("token_rejected", "no id_token in token response")
        email = verify_id_token(tokens["id_token"], discovery, settings, pending["nonce"])
        account = account_for_email(db, email)
    except SsoError as exc:
        log.warning("SSO sign-in refused (%s): %s", exc.key, exc)
        return _error_redirect(exc.key)

    session_token = auth.open_session(db, account)
    if session_token is None:
        return _error_redirect("no_account")
    services.record_audit_log(db, account.username, "sso_login", "gui_account", account.id, account.username)
    db.commit()
    handoff = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _lock:
        _prune(now)
        _handoff[handoff] = {
            "token": session_token, "role": account.role, "username": account.username,
            "sso_only": bool(account.sso_only),
            "expires": now + HANDOFF_TTL_S,
        }
    response = RedirectResponse(f"/#sso={handoff}", status_code=302)
    response.delete_cookie(STATE_COOKIE, path="/api/gui/sso")
    return response


@router.post("/exchange", response_model=schemas.GuiLoginOut)
def exchange(payload: schemas.SsoExchangeIn):
    with _lock:
        entry = _handoff.pop(payload.code, None)
    if not entry or entry["expires"] < time.monotonic():
        raise HTTPException(400, "sign-in link expired - try again")
    return {k: entry[k] for k in ("token", "role", "username", "sso_only")}


# ---- admin settings -------------------------------------------------------


def _out(db: Session) -> schemas.SsoSettingsOut:
    s = _settings(db)
    return schemas.SsoSettingsOut(
        enabled=bool(s and s.enabled),
        button_label=(s.button_label if s else None) or DEFAULT_LABEL,
        issuer_url=(s.issuer_url if s else None) or DEFAULT_ISSUER,
        client_id=s.client_id if s else None,
        client_secret_set=bool(s and s.client_secret),
        allowed_domain=s.allowed_domain if s else None,
        redirect_uri=redirect_uri(db),
    )


@admin_router.get("/settings", response_model=schemas.SsoSettingsOut, dependencies=[Depends(require_admin)])
def get_settings(db: Session = Depends(get_db)):
    return _out(db)


@admin_router.put("/settings", response_model=schemas.SsoSettingsOut, dependencies=[Depends(require_admin)])
def update_settings(payload: schemas.SsoSettingsIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    s = _settings(db)
    if s is None:
        s = models.SsoSettings(id=1)
        db.add(s)
    issuer = (payload.issuer_url or "").strip().rstrip("/") or DEFAULT_ISSUER
    if not issuer.startswith("https://"):
        raise HTTPException(400, "the issuer URL must start with https://")
    s.issuer_url = issuer
    s.button_label = (payload.button_label or "").strip() or DEFAULT_LABEL
    s.client_id = (payload.client_id or "").strip() or None
    if payload.client_secret:
        s.client_secret = payload.client_secret.strip()
    s.allowed_domain = (payload.allowed_domain or "").strip().lower().lstrip("@") or None
    if payload.enabled:
        if not s.client_id or not s.client_secret:
            raise HTTPException(400, "enter the client ID and client secret before turning sign-in on")
        if not redirect_uri(db):
            raise HTTPException(400, "set the Door Access URL first (Settings → Email)")
    s.enabled = payload.enabled
    services.record_audit_log(
        db, actor, "update_sso_settings", "sso_settings", 1, "Single sign-on",
        detail=f"enabled={s.enabled} issuer={s.issuer_url} domain={s.allowed_domain or 'any'}",
    )
    db.commit()
    return _out(db)


@admin_router.post("/test", response_model=schemas.SsoTestOut, dependencies=[Depends(require_admin)])
def test_settings(db: Session = Depends(get_db)):
    """Checks what can be checked without a person signing in: the provider
    answers, and the client id/secret are accepted (a token request with a
    dummy code is refused differently for a bad client than for a bad
    code)."""
    s = _settings(db)
    if not s or not s.client_id or not s.client_secret:
        return {"ok": False, "message": "Enter and save the client ID and client secret first."}
    callback_uri = redirect_uri(db)
    if not callback_uri:
        return {"ok": False, "message": "Set the Door Access URL first (Settings → Email)."}
    _discovery_cache.pop(_issuer(s), None)
    try:
        discovery = _discover(_issuer(s))
    except SsoError as exc:
        return {"ok": False, "message": f"Couldn't read the provider's settings: {exc}"}
    try:
        resp = httpx.post(
            discovery["token_endpoint"],
            data={
                "grant_type": "authorization_code", "code": "doorkey-connection-test",
                "redirect_uri": callback_uri, "client_id": s.client_id, "client_secret": s.client_secret,
            },
            timeout=HTTP_TIMEOUT_S,
        )
    except httpx.HTTPError as exc:
        return {"ok": False, "message": f"Couldn't reach the token endpoint: {exc}"}
    try:
        err = resp.json().get("error", "")
    except ValueError:
        err = ""
    if err in ("invalid_client", "unauthorized_client"):
        return {"ok": False, "message": "The provider rejected the client ID or secret."}
    if err == "invalid_grant":
        return {"ok": True, "message": f"Provider reached and the client ID/secret were accepted ({discovery['issuer']}). Try signing in from a private window."}
    return {"ok": False, "message": f"Unexpected answer from the provider ({resp.status_code} {err or resp.text[:120]})."}
