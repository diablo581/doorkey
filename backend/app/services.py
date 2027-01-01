import asyncio
import datetime
import logging
import re
import time
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from . import link_diag, models, mqtt_auth, mqtt_client, notifications, schemas
from .database import SessionLocal
from .routers import mist as mist_router
from .clock import utcnow

# One name for everything in this module - the messages say which loop.
logger = logging.getLogger("services")
schedule_logger = logging.getLogger("schedule")

# Matches the facilityCode-cardNumber format a real card/PIN swipe
# reports (see main.cpp) — never matches the synthetic strings
# ("remote-unlock", "hold-open-start"/"-end") admin-triggered actions
# report, so those are harmlessly skipped by record_observed_facility_code.
CARD_EVENT_PATTERN = re.compile(r"^(\d+)-(\d+)$")

# A keypad PIN entry always reports this facility code (main.cpp's
# PIN_FACILITY_CODE, and the webgui's own badge/PIN auto-fill convention -
# see the "99-" literals in index.html) — never a real badge's actual
# facility code. record_observed_facility_code() must never treat a "99"
# reading as a discovered badge facility code (see its own bug note below).
PIN_FACILITY_CODE = "99"

_SLUG_CHARS = re.compile(r"[^a-z0-9]+")


def slugify(value: str) -> str:
    """Lowercase, non-alnum runs collapsed to one '-', no leading/trailing
    '-'. Always matches mqtt_auth.is_safe_slug()'s pattern by construction
    (starts with the result of strip("-"), so never starts with '-')."""
    return _SLUG_CHARS.sub("-", value.lower()).strip("-")


def door_slug_for(name: str, location: Optional[str]) -> Optional[str]:
    """Derive slug from name and location to avoid collisions between doors with
    the same name at different sites. Return None if name has no letters or
    digits. Truncate to 63 characters.
    """
    name_part = slugify(name)
    if not name_part:
        return None
    loc_part = slugify(location) if location else ""
    slug = f"{loc_part}-{name_part}" if loc_part else name_part
    return slug[:63]


def record_observed_facility_code(
    db: Session, card_number_field: str, allowed_values: Optional[set] = None
) -> None:
    """Every real swipe reports its true facilityCode-cardNumber
    regardless of which matching mode granted/denied it (see
    isCardAllowed() in main.cpp) — this records that facility code
    against any credential whose value matches by number, so a
    leniently-matched (bare-number) credential's real facility code
    becomes visible in the GUI over time, without ever needing to
    physically re-scan the card."""
    m = CARD_EVENT_PATTERN.match(card_number_field)
    if not m:
        return
    facility_code, number = m.group(1), m.group(2)
    # A PIN's facility code is always 99, which is not a real badge facility
    # code. Prevents overwriting a badge's observed_facility_code with 99 when
    # a PIN is entered immediately after a badge scan.
    if facility_code == PIN_FACILITY_CODE:
        return
    # type == "badge" only: a linked PIN commonly shares the same
    # trailing number as its badge (see webgui's badge/PIN auto-fill),
    # but a PIN's facility code is already fixed/known by convention
    # (99) — this is for discovering an unknown *badge* facility code.
    matches = (
        db.query(models.Credential)
        .filter(models.Credential.type == "badge", models.Credential.value.in_([card_number_field, number]))
        .all()
    )
    # The exact card is on file, so the swipe says nothing about a bare one.
    if len(matches) != 1 or "-" in matches[0].value:
        return
    credential = matches[0]
    if allowed_values is not None and credential.value not in allowed_values:
        return
    if credential.observed_facility_code != facility_code:
        credential.observed_facility_code = facility_code


def cardholder_for_card(db: Session, card_number_field: str) -> Optional[models.Cardholder]:
    """Owner of a swiped value, or None if it isn't on file."""
    credential = credential_for_card(db, card_number_field)
    return db.get(models.Cardholder, credential.cardholder_id) if credential else None


def credential_for_card(db: Session, card_number_field: str) -> Optional[models.Credential]:
    """The credential a swipe belongs to: the exact card if it is on file, else
    a bare number, which stands for every facility code nobody else has."""
    m = CARD_EVENT_PATTERN.match(card_number_field)
    candidates = [card_number_field] + ([m.group(2)] if m else [])
    found = {c.value: c for c in db.query(models.Credential).filter(models.Credential.value.in_(candidates))}
    return next((found[v] for v in candidates if v in found), None)


