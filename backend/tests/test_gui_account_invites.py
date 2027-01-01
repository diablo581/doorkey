"""Emailed set-password links for GUI accounts, and changing your own
password (routers/gui_auth.py)."""

import datetime
import re

import pytest
from fastapi import HTTPException

from app import auth, models, notifications, schemas
from app.clock import utcnow
from app.routers import gui_auth


@pytest.fixture()
def mail(db, monkeypatch):
    db.add(models.SmtpSettings(id=1, host="mail.test", from_address="door@test.org", gui_url="https://door.test"))
    db.flush()
    sent = []
    monkeypatch.setattr(notifications, "send_email", lambda settings, to, subject, body: sent.append((to, subject, body)))
    return sent


def _token_from(body: str) -> str:
    return re.search(r"#invite=(\S+)", body).group(1)


def _invite(db, mail, username="sam", role="approver", email="sam@test.org"):
    account = gui_auth.create_account(
        schemas.GuiAccountCreateIn(username=username, role=role, email=email), db=db, actor="admin"
    )
    return account, _token_from(mail[-1][2])


def test_create_without_password_emails_a_link(db, mail):
    account, token = _invite(db, mail)
    (to, subject, body) = mail[0]
    assert to == ["sam@test.org"]
    assert "Username: sam" in body
    assert body.count("https://door.test/#invite=") == 1
    assert account.invite_pending
    # Only the hash is stored, never the token itself.
    assert token not in (account.invite_token_hash or "")
    # No password works until one is set.
    with pytest.raises(HTTPException):
        gui_auth.login(schemas.GuiLoginIn(username="sam", password=""), db=db)


def test_accept_invite_sets_password_signs_in_and_is_single_use(db, mail):
    _, token = _invite(db, mail)
    assert gui_auth.invite_info(schemas.GuiInviteTokenIn(token=token), db=db)["username"] == "sam"
    result = gui_auth.accept_invite(schemas.GuiAcceptInviteIn(token=token, password="correct horse"), db=db)
    assert result["role"] == "approver" and auth._get_session(result["token"])
    assert gui_auth.login(schemas.GuiLoginIn(username="sam", password="correct horse"), db=db)["username"] == "sam"
    with pytest.raises(HTTPException):
        gui_auth.accept_invite(schemas.GuiAcceptInviteIn(token=token, password="another one"), db=db)


def test_expired_or_unknown_link_is_refused(db, mail):
    account, token = _invite(db, mail)
    account.invite_expires_at = utcnow() - datetime.timedelta(minutes=1)
    db.flush()
    for bad in (token, "not-a-token", ""):
        with pytest.raises(HTTPException) as exc:
            gui_auth.invite_info(schemas.GuiInviteTokenIn(token=bad), db=db)
        assert exc.value.status_code == 400


def test_link_for_a_deactivated_account_is_refused(db, mail):
    account, token = _invite(db, mail)
    account.active = False
    db.flush()
    with pytest.raises(HTTPException):
        gui_auth.accept_invite(schemas.GuiAcceptInviteIn(token=token, password="correct horse"), db=db)


def test_resend_replaces_the_earlier_link(db, mail):
    account, first = _invite(db, mail)
    gui_auth.send_password_link(account.id, db=db, actor="admin")
    second = _token_from(mail[-1][2])
    assert first != second
    with pytest.raises(HTTPException):
        gui_auth.invite_info(schemas.GuiInviteTokenIn(token=first), db=db)
    assert gui_auth.invite_info(schemas.GuiInviteTokenIn(token=second), db=db)["username"] == "sam"


def test_no_account_is_created_when_mail_is_not_set_up(db):
    with pytest.raises(HTTPException) as exc:
        gui_auth.create_account(
            schemas.GuiAccountCreateIn(username="sam", role="approver", email="sam@test.org"), db=db, actor="admin"
        )
    assert "email" in exc.value.detail
    db.rollback()
    assert db.query(models.GuiAccount).count() == 0


def test_create_needs_an_email_or_a_password(db, mail):
    with pytest.raises(HTTPException):
        gui_auth.create_account(schemas.GuiAccountCreateIn(username="sam", role="approver"), db=db, actor="admin")
    account = gui_auth.create_account(
        schemas.GuiAccountCreateIn(username="sam", role="approver", password="longenough"), db=db, actor="admin"
    )
    assert not account.invite_pending and mail == []


def _signed_in(db, mail, password="correct horse"):
    _, token = _invite(db, mail)
    return gui_auth.accept_invite(schemas.GuiAcceptInviteIn(token=token, password=password), db=db)["token"]


def test_change_password_keeps_this_session_and_drops_the_others(db, mail):
    this = _signed_in(db, mail)
    other = gui_auth.login(schemas.GuiLoginIn(username="sam", password="correct horse"), db=db)["token"]
    session = auth.require_gui_session(this)
    gui_auth.change_password(
        schemas.GuiChangePasswordIn(current_password="correct horse", new_password="battery staple"),
        x_gui_session=this, session=session, db=db,
    )
    assert auth._get_session(this) and not auth._get_session(other)
    assert gui_auth.login(schemas.GuiLoginIn(username="sam", password="battery staple"), db=db)
    with pytest.raises(HTTPException):
        gui_auth.login(schemas.GuiLoginIn(username="sam", password="correct horse"), db=db)


def test_change_password_needs_the_right_current_password(db, mail):
    this = _signed_in(db, mail)
    with pytest.raises(HTTPException) as exc:
        gui_auth.change_password(
            schemas.GuiChangePasswordIn(current_password="wrong", new_password="battery staple"),
            x_gui_session=this, session=auth.require_gui_session(this), db=db,
        )
    assert exc.value.status_code == 400
