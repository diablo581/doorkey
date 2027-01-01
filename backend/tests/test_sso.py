"""Single sign-on (routers/sso.py): the provider is faked, but ID tokens are
really signed and really verified."""

import time
import urllib.parse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from app import auth, models, schemas
from app.routers import gui_auth, sso

ISSUER = "https://accounts.google.com"
DISCOVERY = {
    "issuer": ISSUER,
    "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
    "token_endpoint": "https://oauth2.googleapis.com/token",
    "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture()
def provider(db, monkeypatch):
    db.add(models.SmtpSettings(id=1, gui_url="https://door.test"))
    db.add(models.SsoSettings(
        id=1, enabled=True, issuer_url=ISSUER, client_id="client-1", client_secret="secret-1",
        allowed_domain="district.org",
    ))
    db.flush()
    sso._pending.clear()
    sso._handoff.clear()
    monkeypatch.setattr(sso, "_discover", lambda issuer: DISCOVERY)
    monkeypatch.setattr(sso, "_signing_key", lambda uri, token: KEY.public_key())

    class Provider:
        claims = {}
        requests = []

        def token_for(self, expected_nonce, overrides):
            now = int(time.time())
            claims = {
                "iss": ISSUER, "aud": "client-1", "sub": "1234", "iat": now, "exp": now + 300,
                "nonce": expected_nonce, "email": "Pat@District.org", "email_verified": True, "hd": "district.org",
            }
            claims.update(overrides)
            return jwt.encode({k: v for k, v in claims.items() if v is not None}, KEY, algorithm="RS256")

    p = Provider()

    p.snapshot = []  # the pending login /start created, so the fake token can carry its nonce

    def exchange(endpoint, data):
        p.requests.append(data)
        return {"id_token": p.token_for(p.snapshot[0]["nonce"], p.claims)}

    monkeypatch.setattr(sso, "_exchange_code", exchange)
    return p


def _start(db, provider):
    resp = sso.start(db=db)
    assert resp.status_code == 302
    query = urllib.parse.parse_qs(urllib.parse.urlparse(resp.headers["location"]).query)
    state = query["state"][0]
    provider.snapshot[:] = [dict(sso._pending[state])]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["https://door.test/api/gui/sso/callback"]
    assert query["hd"] == ["district.org"]
    return state


def _fragment(resp):
    return resp.headers["location"].split("#", 1)[1]


def test_matching_email_signs_in_with_that_accounts_role(db, make, provider):
    account = make.account("pat", "monitor")
    account.email = "pat@district.org"
    db.flush()
    state = _start(db, provider)
    resp = sso.callback(code="abc", state=state, dk_sso_state=state, db=db)
    assert _fragment(resp).startswith("sso=")
    code = _fragment(resp)[4:]
    result = sso.exchange(schemas.SsoExchangeIn(code=code))
    assert result["username"] == "pat" and result["role"] == "monitor"
    assert auth._get_session(result["token"])["account_id"] == account.id
    # PKCE verifier was sent with the code.
    assert provider.requests[-1]["code_verifier"]
    # The hand-off code is single use.
    with pytest.raises(HTTPException):
        sso.exchange(schemas.SsoExchangeIn(code=code))


def test_no_matching_account_is_refused(db, make, provider):
    make.account("someone", "admin").email = "other@district.org"
    db.flush()
    state = _start(db, provider)
    assert _fragment(sso.callback(code="abc", state=state, dk_sso_state=state, db=db)) == "sso_error=no_account"


def test_deactivated_account_is_refused(db, make, provider):
    account = make.account("pat", "admin", active=False)
    account.email = "pat@district.org"
    db.flush()
    state = _start(db, provider)
    assert _fragment(sso.callback(code="abc", state=state, dk_sso_state=state, db=db)) == "sso_error=no_account"


@pytest.mark.parametrize("overrides,key", [
    ({"email": "pat@gmail.com", "hd": None}, "wrong_domain"),
    ({"hd": "elsewhere.org"}, "wrong_domain"),
    ({"email_verified": False}, "email_unverified"),
    ({"aud": "someone-else"}, "token_invalid"),
    ({"iss": "https://evil.example"}, "token_invalid"),
    ({"exp": int(time.time()) - 3600}, "token_invalid"),
    ({"nonce": "replayed"}, "token_invalid"),
    ({"email": None}, "no_email"),
])
def test_bad_tokens_are_refused(db, make, provider, overrides, key):
    make.account("pat", "admin").email = "pat@district.org"
    db.flush()
    provider.claims = overrides
    state = _start(db, provider)
    assert _fragment(sso.callback(code="abc", state=state, dk_sso_state=state, db=db)) == f"sso_error={key}"


def test_callback_needs_the_browser_that_started_it(db, make, provider):
    make.account("pat", "admin").email = "pat@district.org"
    db.flush()
    state = _start(db, provider)
    assert _fragment(sso.callback(code="abc", state=state, dk_sso_state="", db=db)) == "sso_error=expired"
    # ...and a state can't be used twice.
    assert _fragment(sso.callback(code="abc", state=state, dk_sso_state=state, db=db)) == "sso_error=expired"


def test_disabled_sso_does_not_start_and_is_not_offered(db, provider):
    db.get(models.SsoSettings, 1).enabled = False
    db.flush()
    assert _fragment(sso.start(db=db)) == "sso_error=not_configured"
    assert gui_auth.status(db=db)["sso_enabled"] is False


def test_status_offers_the_button_when_ready(db, provider):
    status = gui_auth.status(db=db)
    assert status["sso_enabled"] is True and status["sso_label"] == sso.DEFAULT_LABEL


def test_emails_are_unique_across_accounts(db, make, provider):
    make.account("pat", "admin").email = "pat@district.org"
    db.flush()
    with pytest.raises(HTTPException) as exc:
        gui_auth.create_account(
            schemas.GuiAccountCreateIn(username="pat2", role="approver", email="PAT@district.org", password="longenough"),
            db=db, actor="admin",
        )
    assert "email" in exc.value.detail
