
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import models, notifications, schemas, services
from ..auth import get_actor, require_admin
from ..database import get_db
from ..clock import utcnow

router = APIRouter(prefix="/api/admin/notifications", tags=["notifications"])


def _get_settings(db: Session) -> models.SmtpSettings:
    settings = db.get(models.SmtpSettings, 1)
    if not settings:
        settings = models.SmtpSettings(id=1, enabled=False, port=25, security="none", verify_tls=True,
                                       offline_grace_minutes=10)
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


def _out(settings: models.SmtpSettings) -> schemas.SmtpSettingsOut:
    return schemas.SmtpSettingsOut(
        enabled=settings.enabled,
        host=settings.host,
        port=settings.port,
        security=settings.security,
        username=settings.username,
        password_set=bool(settings.password),
        verify_tls=settings.verify_tls,
        from_address=settings.from_address,
        offline_grace_minutes=settings.offline_grace_minutes,
        gui_url=settings.gui_url,
        updated_at=settings.updated_at,
    )


@router.get("/settings", response_model=schemas.SmtpSettingsOut, dependencies=[Depends(require_admin)])
def get_settings(db: Session = Depends(get_db)):
    return _out(_get_settings(db))


@router.put("/settings", response_model=schemas.SmtpSettingsOut, dependencies=[Depends(require_admin)])
def update_settings(payload: schemas.SmtpSettingsIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    if payload.security not in ("none", "starttls", "ssl"):
        raise HTTPException(400, "security must be none, starttls or ssl")
    if not (1 <= payload.port <= 65535):
        raise HTTPException(400, "port must be between 1 and 65535")
    if not (1 <= payload.offline_grace_minutes <= 1440):
        raise HTTPException(400, "offline grace period must be between 1 and 1440 minutes")
    host = (payload.host or "").strip()
    if host and any(c.isspace() or c in "/\\" for c in host):
        raise HTTPException(400, "SMTP server must be a hostname or IP address (no spaces or slashes)")
    from_address = (payload.from_address or "").strip()
    if from_address and not notifications.is_valid_address(from_address):
        raise HTTPException(400, "the 'From' address isn't a valid email address")
    if payload.enabled and not (host and from_address):
        raise HTTPException(400, "to turn notifications on, set the SMTP server and a 'From' address")
    gui_url = (payload.gui_url or "").strip().rstrip("/")
    if gui_url and not (gui_url.startswith("http://") or gui_url.startswith("https://")):
        raise HTTPException(400, "the GUI URL must start with http:// or https://")

    settings = _get_settings(db)
    username = (payload.username or "").strip() or None
    keeping_password = bool(settings.password) and not payload.password and not payload.clear_password
    retargeted = (
        (host or None) != settings.host
        or payload.port != settings.port
        or username != settings.username
        or (payload.security == "none" and settings.security != "none")
        or (not payload.verify_tls and settings.verify_tls)
    )
    if keeping_password and retargeted:
        # The stored password is write-only; keeping it while pointing it
        # somewhere new (or less protected) would let the next Test email
        # hand it to a server the caller controls.
        raise HTTPException(
            400,
            "re-enter the SMTP password when changing the server, port, username, or weakening its security",
        )
    settings.enabled = payload.enabled
    settings.host = host or None
    settings.port = payload.port
    settings.security = payload.security
    settings.username = username
    if payload.clear_password:
        settings.password = None
    elif payload.password:
        settings.password = payload.password
    settings.verify_tls = payload.verify_tls
    settings.from_address = from_address or None
    settings.offline_grace_minutes = payload.offline_grace_minutes
    settings.gui_url = gui_url or None
    settings.updated_at = utcnow()
    services.record_audit_log(
        db, actor, "update_notification_settings", "smtp_settings",
        detail=f"enabled={payload.enabled} host={host or '-'}",
    )
    db.commit()
    db.refresh(settings)
    return _out(settings)


@router.post("/test", response_model=schemas.SmtpTestOut, dependencies=[Depends(require_admin)])
def send_test(payload: schemas.SmtpTestIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Sends one real email using the SAVED settings (whether or not
    notifications are switched on - setting it up has to be testable
    first) and reports exactly what happened, synchronously."""
    settings = _get_settings(db)
    recipients = notifications.parse_recipients(payload.to)
    if not recipients:
        return schemas.SmtpTestOut(ok=False, message="That isn't a valid email address.")
    body = (
        f"This is a test email from the Door Access system.\n\nRequested by: {actor}\n"
        "If you can read this, email notifications are set up correctly."
    )
    if settings.gui_url:
        body += "\n\nOpen the Door Access GUI: " + settings.gui_url
    try:
        notifications.send_email(settings, recipients, "[Door Access] Test email", body)
    except notifications.NotificationError as exc:
        return schemas.SmtpTestOut(ok=False, message=str(exc))
    return schemas.SmtpTestOut(ok=True, message="Sent to " + ", ".join(recipients) + ".")
