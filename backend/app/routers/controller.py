import datetime
import logging
import os
import re

from fastapi import APIRouter, Depends, HTTPException, Header
from fastapi.responses import FileResponse, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, mqtt_auth, notifications, schemas, services
from ..database import get_db
from .wave import camera_link_for_door, create_denial_bookmark
from ..clock import utcnow

router = APIRouter(prefix="/api/controller", tags=["controller"])
logger = logging.getLogger(__name__)

OTA_DIR = "/output"  # one firmware-<version>.bin per build, made by firmware-builder

# These headers are just version-string labels for the GUI, not
# anything with a legitimate reason to be long — a compromised device
# (already holding a valid api_key) sending an oversized value would
# otherwise bloat the DB indefinitely with no functional benefit.
MAX_VERSION_HEADER_LEN = 128


def _parse_health_int(value: str) -> int | None:
    """Best-effort: a malformed or missing header (older firmware that
    predates these three, or the OTA binary download's deliberately
    minimal headers) just leaves the stored value as it was, same as
    last_failed_ota_version below - never raises."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    # Outside the INTEGER column's range the whole request would fail.
    return number if -(2**31) <= number < 2**31 else None


def _parse_health_float(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def authenticate_controller(
    x_api_key: str = Header(default=""),
    x_firmware_version: str = Header(default=""),
    x_last_failed_ota_version: str = Header(default=""),
    x_free_heap: str = Header(default=""),
    x_largest_free_block: str = Header(default=""),
    x_uptime_seconds: str = Header(default=""),
    x_wifi_hostname: str = Header(default=""),
    x_wifi_rssi: str = Header(default=""),
    x_reset_reason: str = Header(default=""),
    x_wifi_tx_power_dbm: str = Header(default=""),
    x_wifi_country: str = Header(default=""),
    db: Session = Depends(get_db),
) -> models.Controller:
    controller = db.query(models.Controller).filter_by(api_key=x_api_key).first()
    if not controller:
        raise HTTPException(status_code=401, detail="invalid controller API key")
    controller.last_seen = utcnow()

    # Plain live state, unlike firmware_version below - overwritten every
    # request, no confirm-on-repeat bookkeeping needed (see
    # models.Controller's comment on these three columns).
    free_heap = _parse_health_int(x_free_heap)
    if free_heap is not None:
        controller.free_heap_bytes = free_heap
    largest_free_block = _parse_health_int(x_largest_free_block)
    if largest_free_block is not None:
        controller.largest_free_block_bytes = largest_free_block
    uptime_seconds = _parse_health_int(x_uptime_seconds)
    wifi_rssi = _parse_health_int(x_wifi_rssi)
    # 0 is what WiFi.RSSI() returns when the radio has no reading.
    if wifi_rssi is not None and -127 <= wifi_rssi < 0:
        controller.wifi_rssi_dbm = wifi_rssi
    if x_reset_reason:
        controller.reset_reason = x_reset_reason[:32]
    wifi_tx_power = _parse_health_float(x_wifi_tx_power_dbm)
    # The range also rules out nan/inf, which would break the controllers list
    # (not representable in JSON).
    if wifi_tx_power is not None and -20 <= wifi_tx_power <= 30:
        controller.wifi_tx_power_dbm = wifi_tx_power
    wifi_country = x_wifi_country.strip()
    if re.fullmatch(r"[A-Za-z0-9]{2}", wifi_country):
        controller.wifi_country = wifi_country.upper()
    if uptime_seconds is not None:
        # Uptime going backwards means the board restarted since its last report.
        if controller.uptime_seconds is not None and uptime_seconds < controller.uptime_seconds:
            logger.info(
                "controller %s restarted: reason=%s rssi=%s previous_uptime=%ss",
                controller.id, controller.reset_reason or "unknown",
                controller.wifi_rssi_dbm, controller.uptime_seconds,
            )
        controller.uptime_seconds = uptime_seconds
    if x_wifi_hostname:
        controller.wifi_hostname = x_wifi_hostname[:MAX_VERSION_HEADER_LEN]

    new_firmware_version = x_firmware_version[:MAX_VERSION_HEADER_LEN] if x_firmware_version else None
    new_failed_version = (
        x_last_failed_ota_version[:MAX_VERSION_HEADER_LEN] if x_last_failed_ota_version else None
    )
    # door may be None (unclaimed relay), in which case there's nothing
    # to attribute an event to - skip logging but still keep
    # firmware_version live for the GUI.
    door = controller.primary_door
    if door and new_firmware_version:
        if new_firmware_version != controller.firmware_version:
            if new_firmware_version == controller.pending_firmware_version:
                # Reported on a SECOND separate request now - confirmed
                # stable. A single sighting isn't trustworthy: it could be
                # the very first post-OTA request before the device has
                # actually confirmed itself healthy (confirmOtaHealthy()),
                # or - after a self-triggered revert - just the old
                # version reappearing, which must never be logged as a
                # fresh "success". See models.Controller.pending_firmware_version.
                services.record_controller_event(db, door.id, "ota_success", new_firmware_version)
                controller.firmware_version = new_firmware_version
                controller.pending_firmware_version = None
            else:
                controller.pending_firmware_version = new_firmware_version
        else:
            # Matches what's already confirmed - nothing changed, or a
            # revert landed back on it; clear any stale pending version
            # from an update attempt that clearly didn't stick.
            controller.pending_firmware_version = None
    elif new_firmware_version:
        # No door to attribute an event to - nothing ever gets logged for
        # this controller either way, so just keep the GUI-facing value
        # live with no confirm-on-repeat bookkeeping needed.
        controller.firmware_version = new_firmware_version

    if door and new_failed_version and new_failed_version != controller.last_failed_ota_version:
        services.record_controller_event(db, door.id, "ota_failed", new_failed_version)
    # Only a real reported value updates this - a request that simply
    # omits the header (e.g. the OTA binary download itself) must never
    # silently null it out, or the next real failure looks "new" again
    # and double-logs ota_failed for what's actually the same failure.
    if new_failed_version:
        controller.last_failed_ota_version = new_failed_version

    db.commit()
    return controller


# Older than this, Mist's reading of how well the AP hears a board isn't
# sent at all: the board then decides from its own signal reading alone.
AP_SIGNAL_MAX_AGE_S = 30 * 60


def ap_signal_for_poll(controller: models.Controller, now: datetime.datetime):
    """(rssi, age in seconds) of Mist's reading of how well the AP hears this
    controller, or (None, None) when there is no recent one."""
    if controller.mist_rssi_dbm is None or controller.mist_rssi_at is None:
        return None, None
    age = int((now - controller.mist_rssi_at).total_seconds())
    if age < 0:
        age = 0
    if age > AP_SIGNAL_MAX_AGE_S:
        return None, None
    return controller.mist_rssi_dbm, age


@router.get("/allowlist", response_model=schemas.AllowlistOut)
def get_allowlist(
    controller: models.Controller = Depends(authenticate_controller),
    db: Session = Depends(get_db),
):
    """The allow-list itself. The MQTT allowlist topic only carries a
    "something changed" trigger; a controller fetches the real list here,
    on that trigger, at boot and every 20 minutes. Also the device's one
    and only channel for learning about a new firmware version — see
    _firmware_offer() and /firmware/bin below."""
    door = controller.primary_door
    if not door:
        raise HTTPException(404, "this controller's relay 0 isn't assigned to a door")
    card_numbers = services.compute_allowlist(db, door)
    controller.allowlist_fetched_at = utcnow()
    db.commit()
    firmware_settings = db.get(models.FirmwareSettings, 1)
    app_settings = db.get(models.AppSettings, 1)
    offer = _firmware_offer(firmware_settings, controller)
    ap_rssi, ap_rssi_age_s = ap_signal_for_poll(controller, utcnow())
    return schemas.AllowlistOut(
        door_slug=door.slug,
        door_name=door.name,
        unlock_seconds=door.unlock_seconds,
        propped_alert_seconds=(app_settings.default_propped_alert_minutes if app_settings else 1) * 60,
        wifi_tx_power=controller.wifi_tx_power_setting or "auto",
        ap_rssi=ap_rssi,
        ap_rssi_age_s=ap_rssi_age_s,
        card_numbers=card_numbers,
        blocked_numbers=services.compute_blocked_numbers(db, card_numbers),
        lockdown_override=services.compute_lockdown_override(db, card_numbers),
        latest_firmware_version=offer[0],
        latest_firmware_sha256=offer[1],
        latest_firmware_signature=offer[2],
    )


def _offers_candidate(firmware_settings, controller) -> bool:
    """One rule for both the offered hash and the file served: if they
    disagreed the board would fail verification and blacklist that version."""
    return bool(controller.ota_channel == "candidate" and firmware_settings and firmware_settings.candidate_sha256)


def _firmware_offer(firmware_settings, controller):
    """(version, sha256, signature) this controller is offered. A controller
    on the "candidate" channel gets the unreleased build when one exists;
    everyone else gets the released one. The device still refuses anything
    older than what it's running, so a test-channel board isn't downgraded
    when it later falls back to the release channel."""
    if firmware_settings is None:
        return None, None, None
    if _offers_candidate(firmware_settings, controller):
        return (
            firmware_settings.candidate_version,
            firmware_settings.candidate_sha256,
            firmware_settings.candidate_signature,
        )
    return (
        firmware_settings.latest_version,
        firmware_settings.latest_sha256,
        firmware_settings.latest_signature,
    )


@router.get("/mqtt-credentials")
def get_mqtt_credentials(controller: models.Controller = Depends(authenticate_controller)):
    """This controller's own MQTT login. Fetched over the TLS-protected
    REST channel (authenticated by its per-device API key) instead of
    being baked into the firmware image - see mqtt_auth.py. The broker only
    lets this login touch this controller's own door topics."""
    password = mqtt_auth.device_password(controller)
    if not password:
        raise HTTPException(503, "MQTT device credentials aren't available on this server")
    return {"username": mqtt_auth.device_username(controller), "password": password}


