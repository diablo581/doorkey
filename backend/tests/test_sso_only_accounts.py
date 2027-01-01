"""GUI accounts that sign in with single sign-on only (GuiAccount.sso_only)."""

import pytest
from fastapi import HTTPException

from app import auth, models, notifications, schemas
from app.routers import gui_auth, sso


@pytest.fixture()
def mail(db, monkeypatch):
    db.add(models.SmtpSettings(id=1, host="mail.test", from_address="door@test.org", gui_url="https://door.test"))
    db.add(models.SsoSettings(id=1, enabled=True, client_id="c", client_secret="s", allowed_domain="district.org"))
    db.flush()
    sent = []
    monkeypatch.setattr(notifications, "send_email", lambda settings, to, subject, body: sent.append((to, subject, body)))
    return sent


def _create(db, **kw):
    fields = {"username": "pat", "role": "approver", "email": "pat@district.org", "sso_only": True, **kw}
    return gui_auth.create_account(schemas.GuiAccountCreateIn(**fields), db=db, actor="admin")


def _update(db, account, session="", **kw):
    return gui_auth.update_account(
        account.id, schemas.GuiAccountUpdateIn(**kw), x_gui_session=session, db=db, actor="admin"
    )


def _refused(status, fn, *args, **kw):
    with pytest.raises(HTTPException) as exc:
        fn(*args, **kw)
    assert exc.value.status_code == status


def test_create_needs_no_password_and_sends_no_password_link(db, mail):
    account = _create(db)
    assert account.sso_only and not account.invite_token_hash
    (to, _, body) = mail[0]
    assert to == ["pat@district.org"] and "https://door.test" in body and "#invite=" not in body
    assert sso.account_for_email(db, "pat@district.org").id == account.id


def test_create_works_without_email_set_up_only_if_sso_is_ready(db, mail):
    db.get(models.SmtpSettings, 1).host = None
    assert _create(db).sso_only and mail == []
    db.get(models.SsoSettings, 1).enabled = False
    _refused(400, _create, db, username="sam", email="sam@district.org")


@pytest.mark.parametrize("bad", [{"email": None}, {"email": "pat@gmail.com"}, {"password": "longenough"}])
def test_create_refuses_what_could_not_sign_in(db, mail, bad):
    _refused(400, _create, db, **bad)
    assert db.query(models.GuiAccount).count() == 0


def test_every_password_route_is_closed(db, mail):
    account = _create(db)
    gui_auth._set_password(account, "known password")  # even if a hash were known
    login = schemas.GuiLoginIn(username="pat", password="known password")
    _refused(401, gui_auth.login, login, db=db)
    _refused(400, gui_auth.send_password_link, account.id, db=db, actor="admin")
    _refused(400, _update, db, account, password="another password")
    token = auth.create_session(account)
    change = schemas.GuiChangePasswordIn(current_password="known password", new_password="new password")
    _refused(400, gui_auth.change_password, change, x_gui_session=token, session=auth._get_session(token), db=db)
    assert gui_auth.verify(session=auth._get_session(token), db=db)["sso_only"] is True


def test_switching_removes_password_link_and_other_sessions(db, mail):
    account = _create(db, sso_only=False)
    link = mail[-1][2].split("#invite=")[1].split()[0]
    mine, other = auth.create_session(account), auth.create_session(account)
    _update(db, account, session=mine, sso_only=True)
    assert auth._get_session(mine) and not auth._get_session(other)
    _refused(400, gui_auth.invite_info, schemas.GuiInviteTokenIn(token=link), db=db)
    # And back: no password until a new link is used.
    _update(db, account, sso_only=False)
    gui_auth.send_password_link(account.id, db=db, actor="admin")
    link = mail[-1][2].split("#invite=")[1].split()[0]
    gui_auth.accept_invite(schemas.GuiAcceptInviteIn(token=link, password="correct horse"), db=db)
    assert gui_auth.login(schemas.GuiLoginIn(username="pat", password="correct horse"), db=db)["username"] == "pat"


def test_an_admin_with_a_password_must_remain(db, mail):
    boss = _create(db, username="boss", role="admin", email="boss@district.org", sso_only=False, password="longenough")
    _create(db, username="admin2", role="admin", email="a2@district.org")
    _refused(409, _update, db, boss, sso_only=True)
    _refused(409, _update, db, boss, active=False)
    _refused(409, gui_auth.delete_account, boss.id, db=db, actor="admin")
    _create(db, username="third", role="admin", email="a3@district.org", sso_only=False, password="longenough")
    assert _update(db, boss, sso_only=True).sso_only


def test_email_cannot_be_cleared_or_moved_outside_the_domain(db, mail):
    account = _create(db)
    for bad in ("", "pat@gmail.com"):
        _refused(400, gui_auth.set_account_notifications, account.id, schemas.NotificationFlagsIn(email=bad), db=db, actor="admin")
