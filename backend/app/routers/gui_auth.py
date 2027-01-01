import datetime
import hashlib
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import auth, models, notifications, schemas, services
from . import sso
from ..clock import utcnow
from ..database import get_db
from ..auth import get_actor, require_admin

router = APIRouter(prefix="/api/gui", tags=["gui-auth"])

PBKDF2_ITERATIONS = 200_000
VALID_ROLES = ("admin", "approver", "monitor")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 200
MAX_USERNAME_LENGTH = 64
INVITE_TTL = datetime.timedelta(hours=72)
ROLE_LABELS = {
    "admin": "Admin (full access)",
    "approver": "Approver (Updates and Events tabs)",
    "monitor": "Monitor (view only)",
}


def _hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), PBKDF2_ITERATIONS).hex()


def _check_password_length(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise HTTPException(400, f"password must be at most {MAX_PASSWORD_LENGTH} characters")


def _set_password(account: models.GuiAccount, password: str) -> None:
    salt = secrets.token_hex(16)
    account.password_salt = salt
    account.password_hash = _hash_password(password, salt)


def _set_unusable_password(account: models.GuiAccount) -> None:
    """An invited account has no password until its owner sets one. The
    column is NOT NULL, so store the hash of a random secret nobody ever
    sees: no password typed at /login can match it. An invite hash without
    an expiry is no valid link, but marks the account as having no password
    (see _require_another_active_admin())."""
    _set_password(account, secrets.token_urlsafe(32))
    account.invite_token_hash = _token_hash(secrets.token_urlsafe(32))
    account.invite_expires_at = None


def _make_sso_only(db: Session, account: models.GuiAccount) -> None:
    """Remove the account's password (and any emailed link that could set
    one). Raises HTTPException if it couldn't sign in that way."""
    settings = db.get(models.SsoSettings, 1)
    if not sso.is_ready(settings) or not sso.redirect_uri(db):
        raise HTTPException(400, "set up and turn on Single Sign-On first")
    _check_sso_email(db, account.email)
    _set_unusable_password(account)
    account.invite_token_hash = None
    account.invite_expires_at = None
    account.sso_only = True


def _check_sso_email(db: Session, email: str | None) -> None:
    """The email is the only thing a sign-on-only account is matched by."""
    if not email:
        raise HTTPException(400, "a single sign-on account needs an email address")
    settings = db.get(models.SsoSettings, 1)
    domain = ((settings.allowed_domain if settings else None) or "").strip().lower().lstrip("@")
    if domain and not email.lower().endswith("@" + domain):
        raise HTTPException(400, f"single sign-on only accepts {domain} addresses")


def _send_sso_welcome(db: Session, account: models.GuiAccount) -> None:
    """Tell a new sign-on-only user where to go. Skipped when email isn't
    set up, since the account works without it; a send that fails is an
    error, like _send_password_link()."""
    settings = db.get(models.SmtpSettings, 1)
    if not settings or not settings.host or not settings.gui_url:
        return
    label = db.get(models.SsoSettings, 1).button_label or sso.DEFAULT_LABEL
    body = (
        "An account has been created for you on DoorKey, the door access system.\n\n"
        f"Access: {ROLE_LABELS.get(account.role, account.role)}\n\n"
        f"To sign in, open {settings.gui_url} and choose \"{label}\". "
        f"Use your {account.email} account; there is no separate password.\n\n"
        "If you weren't expecting this email, you can ignore it."
    )
    try:
        notifications.send_email(settings, [account.email], "Your DoorKey account", body)
    except notifications.NotificationError as exc:
        raise HTTPException(502, f"couldn't send the email: {exc}") from exc


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _send_password_link(db: Session, account: models.GuiAccount, new_account: bool) -> None:
    """Issue a fresh single-use link (replacing any earlier one) and email
    it. Sent directly rather than through the notification queue so the
    admin sees a mail failure straight away. Works whether or not routine
    notifications are switched on, like the test email. Raises
    HTTPException; the caller commits only after this returns."""
    if not account.email:
        raise HTTPException(400, "this account has no email address")
    settings = db.get(models.SmtpSettings, 1)
    if not settings or not settings.host:
        raise HTTPException(400, "set up email first (Settings → Email)")
    if not settings.gui_url:
        raise HTTPException(400, "set the Door Access URL first (Settings → Email) - the link needs it")
    token = secrets.token_urlsafe(32)
    account.invite_token_hash = _token_hash(token)
    account.invite_expires_at = utcnow() + INVITE_TTL
    link = f"{settings.gui_url}/#invite={token}"
    hours = int(INVITE_TTL.total_seconds() // 3600)
    if new_account:
        subject = "Your DoorKey account"
        intro = "An account has been created for you on DoorKey, the door access system."
    else:
        subject = "Set your DoorKey password"
        intro = "Use the link below to set a new password for your DoorKey account."
    body = (
        f"{intro}\n\n"
        f"Username: {account.username}\n"
        f"Access: {ROLE_LABELS.get(account.role, account.role)}\n\n"
        f"Set your password here (the link works once, for {hours} hours):\n{link}\n\n"
        "If you weren't expecting this email, you can ignore it."
    )
    try:
        notifications.send_email(settings, [account.email], subject, body)
    except notifications.NotificationError as exc:
        raise HTTPException(502, f"couldn't send the email: {exc}") from exc


def _account_for_invite(db: Session, token: str) -> models.GuiAccount:
    account = None
    if token:
        account = db.query(models.GuiAccount).filter_by(invite_token_hash=_token_hash(token)).first()
    if not account or not account.active or not account.invite_pending:
        raise HTTPException(400, "this link is invalid or has expired - ask an admin to send a new one")
    return account


@router.get("/status", response_model=schemas.GuiStatusOut)
def status(db: Session = Depends(get_db)):
    settings = db.get(models.SsoSettings, 1)
    ready = sso.is_ready(settings) and sso.redirect_uri(db) is not None
    return {
        "accounts_exist": db.query(models.GuiAccount).first() is not None,
        "sso_enabled": ready,
        "sso_label": (settings.button_label or sso.DEFAULT_LABEL) if ready else None,
    }


def _check_email_free(db: Session, email: str | None, account_id: int | None = None) -> None:
    """Emails are unique across accounts (case ignored): single sign-on
    finds the account by email, so two accounts sharing one would be
    ambiguous."""
    if not email:
        return
    query = db.query(models.GuiAccount).filter(func.lower(models.GuiAccount.email) == email.lower())
    if account_id is not None:
        query = query.filter(models.GuiAccount.id != account_id)
    if query.first():
        raise HTTPException(400, "another account already uses that email address")


def _require_another_active_admin(db: Session, account: models.GuiAccount) -> None:
    """Removing the last active admin leaves a GUI nobody can administer:
    the one-time setup screen only appears when there are no accounts at
    all, so recovery would need the raw API key and a hand-written request.
    Sign-on-only admins don't count: if single sign-on breaks, somebody
    has to be able to get in with a password to fix it. Nor do those with an
    unused emailed link, who may never have set one; signing in with a
    password clears it."""
    if account.role != "admin" or not account.active:
        return
    others = (
        db.query(models.GuiAccount)
        .filter(
            models.GuiAccount.role == "admin",
            models.GuiAccount.active.is_(True),
            models.GuiAccount.sso_only.is_(False),
            models.GuiAccount.invite_token_hash.is_(None),
            models.GuiAccount.id != account.id,
        )
        .count()
    )
    if not others:
        raise HTTPException(409, "this is the only active admin account with a password - create another one first")


@router.post("/set-password", dependencies=[Depends(require_admin)])
def set_password(payload: schemas.GuiPasswordIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """First-run bootstrap only: creates (or, if re-run, resets) the
    initial "admin" account. Admin-key gated like the old set-password —
    creating additional accounts afterward goes through /accounts
    instead, also admin-key gated."""
    _check_password_length(payload.password)
    account = db.query(models.GuiAccount).filter_by(username="admin").first()
    salt = secrets.token_hex(16)
    password_hash = _hash_password(payload.password, salt)
    if account:
        account.password_salt = salt
        account.password_hash = password_hash
        account.sso_only = False  # the API-key way back in if sign-on is broken
        # An emailed link still out there could otherwise replace this password.
        account.invite_token_hash = None
        account.invite_expires_at = None
        # Active and role are left alone, so a password reset can't revive a
        # deactivated or demoted "admin" account; /accounts does that
        # explicitly.
    else:
        db.add(
            models.GuiAccount(
                username="admin", password_salt=salt, password_hash=password_hash, role="admin", active=True
            )
        )
    services.record_audit_log(db, actor, "set_admin_password", "gui_account", target_label="admin")
    db.commit()
    if account:
        auth.drop_sessions_for_account(account.id)
    return {"ok": True}


@router.post("/login", response_model=schemas.GuiLoginOut)
def login(payload: schemas.GuiLoginIn, db: Session = Depends(get_db)):
    account = db.query(models.GuiAccount).filter_by(username=payload.username).first()
    if not account or not account.active or account.sso_only:
        # Pay the same PBKDF2 cost as a real check, so response time doesn't
        # reveal which usernames exist.
        _hash_password(payload.password, "0" * 32)
        raise HTTPException(401, "incorrect username or password")
    candidate = _hash_password(payload.password, account.password_salt)
    if not secrets.compare_digest(candidate, account.password_hash):
        raise HTTPException(401, "incorrect username or password")
    if account.invite_token_hash:
        # The password works, so an emailed reset link isn't needed any more.
        account.invite_token_hash = None
        account.invite_expires_at = None
        db.commit()
    token = auth.open_session(db, account)
    if token is None:
        raise HTTPException(401, "incorrect username or password")
    return {"token": token, "role": account.role, "username": account.username}


@router.post("/logout")
def logout(x_gui_session: str = Header(default="")):
    auth.drop_session(x_gui_session)
    return {"ok": True}


@router.get("/verify", response_model=schemas.GuiVerifyOut)
def verify(session: dict = Depends(auth.require_gui_session), db: Session = Depends(get_db)):
    account = db.get(models.GuiAccount, session["account_id"])
    return {
        "ok": True, "role": session["role"], "username": session["username"],
        "sso_only": bool(account and account.sso_only),
    }


@router.post("/invite-info", response_model=schemas.GuiInviteInfoOut)
def invite_info(payload: schemas.GuiInviteTokenIn, db: Session = Depends(get_db)):
    """Who an emailed link is for, so the set-password screen can show the
    username. POST so the token stays out of URLs and logs."""
    return {"username": _account_for_invite(db, payload.token).username}


@router.post("/accept-invite", response_model=schemas.GuiLoginOut)
def accept_invite(payload: schemas.GuiAcceptInviteIn, db: Session = Depends(get_db)):
    """Set a password from an emailed link and sign straight in."""
    account = _account_for_invite(db, payload.token)
    _check_password_length(payload.password)
    _set_password(account, payload.password)
    account.invite_token_hash = None
    account.invite_expires_at = None
    services.record_audit_log(db, account.username, "set_password_from_link", "gui_account", account.id, account.username)
    db.commit()
    auth.drop_sessions_for_account(account.id)
    token = auth.open_session(db, account)
    if token is None:
        raise HTTPException(400, "this account was changed just now - ask an admin to send a new link")
    return {"token": token, "role": account.role, "username": account.username}


@router.post("/change-password")
def change_password(
    payload: schemas.GuiChangePasswordIn,
    x_gui_session: str = Header(default=""),
    session: dict = Depends(auth.require_gui_session),
    db: Session = Depends(get_db),
):
    """Any signed-in account changing its own password. Signs out the
    account's other sessions; this one stays signed in."""
    account = db.get(models.GuiAccount, session["account_id"])
    if not account or not account.active:
        raise HTTPException(401, "invalid or expired session")
    if account.sso_only:
        raise HTTPException(400, "this account signs in with single sign-on and has no password")
    candidate = _hash_password(payload.current_password, account.password_salt)
    if not secrets.compare_digest(candidate, account.password_hash):
        raise HTTPException(400, "current password is incorrect")
    _check_password_length(payload.new_password)
    if payload.new_password == payload.current_password:
        raise HTTPException(400, "the new password is the same as the current one")
    _set_password(account, payload.new_password)
    # A pending emailed link would otherwise still let someone set a
    # different password over this one.
    account.invite_token_hash = None
    account.invite_expires_at = None
    services.record_audit_log(db, account.username, "change_own_password", "gui_account", account.id, account.username)
    db.commit()
    auth.drop_sessions_for_account(account.id, keep_token=x_gui_session)
    return {"ok": True}


# ---- Account management (admin-key only — never approver-reachable) ----

@router.get("/accounts", response_model=list[schemas.GuiAccountOut], dependencies=[Depends(require_admin)])
def list_accounts(db: Session = Depends(get_db)):
    return db.query(models.GuiAccount).order_by(models.GuiAccount.created_at).all()


@router.post(
    "/accounts",
    response_model=schemas.GuiAccountOut,
    dependencies=[Depends(require_admin)],
)
def create_account(
    payload: schemas.GuiAccountCreateIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    if payload.role not in VALID_ROLES:
        raise HTTPException(400, f"role must be one of {VALID_ROLES}")
    username = payload.username.strip()
    if not username:
        raise HTTPException(400, "username is required")
    if len(username) > MAX_USERNAME_LENGTH:
        raise HTTPException(400, f"username must be at most {MAX_USERNAME_LENGTH} characters")
    email = (payload.email or "").strip() or None
    if email and not notifications.is_valid_address(email):
        raise HTTPException(400, "that isn't a valid email address")
    if payload.sso_only and payload.password:
        raise HTTPException(400, "a single sign-on account has no password")
    if not payload.password and not email and not payload.sso_only:
        raise HTTPException(400, "enter an email address to send a login link, or set a password")
    if payload.password:
        _check_password_length(payload.password)
    if db.query(models.GuiAccount).filter_by(username=username).first():
        raise HTTPException(400, "that username is already taken")
    _check_email_free(db, email)
    account = models.GuiAccount(username=username, email=email, role=payload.role, active=True)
    if payload.sso_only:
        _make_sso_only(db, account)
    elif payload.password:
        _set_password(account, payload.password)
    else:
        _set_unusable_password(account)
    db.add(account)
    db.flush()
    if payload.sso_only:
        _send_sso_welcome(db, account)
    elif not payload.password:
        # Nothing is committed if the email can't be sent, so the admin can
        # fix the mail settings and simply try again.
        _send_password_link(db, account, new_account=True)
    services.record_audit_log(
        db, actor, "create_account", "gui_account", account.id, account.username,
        detail=f"role={account.role}"
        + (" sso_only" if payload.sso_only else "" if payload.password else " invite_emailed"),
    )
    db.commit()
    db.refresh(account)
    return account


@router.post(
    "/accounts/{account_id}/send-link",
    response_model=schemas.GuiAccountOut,
    dependencies=[Depends(require_admin)],
)
def send_password_link(account_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Email a new set-password link: a resend for an invite that was lost
    or expired, or a reset for someone who forgot their password. Any
    earlier link stops working; an existing password keeps working until
    a new one is set."""
    account = db.get(models.GuiAccount, account_id)
    if not account:
        raise HTTPException(404, "account not found")
    if not account.active:
        raise HTTPException(400, "reactivate this account first")
    if account.sso_only:
        raise HTTPException(400, "this account signs in with single sign-on and has no password")
    has_logged_in_before = account.invite_token_hash is None
    _send_password_link(db, account, new_account=not has_logged_in_before)
    services.record_audit_log(db, actor, "send_password_link", "gui_account", account.id, account.username)
    db.commit()
    db.refresh(account)
    return account


@router.put(
    "/accounts/{account_id}",
    response_model=schemas.GuiAccountOut,
    dependencies=[Depends(require_admin)],
)
def update_account(
    account_id: int,
    payload: schemas.GuiAccountUpdateIn,
    x_gui_session: str = Header(default=""),
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
):
    account = db.get(models.GuiAccount, account_id)
    if not account:
        raise HTTPException(404, "account not found")
    # Sessions are dropped only after the commit: dropped before it, a sign-in
    # landing in between would still see the old row and outlive the change.
    drop_all = False
    drop_others = False
    if payload.active is False:
        _require_another_active_admin(db, account)
    if payload.sso_only and not account.sso_only:
        _require_another_active_admin(db, account)
        _make_sso_only(db, account)
        # Sessions opened with the old password end; an admin switching
        # their own account keeps the one they're using.
        drop_others = True
        services.record_audit_log(db, actor, "set_account_sso_only", "gui_account", account.id, account.username)
    elif payload.sso_only is False and account.sso_only:
        # Still no password until one is set or emailed.
        account.sso_only = False
        _set_unusable_password(account)
        services.record_audit_log(db, actor, "allow_account_password", "gui_account", account.id, account.username)
    if payload.password is not None and account.sso_only:
        raise HTTPException(400, "this account signs in with single sign-on and has no password")
    # A password reset or deactivation must take effect immediately, not
    # whenever her live session happens to expire on its own.
    if payload.password is not None:
        _check_password_length(payload.password)
        _set_password(account, payload.password)
        account.invite_token_hash = None
        account.invite_expires_at = None
        drop_all = True
        services.record_audit_log(db, actor, "reset_account_password", "gui_account", account.id, account.username)
    if payload.active is not None and payload.active != account.active:
        account.active = payload.active
        if not payload.active:
            drop_all = True
        services.record_audit_log(
            db, actor, "reactivate_account" if payload.active else "deactivate_account",
            "gui_account", account.id, account.username,
        )
    db.commit()
    if drop_all or drop_others:
        auth.drop_sessions_for_account(account_id, keep_token="" if drop_all else x_gui_session)
    db.refresh(account)
    return account


@router.delete("/accounts/{account_id}", dependencies=[Depends(require_admin)])
def delete_account(account_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    account = db.get(models.GuiAccount, account_id)
    if not account:
        raise HTTPException(404, "account not found")
    _require_another_active_admin(db, account)
    services.record_audit_log(
        db, actor, "delete_account", "gui_account", account.id, account.username, detail=f"role={account.role}"
    )
    db.delete(account)
    db.commit()
    auth.drop_sessions_for_account(account_id)
    return {"ok": True}


@router.put(
    "/accounts/{account_id}/notifications",
    response_model=schemas.GuiAccountOut,
    dependencies=[Depends(require_admin)],
)
def set_account_notifications(
    account_id: int,
    payload: schemas.NotificationFlagsIn,
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
):
    """The only place email/notification flags are edited - door-access
    cardholders don't have them (they're not people who use this app;
    see schemas.NotificationFlagsIn's docstring)."""
    account = db.get(models.GuiAccount, account_id)
    if not account:
        raise HTTPException(404, "account not found")
    email = (payload.email or "").strip()
    if email and not notifications.is_valid_address(email):
        raise HTTPException(400, "that isn't a valid email address")
    wants_any = any(
        [payload.notify_controller, payload.notify_blocked, payload.notify_group,
         payload.notify_lockdown, payload.notify_certificate, payload.notify_door_propped,
         payload.notify_provisioning_updates, payload.notify_lost_credential, payload.notify_access_review]
    )
    if wants_any and not email:
        raise HTTPException(400, "enter an email address before choosing notifications")
    _check_email_free(db, email, account.id)
    if account.sso_only:
        _check_sso_email(db, email)
    if (email or "").lower() != (account.email or "").lower():
        account.invite_expires_at = None  # a link sent to the old address stops working
    account.email = email or None
    account.notify_controller = payload.notify_controller
    account.notify_blocked = payload.notify_blocked
    account.notify_group = payload.notify_group
    account.notify_lockdown = payload.notify_lockdown
    account.notify_certificate = payload.notify_certificate
    account.notify_door_propped = payload.notify_door_propped
    account.notify_provisioning_updates = payload.notify_provisioning_updates
    account.notify_lost_credential = payload.notify_lost_credential
    account.notify_access_review = payload.notify_access_review
    services.record_audit_log(
        db, actor, "update_account_notifications", "gui_account", account.id, account.username,
        detail=f"email={'set' if email else 'none'} controller={payload.notify_controller} blocked={payload.notify_blocked} "
               f"group={payload.notify_group} lockdown={payload.notify_lockdown} certificate={payload.notify_certificate} "
               f"door_propped={payload.notify_door_propped} provisioning_updates={payload.notify_provisioning_updates} "
               f"lost_credential={payload.notify_lost_credential} "
               f"access_review={payload.notify_access_review}",
    )
    db.commit()
    db.refresh(account)
    return account