def lost_credential_for_card(db: Session, card_number_field: str) -> Optional[models.Credential]:
    """Returns the specific is_lost credential that matched, if any. Used by
    routers/controller.py's post_events() to decide whether a swipe/scan needs
    the mandatory lost-credential email, which fires regardless of whether the
    door granted or denied it."""
    credential = credential_for_card(db, card_number_field)
    return credential if credential is not None and credential.is_lost else None


def record_controller_event(db: Session, door_id: int, event_type: str, detail: Optional[str] = None) -> None:
    """Queues a ControllerEvent row — does not commit; caller is
    expected to be inside its own transaction already (see
    mqtt_client.py's status subscriber, controller.py's
    authenticate_controller, and services.py's own heap_watch_loop)."""
    db.add(models.ControllerEvent(door_id=door_id, event_type=event_type, detail=detail))
    # Email hooks (best-effort, queued - see notifications.py). Manual
    # lockdown start/end are announced from the admin endpoint instead,
    # where the acting admin is known; only the automatic expiry lands here.
    if event_type in ("ota_failed", "ota_success", "lockdown_end", "controller_auto_restart"):
        door = db.get(models.Door, door_id)
        if door is not None:
            if event_type == "ota_failed":
                notifications.firmware_update_failed(door.label, detail or "unknown")
            elif event_type == "ota_success":
                notifications.firmware_updated(door.label, detail or "the latest")
            elif event_type == "controller_auto_restart":
                notifications.controller_auto_restarted(door.label, detail or "?")
            elif detail == "auto-expired":
                notifications.lockdown_ended(door.location or door.name, "", "ended automatically (its time ran out)")


# "<cardNumber>" (lenient) or "<facilityCode>-<cardNumber>" (strict) - the
# only shapes the firmware's isCardAllowed() understands. Anything else
# either can never match or, in older firmware, parsed to card 0.
_CREDENTIAL_VALUE = re.compile(r"\d{1,10}(-\d{1,10})?")
CREDENTIAL_VALUE_HELP = "a credential must be a card number (e.g. 4821) or facilityCode-cardNumber (e.g. 12-4821), digits only"


def is_valid_credential_value(value: Optional[str]) -> bool:
    return bool(value) and bool(_CREDENTIAL_VALUE.fullmatch(value))


def clean_credential_value(value: Optional[str]) -> Optional[str]:
    """As the firmware writes it, or None if it isn't a card number. The
    controller compares "facility-card" as text and never pads with zeros, so
    "01-04821" has to be stored as "1-4821"."""
    value = (value or "").strip()
    if not is_valid_credential_value(value):
        return None
    return "-".join(str(int(part)) for part in value.split("-"))


def record_audit_log(
    db: Session,
    actor: str,
    action: str,
    target_type: Optional[str] = None,
    target_id: Optional[object] = None,
    target_label: Optional[str] = None,
    detail: Optional[str] = None,
) -> None:
    """Queues an AuditLogEntry row without committing; call sites must commit
    alongside this call. target_id is cast to str to accommodate location
    names in the same column as real row IDs.
    """
    db.add(
        models.AuditLogEntry(
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=str(target_id) if target_id is not None else None,
            target_label=target_label,
            detail=detail,
        )
    )


HOLD_CHECK_INTERVAL_S = 15
SCHEDULE_CHECK_INTERVAL_S = 60

# Weekly schedule stored as a 672-char string: 7 days (Monday first) x
# 96 slots/day (15-minute increments), '1' = allowed, '0' = not. NULL
# on a Group/Cardholder means no restriction. See schedule_allows() below.
SLOTS_PER_DAY = 96
SCHEDULE_LENGTH = SLOTS_PER_DAY * 7

_last_published: dict[str, list[str]] = {}


def get_timezone(db: Session) -> ZoneInfo:
    settings = db.get(models.AppSettings, 1)
    tz_name = (settings.timezone if settings else None) or "UTC"
    try:
        return ZoneInfo(tz_name)
    except Exception:
        logger.warning("Invalid configured timezone %r, falling back to UTC", tz_name)
        return ZoneInfo("UTC")