@router.get("/firmware/bin")
def get_firmware_bin(
    controller: models.Controller = Depends(authenticate_controller),
    range_header: str = Header(default="", alias="Range"),
    db: Session = Depends(get_db),
):
    """Raw app-only OTA image. Supports only Range: bytes=N- for resumable
    downloads. Device verifies SHA-256 and signature before flashing,
    rejecting files that change between requests.
    """
    version = _firmware_offer(db.get(models.FirmwareSettings, 1), controller)[0]
    path = os.path.join(OTA_DIR, f"firmware-{version}.bin")
    if not version or not os.path.exists(path):
        raise HTTPException(404, "no firmware build available yet")
    match = re.fullmatch(r"bytes=(\d{1,10})-", range_header.strip())
    if not match:
        return FileResponse(path, media_type="application/octet-stream")
    size = os.path.getsize(path)
    start = int(match.group(1))
    if start >= size:
        raise HTTPException(416, "range starts past the end of the image", headers={"Content-Range": f"bytes */{size}"})
    with open(path, "rb") as f:
        f.seek(start)
        body = f.read()
    return Response(
        content=body,
        status_code=206,
        media_type="application/octet-stream",
        headers={"Content-Range": f"bytes {start}-{size - 1}/{size}", "Accept-Ranges": "bytes"},
    )


