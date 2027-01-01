import datetime
import logging
import os
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from .. import models, schemas
from ..auth import secret_equals
from ..database import get_db
from ..clock import utcnow

logger = logging.getLogger("provision")

router = APIRouter(prefix="/api/provision", tags=["provision"])

# Treats claim secrets as abandoned after 2 minutes if the api_key was never
# delivered. This duration exceeds the device's ~5.5s announce retry cadence,
# ensuring it only triggers when the initial response carrying the secret was
# genuinely lost. Once api_key_delivered_at is set, this rule no longer
# applies.
CLAIM_SECRET_STALE_AFTER = datetime.timedelta(minutes=2)

# Every board shares the provisioning key, so anyone holding it could
# otherwise fill the database with made-up controllers.
MAX_UNCLAIMED = 50

PROVISION_KEY = os.environ.get("PROVISION_KEY", "changeme-provision")
if PROVISION_KEY.strip() in ("", "changeme-provision"):
    # See admin.py's matching check on ADMIN_API_KEY — same reasoning:
    # this key is shipped inside every controller's compiled firmware,
    # so a placeholder value being reachable from the network is worse
    # than refusing to start.
    raise RuntimeError(
        "PROVISION_KEY is not set to a real value (still the 'changeme-provision' "
        "placeholder) - set a real secret in .env before starting the backend."
    )


def active_provision_key(settings: models.FirmwareSettings | None) -> str:
    """The env var is only ever the *initial* value — an admin can rotate
    it from Settings (routers/firmware.py's rotate_provision_key()),
    which stores the new value on FirmwareSettings instead of touching
    .env, so rotation needs no container restart. NULL override = still
    on the original env-var value."""
    if settings and settings.provision_key_override:
        return settings.provision_key_override
    return PROVISION_KEY


def require_provision_key(x_provision_key: str = Header(default=""), db: Session = Depends(get_db)):
    settings = db.get(models.FirmwareSettings, 1)
    if not secret_equals(x_provision_key, active_provision_key(settings)):
        raise HTTPException(status_code=401, detail="invalid provisioning key")


@router.post(
    "/announce",
    response_model=schemas.AnnounceOut,
    dependencies=[Depends(require_provision_key)],
)
def announce(payload: schemas.AnnounceIn, db: Session = Depends(get_db)):
    """Called repeatedly by a board with no API key. Creates an unclaimed
    Controller row on first contact and reports whether an admin has claimed
    it; if so, returns the door slug and the API key made at claim time.

    The key goes only to a board that echoes its claim_secret, and is repeated
    only until it is first used, in case the reply was lost: every board shares
    PROVISION_KEY and MAC addresses are easy to find.
    """
    controller = db.query(models.Controller).filter_by(mac_address=payload.mac_address).first()
    if not controller:
        if db.query(models.Controller).filter(models.Controller.api_key.is_(None)).count() >= MAX_UNCLAIMED:
            logger.warning("refused new controller %s: %d are already unclaimed", payload.mac_address, MAX_UNCLAIMED)
            raise HTTPException(429, "too many unclaimed controllers - claim or delete some first")
        controller = models.Controller(mac_address=payload.mac_address)
        db.add(controller)

    if controller.api_key is None:
        # Unclaimed only. Once claimed, version and last_seen come from
        # authenticated device requests, not from holders of the shared
        # provision key. Prevents anyone with PROVISION_KEY from falsifying a
        # claimed controller's last_seen timestamp.
        controller.firmware_version = payload.firmware_version
        controller.last_seen = utcnow()
    db.commit()

    # Re-fetch with a row lock for the claim_secret and api_key delivery
    # checks below — without it, two concurrent announces for the same
    # MAC could both observe a NULL claim_secret or api_key_delivered_at
    # before either commits, and both walk away with the secret or key.
    controller = db.query(models.Controller).filter_by(id=controller.id).with_for_update().one()

    issued_secret = None
    secret_ok = False
    stale = (
        controller.claim_secret is not None
        and controller.api_key_delivered_at is None
        and controller.claim_secret_issued_at is not None
        and utcnow() - controller.claim_secret_issued_at > CLAIM_SECRET_STALE_AFTER
    )
    if controller.claim_secret is None or stale:
        # Handle first contact for new MACs, previously claimed rows, or stale
        # secrets (no correct echo for CLAIM_SECRET_STALE_AFTER).
        # Staleness is defined by lack of correct echo, not issuance time, to
        # prevent attackers polling every 2 minutes from getting fresh secrets
        # while the real device is still active.
        # Every subsequent call must echo the winning secret correctly before
        # this endpoint issues the real api_key.
        controller.claim_secret = secrets.token_hex(16)
        controller.claim_secret_issued_at = utcnow()
        issued_secret = controller.claim_secret
    else:
        secret_ok = secret_equals(payload.claim_secret or "", controller.claim_secret)
        if secret_ok and controller.api_key_delivered_at is None:
            # Stale means no correct echo for CLAIM_SECRET_STALE_AFTER, not
            # minted that long ago. Prevents attackers polling a MAC from
            # getting a fresh secret while the real device is still active. A
            # device that keeps echoing never goes stale.
            controller.claim_secret_issued_at = utcnow()

    door = controller.primary_door
    # "" and not None when withheld: older firmware reads JSON null as the text
    # "null" and saves that as its key.
    api_key_to_return = ""
    delivered_at = controller.api_key_delivered_at
    # Once claimed, only requests made with the key move last_seen.
    key_used = delivered_at is not None and controller.last_seen is not None and controller.last_seen >= delivered_at
    if door and controller.api_key and secret_ok and not key_used:
        controller.api_key_delivered_at = delivered_at or utcnow()
        api_key_to_return = controller.api_key
    db.commit()

    if door and controller.api_key:
        return schemas.AnnounceOut(
            claimed=True,
            door_slug=door.slug,
            unlock_seconds=door.unlock_seconds,
            api_key=api_key_to_return,
            reader_type=controller.reader_type,
            claim_secret=issued_secret,
        )
    return schemas.AnnounceOut(claimed=False, claim_secret=issued_secret)