def schedule_allows(schedule: Optional[str], now: datetime.datetime) -> bool:
    """now must be timezone-aware, in the deployment's configured
    timezone (see get_timezone). Malformed schedule data (wrong
    length) fails closed — denies — rather than risk silently granting
    access from corrupted state; the admin endpoints that write
    schedule strings validate length/content before saving, so this
    should never actually trigger in normal operation."""
    if not schedule:
        return True
    if len(schedule) != SCHEDULE_LENGTH:
        return False
    slot = now.weekday() * SLOTS_PER_DAY + (now.hour * 4 + now.minute // 15)
    return schedule[slot] == "1"


def compute_allowlists(db: Session, doors: list[models.Door]) -> dict[int, list[str]]:
    """Door id -> every credential value that door admits right now: every
    credential of an active cardholder whose tags open the door (tag_access.py),
    at a moment their time allows, with the credential neither expired nor lost,
    and the person's own end date (Cardholder.access_until) not passed.

    Groups only set time ("Work Hours", "All Day Everyday"): a person is
    allowed when any of their groups' schedules allows it (a group with no
    schedule = always); someone in no group has no group time limit. Their own
    schedule narrows that further. And a door some job gives only during its
    job time group (models.JobCodeTimeGroup) is on the list only while one of
    the person's ways in to that door is open (tag_access.py).

    It reads what is committed or flushed, so callers publish after their
    commit. The number of queries doesn't depend on the number of doors.
    """
    from . import tag_access  # tag_access imports nothing from here, but keep it local

    now = datetime.datetime.now(get_timezone(db))
    today = now.date()
    people_by_door = tag_access.cardholder_times_by_door(db, doors)
    schedule_open: dict[Optional[str], bool] = {}

    def open_now(schedule: Optional[str]) -> bool:
        if schedule not in schedule_open:
            schedule_open[schedule] = schedule_allows(schedule, now)
        return schedule_open[schedule]

    group_open = {gid: open_now(schedule) for gid, schedule in db.query(models.Group.id, models.Group.schedule)}

    def way_in_open(keys) -> bool:
        return None in keys or any(group_open.get(gid, False) for gid in keys)

    group_times: dict[int, bool] = {}
    for cid, group_schedule in (
        db.query(models.cardholder_groups.c.cardholder_id, models.Group.schedule)
        .join(models.Group, models.Group.id == models.cardholder_groups.c.group_id)
    ):
        group_times[cid] = group_times.get(cid, False) or open_now(group_schedule)
    cards: dict[int, list[str]] = {}
    for cid, schedule, value, expires_at, access_until in (
        db.query(models.Cardholder.id, models.Cardholder.schedule, models.Credential.value,
                 models.Credential.expires_at, models.Cardholder.access_until)
        .join(models.Credential, models.Credential.cardholder_id == models.Cardholder.id)
        .filter(models.Cardholder.active.is_(True), models.Credential.is_lost.is_(False))
    ):
        if expires_at is not None and expires_at < today:
            continue
        if access_until is not None and access_until < today:
            continue  # a contractor's end date: the whole person, every credential
        if group_times.get(cid, True) and open_now(schedule):
            cards.setdefault(cid, []).append(value)
    return {
        door_id: sorted({value for cid, keys in people.items() if way_in_open(keys) for value in cards.get(cid, ())})
        for door_id, people in people_by_door.items()
    }


def compute_allowlist(db: Session, door: models.Door) -> list[str]:
    return compute_allowlists(db, [door])[door.id]


def compute_blocked_numbers(db: Session, card_numbers: list[str]) -> list[str]:
    """Exceptions to the bare numbers on a door's list. "4821" admits any
    facility code, except one that is on file as a card of its own ("2-4821")
    and isn't on this door's list: that is another person's card, or a lost one.

    It depends only on the list and the credentials, so whatever publishes a
    changed list covers this too."""
    bare = {v for v in card_numbers if "-" not in v}
    if not bare:
        return []
    allowed = set(card_numbers)
    return sorted(
        value for (value,) in db.query(models.Credential.value).filter(models.Credential.value.like("%-%"))
        if value.split("-", 1)[1] in bare and value not in allowed
    )


def compute_lockdown_override(db: Session, card_numbers: list[str]) -> list[str]:
    """The values on a door's list that also open it during a lockdown:
    credentials of active emergency services cardholders (holder_type
    "emergency", not managed by the feed). A subset of card_numbers, so
    end dates, lost badges, schedules and door tags still apply; the
    controller matches them with the same rules, blocked_numbers included.
    Firmware too old to know this field ignores it and denies them, the
    fail-secure direction.

    Changing someone's type changes this without changing card_numbers, so
    the endpoints that do it publish all doors themselves."""
    if not card_numbers:
        return []
    on_list = set(card_numbers)
    rows = (
        db.query(models.Credential.value)
        .join(models.Cardholder, models.Cardholder.id == models.Credential.cardholder_id)
        .filter(
            models.Cardholder.active.is_(True),
            models.Cardholder.holder_type == "emergency",
            ~(models.Cardholder.idauto_id.isnot(None) & models.Cardholder.feed_managed.is_(True)),
        )
    )
    return sorted(value for (value,) in rows if value in on_list)


def publish_door_allowlist(db: Session, door: models.Door) -> list[str]:
    """Recompute a door's allowlist and push it out over MQTT (retained).
    Anything about a person, a tag or a time can affect every door:
    use publish_all_doors() for those."""
    card_numbers = compute_allowlist(db, door)
    _publish_list(door, card_numbers)
    return card_numbers


def _publish_list(door: models.Door, card_numbers: list[str]) -> None:
    mqtt_client.publish_allowlist(door.slug)
    _last_published[door.slug] = card_numbers


def publish_all_doors(db: Session) -> None:
    doors = db.query(models.Door).all()
    lists = compute_allowlists(db, doors)
    for door in doors:
        _publish_list(door, lists[door.id])


def _hold_expiry_tick() -> None:
    """One pass of hold_expiry_loop() - plain blocking code, run in a worker thread."""
    if not mqtt_client.is_connected():
        return  # the release couldn't be sent; keep it due until it can
    db = SessionLocal()
    try:
        now = utcnow()
        expired = (
            db.query(models.Door)
            .filter(models.Door.hold_until.isnot(None), models.Door.hold_until <= now)
            .with_for_update()  # so one extended at this moment isn't released
            .all()
        )
        for door in expired:
            logger.info("Hold-open expired for door %s, releasing", door.slug)
            mqtt_client.set_hold_open(door.slug, False)
            door.hold_until = None
        if expired:
            db.commit()
    except Exception:
        logger.exception("hold_expiry_loop tick failed")
    finally:
        db.close()


async def hold_expiry_loop() -> None:
    """Runs for the life of the backend process, releasing any door
    whose timed hold-open window has passed. Checking against the DB
    (rather than an in-memory timer) means a hold left running past its
    time survives a backend restart — the very next tick catches and
    releases it instead of leaving the door held open indefinitely."""
    while True:
        await asyncio.sleep(HOLD_CHECK_INTERVAL_S)
        await asyncio.to_thread(_hold_expiry_tick)


def _lockdown_expiry_tick() -> None:
    """One pass of lockdown_expiry_loop() - plain blocking code, run in a worker thread."""
    if not mqtt_client.is_connected():
        return  # the release couldn't be sent; keep it due until it can
    db = SessionLocal()
    try:
        now = utcnow()
        expired = (
            db.query(models.Door)
            .filter(models.Door.lockdown_until.isnot(None), models.Door.lockdown_until <= now)
            .with_for_update()  # so one extended at this moment isn't released
            .all()
        )
        for door in expired:
            logger.info("Lockdown expired for door %s, releasing", door.slug)
            mqtt_client.set_lockdown(door.slug, False)
            door.lockdown_until = None
            record_controller_event(db, door.id, "lockdown_end", detail="auto-expired")
        if expired:
            db.commit()
    except Exception:
        logger.exception("lockdown_expiry_loop tick failed")
    finally:
        db.close()


async def lockdown_expiry_loop() -> None:
    """Same shape as hold_expiry_loop() - runs for the life of the
    backend process, releasing any door whose timed lockdown window has
    passed. DB-backed (not an in-memory timer) so a lockdown left past
    its time survives a backend restart and still gets released on the
    very next tick."""
    while True:
        await asyncio.sleep(HOLD_CHECK_INTERVAL_S)
        await asyncio.to_thread(_lockdown_expiry_tick)


MQTT_AUTH_SYNC_INTERVAL_S = 60


def _mqtt_auth_sync_tick() -> None:
    """One pass of mqtt_auth_sync_loop() - plain blocking code, run in a worker thread."""
    db = SessionLocal()
    try:
        mqtt_auth.sync(db)
    except Exception:
        logger.exception("mqtt_auth_sync_loop tick failed")
    finally:
        db.close()


async def mqtt_auth_sync_loop() -> None:
    """Keeps the broker's per-controller passwd/acl files (mqtt_auth.py)
    matching the database. Admin actions that change a controller call
    sync directly for immediacy; this is the self-healing net for anything
    that forgets to (a door renamed/deleted, a restored backup, the auth
    directory wiped) - it only rewrites the files when the content
    actually changed, so a quiet system does nothing here."""
    while True:
        await asyncio.to_thread(_mqtt_auth_sync_tick)
        await asyncio.sleep(MQTT_AUTH_SYNC_INTERVAL_S)


HEAP_CHECK_INTERVAL_S = 60
# Stricter than the GUI's own 20000-byte warning threshold (webgui's
# LOW_HEAP_BLOCK_BYTES) - that one is meant to catch an admin's eye early;
# this one gates an unattended action, so it only fires once things are
# more clearly heading toward real trouble, not on every borderline dip
# that might recover on its own during a burst of TLS activity.
HEAP_CRITICAL_BYTES = 12000
# Must stay critically low continuously for this long before restarting -
# a momentary dip during a poll/OTA-check burst shouldn't trigger a reboot.
HEAP_SUSTAINED_SECONDS = 30 * 60
# Don't restart the same controller more than once in this window. If it's
# still critical again this soon after a reboot, restarting on a fixed
# schedule is just masking a real leak/regression, not fixing anything -
# worth a human looking at the firmware instead of this looping forever.
HEAP_RESTART_COOLDOWN_S = 6 * 3600
# A reading this old is stale (the controller's likely offline) - restarting
# it would do nothing useful (not retained, no one's there to receive it)
# and would wrongly log/email as if something happened.
HEAP_READING_MAX_AGE_S = 300

# In-memory only, like offline_watch_loop's per-door timers - a backend
# restart forgets an in-progress "how long has this been low" window,
# which just means one fresh full window before it can trigger again.
_heap_low_since: dict = {}
_heap_last_restart: dict = {}


def _heap_watch_tick() -> None:
    """One pass of heap_watch_loop() - plain blocking code, run in a worker thread."""
    db = SessionLocal()
    try:
        now = time.monotonic()
        controllers = db.query(models.Controller).filter(models.Controller.api_key.isnot(None)).all()
        for c in controllers:
            if c.largest_free_block_bytes is None:
                continue  # older firmware that predates this telemetry
            # These numbers arrive with every heartbeat as well as every REST
            # request. REST alone is a 20-minute poll, so last_seen by itself
            # would reset the window almost every tick.
            reported_at = max((t for t in (c.last_seen, c.last_heartbeat_at) if t), default=None)
            stale = reported_at is None or (utcnow() - reported_at).total_seconds() > HEAP_READING_MAX_AGE_S
            if stale:
                _heap_low_since.pop(c.id, None)
                continue
            if c.largest_free_block_bytes >= HEAP_CRITICAL_BYTES:
                _heap_low_since.pop(c.id, None)
                continue
            first_seen = _heap_low_since.setdefault(c.id, now)
            if now - first_seen < HEAP_SUSTAINED_SECONDS:
                continue
            # None, not 0.0: monotonic time counts from host boot, so a 0.0
            # default read as "restarted at boot" and blocked every restart
            # for the first cooldown window of host uptime.
            last_restart = _heap_last_restart.get(c.id)
            if last_restart is not None and now - last_restart < HEAP_RESTART_COOLDOWN_S:
                continue
            door = c.primary_door
            if door is None:
                continue
            block_kb = c.largest_free_block_bytes // 1024
            logger.warning(
                "Controller %s (door %s) critically fragmented (%d KB largest block) for over %d "
                "minutes - restarting automatically",
                c.id, door.slug, block_kb, HEAP_SUSTAINED_SECONDS // 60,
            )
            mqtt_client.restart_controller(door.slug)
            record_controller_event(db, door.id, "controller_auto_restart", detail=f"{block_kb} KB")
            _heap_last_restart[c.id] = now
            _heap_low_since[c.id] = now  # fresh window for whatever it reports after it reboots
        db.commit()
    except Exception:
        logger.exception("heap_watch_loop tick failed")
    finally:
        db.close()


async def heap_watch_loop() -> None:
    """Watch free_heap_bytes/largest_free_block_bytes every 60s and self-heal
    critically fragmented controllers via MQTT restart_controller().
    Thresholds and cooldowns are tuned here, not in firmware, because the
    controller cannot determine its own normal state over time.
    """
    while True:
        await asyncio.sleep(HEAP_CHECK_INTERVAL_S)
        await asyncio.to_thread(_heap_watch_tick)


MIST_SYNC_INTERVAL_S = 300  # cosmetic info, not safety-critical - no need for heap_watch_loop's 60s cadence


# AP mac -> name from the last Mist sync, for naming the AP in Mist's
# own client events (link-diagnostics view).
_mist_ap_names: dict[str, str] = {}


def mist_ap_names_cache() -> dict[str, str]:
    return dict(_mist_ap_names)


def _mist_sync_tick() -> None:
    """One pass of mist_sync_loop() - plain blocking code, run in a worker thread."""
    db = SessionLocal()
    try:
        settings = db.get(models.MistSettings, 1)
        if settings and settings.org_id and settings.api_key:
            try:
                client_ap_macs = mist_router.fetch_client_ap_macs(settings.org_id, settings.api_key)
                ap_names = mist_router.fetch_ap_names(settings.org_id, settings.api_key)
            except mist_router.MistError as exc:
                logger.warning("mist_sync_loop: %s", exc)
            else:
                _mist_ap_names.clear()
                _mist_ap_names.update(ap_names)
                controllers = db.query(models.Controller).all()
                # The bulk search above is capped at 1000 clients; ask for
                # any claimed controller it missed by its own MAC.
                for c in controllers:
                    mac = mist_router.normalize_mac(c.mac_address)
                    if c.api_key is None or mac in client_ap_macs:
                        continue
                    try:
                        match = mist_router.fetch_client_by_mac(settings.org_id, c.mac_address, settings.api_key)
                    except mist_router.MistError as exc:
                        logger.warning("mist_sync_loop: controller %s: %s", c.id, exc)
                        continue
                    if match:
                        client_ap_macs[mac] = match
                sites = set()
                for c in controllers:
                    match = client_ap_macs.get(mist_router.normalize_mac(c.mac_address))
                    if match:
                        ap_mac, seen_at, site_id = match
                        c.mist_ap_name = ap_names.get(ap_mac, ap_mac)
                        c.mist_ap_seen_at = seen_at or utcnow()
                        if site_id:
                            sites.add(site_id)
                # How well the AP hears each controller: one call per site
                # that has one. A site that fails is skipped; the readings
                # from the last good sync simply age out.
                signal = {}
                for site_id in sorted(sites):
                    try:
                        signal.update(mist_router.fetch_site_client_signal(site_id, settings.api_key))
                    except mist_router.MistError as exc:
                        logger.warning("mist_sync_loop: site %s: %s", site_id, exc)
                for c in controllers:
                    reading = signal.get(mist_router.normalize_mac(c.mac_address))
                    if reading:
                        c.mist_rssi_dbm, measured_at = reading
                        c.mist_rssi_at = measured_at or utcnow()
                db.commit()
                _mist_link_diagnostics(db, settings.api_key, controllers, client_ap_macs, sites)
        link_diag.prune(db)
        db.commit()
    except Exception:
        logger.exception("mist_sync_loop tick failed")
    finally:
        db.close()


def _mist_link_diagnostics(db, api_key, controllers, client_ap_macs, sites) -> None:
    """Mist's side of each claimed controller's Wi-Fi link (deauths and
    their reasons, handshake timeouts...) into ControllerLinkLog, and the
    AP radio table that names the APs in the boards' own scans. One call
    per site plus one per claimed controller Mist knows, every tick; the
    last hour is asked for each time and duplicates are skipped."""
    radios = {}
    for site_id in sorted(sites):
        try:
            radios.update(mist_router.fetch_site_ap_radios(site_id, api_key))
        except mist_router.MistError as exc:
            logger.warning("mist_sync_loop: site %s radios: %s", site_id, exc)
    if radios:
        link_diag.set_radio_names(radios)
    for c in controllers:
        if c.api_key is None:
            continue
        match = client_ap_macs.get(mist_router.normalize_mac(c.mac_address))
        if not match or not match[2]:
            continue
        # The first time, take the last day; after that the last hour is
        # plenty for a 5-minute sync (duplicates are skipped).
        have_any = (
            db.query(models.ControllerLinkLog.id)
            .filter_by(controller_id=c.id, source="mist")
            .first()
            is not None
        )
        try:
            events = mist_router.fetch_client_events(
                match[2], c.mac_address, api_key, duration="1h" if have_any else "1d"
            )
        except mist_router.MistError as exc:
            logger.warning("mist_sync_loop: events for controller %s: %s", c.id, exc)
            continue
        link_diag.store_mist_events(db, c, events)
        db.commit()


async def mist_sync_loop() -> None:
    """Populates Controller.mist_ap_name/.mist_ap_seen_at by matching each
    controller's WiFi MAC against Mist's list of currently-associated wireless
    clients. Two requests per tick total, not per controller. Silently does
    nothing if Mist isn't configured yet. Runs once immediately on startup,
    then every MIST_SYNC_INTERVAL_S.
    """
    while True:
        await asyncio.to_thread(_mist_sync_tick)
        await asyncio.sleep(MIST_SYNC_INTERVAL_S)


# RapidIdentity updates the feed hourly, so checking more often gains nothing.
PROVISIONING_CHECK_INTERVAL_S = 3600

# A full resync is how run_check() notices someone who vanished from the feed.
# Daily, because it is heavier on RapidIdentity. The time of the last one is
# in the database, so a restart doesn't trigger another and email everyone
# still pending again.
PROVISIONING_FULL_RESYNC_INTERVAL_S = 24 * 3600

# Who was on the Updates tab (new/changed, idauto_id -> name) when the last
# check finished; None until the first one. Compared with the next check
# rather than around run_check() itself, so people approved or dismissed
# between two checks are noticed. In memory: a restart just starts over.
_last_known_pending: Optional[dict] = None


def _cardholder_provisioning_check_tick() -> None:
    """One pass of cardholder_provisioning_check_loop() - plain blocking code, run in a worker thread."""
    global _last_known_pending
    from .routers import cardholder_provisioning as provisioning_router  # local: avoids a module-level import cycle (that router imports this module)

    db = SessionLocal()
    try:
        settings = db.get(models.CardholderProvisioningSettings, 1)
        if settings and settings.server_url and settings.consumer_key and settings.consumer_secret:
            now = utcnow()
            due_for_full_resync = (
                settings.last_full_resync_at is None
                or (now - settings.last_full_resync_at).total_seconds() >= PROVISIONING_FULL_RESYNC_INTERVAL_S
            )
            since_override = provisioning_router.EPOCH_SINCE_TIME if due_for_full_resync else None
            known_leavers = {
                i for (i,) in db.query(models.ProvisioningPending.idauto_id).filter_by(kind="inactive")
            }
            result = provisioning_router.run_check(db, since_override=since_override)
            if due_for_full_resync and result.ok:
                settings.last_full_resync_at = now
                db.commit()
            if result.ok:
                current_pending = {
                    p.idauto_id: f"{p.given_name or ''} {p.sn or ''}".strip() or "(unnamed)"
                    for p in db.query(models.ProvisioningPending)
                }
                left_names = [
                    current_pending[p.idauto_id]
                    for p in db.query(models.ProvisioningPending).filter_by(kind="inactive")
                    if p.idauto_id not in known_leavers
                ]
                removed_names = (
                    [name for idauto_id, name in _last_known_pending.items() if idauto_id not in current_pending]
                    if _last_known_pending is not None
                    else []
                )
                _last_known_pending = current_pending
                if result.new_names or result.changed_names or left_names or removed_names or result.returned_names:
                    notifications.provisioning_updates(
                        result.new_names, result.changed_names, removed_names, left_names, result.returned_names
                    )
            else:
                logger.warning("cardholder_provisioning_check_loop: %s", result.error)
    except Exception:
        logger.exception("cardholder_provisioning_check_loop tick failed")
    finally:
        db.close()


async def cardholder_provisioning_check_loop() -> None:
    """Runs cardholder_provisioning.run_check() automatically on startup and
    every PROVISIONING_CHECK_INTERVAL_S.
    Checks CardholderProvisioningSettings before calling run_check() to avoid
    logging warnings for unconfigured deployments.
    Only this automatic path sends an email; manual clicks via the Updates tab
    do not.
    Every PROVISIONING_FULL_RESYNC_INTERVAL_S, performs a full resync to
    detect persons who have vanished from the feed.
    """
    while True:
        await asyncio.to_thread(_cardholder_provisioning_check_tick)
        await asyncio.sleep(PROVISIONING_CHECK_INTERVAL_S)


def _schedule_recompute_tick() -> None:
    """One pass of schedule_recompute_loop() - plain blocking code, run in a worker thread."""
    db = SessionLocal()
    try:
        doors = db.query(models.Door).all()
        lists = compute_allowlists(db, doors)
        for door in doors:
            card_numbers = lists[door.id]
            if _last_published.get(door.slug) != card_numbers:
                schedule_logger.info(
                    "Schedule boundary crossed for door %s, republishing allowlist", door.slug
                )
                _publish_list(door, card_numbers)
    except Exception:
        schedule_logger.exception("schedule_recompute_loop tick failed")
    finally:
        db.close()


async def schedule_recompute_loop() -> None:
    """Runs for the life of the backend process, re-evaluating every
    door's allowlist on a short interval so group/cardholder time-of-day
    schedules take effect automatically at their boundaries — no admin
    action needed. Only republishes a door whose computed card list
    actually changed since the last tick, so a quiet week doesn't spam
    MQTT (retained-message churn) or make every controller rewrite its
    LittleFS allowlist cache every minute for no reason."""
    while True:
        await asyncio.sleep(SCHEDULE_CHECK_INTERVAL_S)
        await asyncio.to_thread(_schedule_recompute_tick)


# ---- People not managed by the feed --------------------------------------

RENEWAL_WINDOW_DAYS = 30  # on the Updates tab, and a first email, this long before the date
RENEWAL_URGENT_DAYS = 7  # a second email, URGENT in the subject, this long before
RENEWAL_SHOW_PAST_DAYS = 30  # an end date that has passed stays on the Updates tab this long
RENEWAL_EMAIL_FROM_HOUR = 7  # local; emails wait until then, so none goes out at night
RENEWAL_EMAIL_UNTIL_HOUR = 18


def renewal_due(c: models.Cardholder) -> tuple[Optional[datetime.date], str]:
    """The date that decides when this person needs renewing, and what it is:
    the end date for a contractor or "other", the review date for emergency
    services. (None, "") for feed people and anyone without either."""
    if c.managed_by_feed:
        return None, ""
    if c.holder_type in ("contractor", "other"):
        return c.access_until, "access ends"
    if c.holder_type == "emergency":
        return c.review_by, "review due"
    return None, ""


def renewals(db: Session, today: datetime.date) -> list[schemas.RenewalOut]:
    """Active people not managed by the feed whose date is within
    RENEWAL_WINDOW_DAYS (or passed less than RENEWAL_SHOW_PAST_DAYS ago),
    soonest first, then anyone with no type at all. An approver confirms
    they still need access with "Extend 1 year" on the Updates tab."""
    out = []
    people = (
        db.query(models.Cardholder)
        .filter(models.Cardholder.active.is_(True))
        .order_by(models.Cardholder.name)
        .all()
    )
    no_type = []
    for c in people:
        if c.managed_by_feed:
            continue
        if c.holder_type is None:
            no_type.append(schemas.RenewalOut(cardholder_id=c.id, name=c.name, sponsor=c.sponsor, what="no type"))
            continue
        due, what = renewal_due(c)
        if due is None:
            continue
        days_left = (due - today).days
        if -RENEWAL_SHOW_PAST_DAYS <= days_left <= RENEWAL_WINDOW_DAYS:
            out.append(schemas.RenewalOut(
                cardholder_id=c.id, name=c.name, holder_type=c.holder_type, sponsor=c.sponsor,
                due=due, days_left=days_left, what=what))
    out.sort(key=lambda r: (r.days_left, r.name))
    return out + no_type


def _renewal_line(r: schemas.RenewalOut) -> str:
    label = {"contractor": "Contractor", "emergency": "Emergency services", "other": "Other"}.get(r.holder_type, "")
    who = r.name + (f" ({r.sponsor})" if r.sponsor else "")
    if r.days_left < 0:
        when = f"{'access ended' if r.what == 'access ends' else 'review was due'} {r.due:%a %b %-d}"
    else:
        when = f"{r.what} {r.due:%a %b %-d} ({r.days_left} day{'' if r.days_left == 1 else 's'})"
    return f"{who}, {label}: {when}"


def renewal_tick(db: Session, now: datetime.datetime) -> tuple[list[str], list[str]]:
    """Finds who should be emailed about now: a first notice when someone's
    date comes within RENEWAL_WINDOW_DAYS, and an URGENT one within
    RENEWAL_URGENT_DAYS if they still haven't been extended. Each goes once
    per date (Cardholder.renewal_notice_for / renewal_urgent_for), so a
    restart can't repeat one and an extension starts afresh. Someone who
    enters the window already inside the urgent days gets only the urgent
    one. Only between RENEWAL_EMAIL_FROM_HOUR and RENEWAL_EMAIL_UNTIL_HOUR
    local time. Returns (notice lines, urgent lines) and commits the marks."""
    if not (RENEWAL_EMAIL_FROM_HOUR <= now.hour < RENEWAL_EMAIL_UNTIL_HOUR):
        return [], []
    today = now.date()
    notice, urgent = [], []
    for r in renewals(db, today):
        if r.due is None or r.days_left < 0:
            continue
        c = db.get(models.Cardholder, r.cardholder_id)
        if r.days_left <= RENEWAL_URGENT_DAYS:
            if c.renewal_urgent_for != r.due:
                urgent.append(_renewal_line(r))
                c.renewal_urgent_for = r.due
                c.renewal_notice_for = r.due
        elif c.renewal_notice_for != r.due:
            notice.append(_renewal_line(r))
            c.renewal_notice_for = r.due
    if notice or urgent:
        db.commit()
    return notice, urgent


def _renewal_loop_tick() -> None:
    db = SessionLocal()
    try:
        notice, urgent = renewal_tick(db, datetime.datetime.now(get_timezone(db)))
        if notice:
            notifications.access_renewal(notice, urgent=False)
        if urgent:
            notifications.access_renewal(urgent, urgent=True)
    except Exception:
        logger.exception("renewal_loop tick failed")
    finally:
        db.close()


async def renewal_loop() -> None:
    """Every 15 minutes, the renewal emails renewal_tick() says are due."""
    while True:
        await asyncio.to_thread(_renewal_loop_tick)
        await asyncio.sleep(900)