def _trusted_occurred_at(occurred_at: datetime.datetime) -> datetime.datetime:
    """A controller with no real clock (NTP unreachable, or firmware that
    predates time sync) reports 0 / seconds-since-boot, i.e. a date in
    1970. That is "unknown", not a real time - use when the event arrived
    instead of storing a bogus 1970 timestamp (which also breaks the
    WaveSync camera deep link, keyed off this value)."""
    if occurred_at.tzinfo is not None:
        # Stored times are naive UTC; don't leave the conversion to the DB session.
        occurred_at = occurred_at.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    now = utcnow()
    if occurred_at.year < 2020 or occurred_at > now + datetime.timedelta(days=1):
        return now
    return occurred_at


def _maybe_notify_group_activity(
    cardholder: models.Cardholder | None, door: models.Door, event, camera_url: str | None
) -> None:
    """A swipe by a member of a group whose 'notify on activity' switch is
    on. Real badge values only (the synthetic remote-unlock/hold strings
    match no credential, so they fall out naturally). Never raises. Takes
    the already-resolved cardholder (see post_events()) rather than doing
    its own lookup - it and the denial notification both need the same
    one, no reason to query twice."""
    try:
        if cardholder is None:
            return
        flagged = [g.name for g in cardholder.groups if g.notify_activity]
        if flagged:
            notifications.group_activity(cardholder.name, flagged, door.label, event.granted, camera_url=camera_url)
    except Exception:
        logger.exception("group activity notification failed")


@router.post("/events")
def post_events(
    payload: schemas.EventBatchIn,
    controller: models.Controller = Depends(authenticate_controller),
    db: Session = Depends(get_db),
):
    """Accepts a batch so a controller flushing its offline queue can
    send everything it stored while the network was down in one call.
    device_event_id + door_id is unique, so re-sending an event that
    already landed (e.g. after a flaky ack) is a harmless no-op."""
    door = controller.primary_door
    if not door:
        raise HTTPException(404, "this controller's relay 0 isn't assigned to a door")
    stored = 0
    # Facility-code observations only count for credentials this door
    # actually admits, so one controller can't rewrite hints for
    # cardholders at other doors.
    door_allowlist = set(services.compute_allowlist(db, door))
    for event in payload.events:
        if event.granted:
            services.record_observed_facility_code(db, event.card_number, allowed_values=door_allowlist)
        # The firmware has no idea a credential is marked lost - it's just
        # not on the cached allow-list, same as any other unrecognized
        # card - so a plain denial carries no detail of its own. Label it
        # here, for display, only when the firmware didn't already give a
        # more specific reason (e.g. "lockdown", which during a lockdown
        # is the real reason regardless of whether the card is also lost -
        # see Credential.is_lost's own comment).
        lost_credential = services.lost_credential_for_card(db, event.card_number)
        detail = event.detail
        if lost_credential is not None and not event.granted and not detail:
            detail = "lost_credential"
        record = models.AccessEvent(
            door_id=door.id,
            card_number=event.card_number,
            granted=event.granted,
            device_event_id=event.device_event_id,
            occurred_at=_trusted_occurred_at(event.occurred_at),
            detail=detail,
        )
        db.add(record)
        try:
            db.commit()
            stored += 1
        except IntegrityError:
            db.rollback()  # duplicate device_event_id — already have it
            continue
        # Computed once per event and reused by both notification hooks
        # below (a denied swipe by a flagged group member fires both) -
        # cheap, no network call (see camera_link_for_door()'s docstring).
        camera_url = camera_link_for_door(db, door, record.occurred_at)
        # Resolved regardless of active/inactive - cardholder_for_card()
        # matches by credential value alone, so a denied swipe by someone
        # already deactivated (see cardholder_provisioning.py's "inactive"
        # pending kind) still identifies who it was, not just the raw card
        # number. The Events tab already does this same lookup for every
        # row; this is what lets the email say the same thing.
        cardholder = services.cardholder_for_card(db, event.card_number)
        _maybe_notify_group_activity(cardholder, door, event, camera_url)
        if event.granted and event.detail == "lockdown_override":
            # The firmware let an emergency services credential through a
            # lockdown (services.compute_lockdown_override()). Every one is
            # emailed to the lockdown subscribers.
            notifications.emergency_lockdown_entry(
                door.label, event.card_number,
                cardholder_name=cardholder.name if cardholder else None, camera_url=camera_url,
            )
        if lost_credential is not None:
            # Fires regardless of granted/denied and regardless of
            # notify_blocked - a lost credential being used at all is the
            # thing worth knowing about (see Credential.is_lost's comment).
            lost_owner = db.get(models.Cardholder, lost_credential.cardholder_id)
            notifications.lost_credential_used(
                door.label, event.card_number, event.granted,
                cardholder_name=lost_owner.name if lost_owner else None,
                camera_url=camera_url,
            )
        if not event.granted and event.detail not in notifications.READER_NOISE_DETAILS:
            # Denials only, not every swipe - see the comment on
            # create_denial_bookmark() in routers/wave.py for why. Only
            # for a newly-stored event, not a duplicate flush of one
            # already bookmarked the first time it landed.
            create_denial_bookmark(db, door, record)
            notifications.access_denied(
                door.label, event.card_number, detail,
                cardholder_name=cardholder.name if cardholder else None,
                cardholder_inactive=bool(cardholder and not cardholder.active),
                camera_url=camera_url,
            )
    return {"stored": stored, "received": len(payload.events)}
