"""Best-effort notifications for significant events (offline after grace period,
lockdown, firmware/cert failures, optional denied badges).
Calls drop jobs to a queue; a background thread handles SMTP so failures never
block event handling.
Same (event, door) is rate-limited by cooldown and a global hourly cap.
All header values are stripped of line breaks to prevent injection.
"""

import asyncio
import datetime
import logging
import itertools
import queue
import re
import smtplib
import ssl
import threading
import time
from collections import deque
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Optional

from . import backup_status, models, pki_files
from .database import SessionLocal
from .clock import utcnow

logger = logging.getLogger("notifications")

# Which GuiAccount checkbox (models.GuiAccount.<flag>) opts a person in
# to each event - the only audience for notifications (see
# recipients_for() below; door-access cardholders don't have these flags at
# all). group_activity is special: it is also gated by the group's own
# notify_activity switch, checked where the event is raised.
NOTIFY_FLAG_FOR_EVENT = {
    "door_offline": "notify_controller",
    "door_online": "notify_controller",
    "ota_success": "notify_controller",
    "ota_failed": "notify_controller",
    "access_denied": "notify_blocked",
    "group_activity": "notify_group",
    "lockdown_start": "notify_lockdown",
    "lockdown_end": "notify_lockdown",
    "certificate_warning": "notify_certificate",
    "backup_overdue": "notify_certificate",  # shares the checkbox
    "door_propped": "notify_door_propped",
    "door_propped_clear": "notify_door_propped",
    "controller_auto_restart": "notify_controller",
    "provisioning_updates": "notify_provisioning_updates",
    "lost_credential_used": "notify_lost_credential",
    "emergency_lockdown_entry": "notify_lockdown",
    "access_review": "notify_access_review",
    "access_review_urgent": "notify_access_review",
}

# Same (event, door) can't send again within this long. Lockdown events
# only need collapsing when one action touches several doors of a location
# in the same instant, so their window is just a few seconds; a recovery
# email is already gated on an offline email having gone out.
COOLDOWN_SECONDS = {
    "access_denied": 300, "ota_failed": 3600, "door_offline": 900,
    "lockdown_start": 5, "lockdown_end": 5,
    "door_propped": 5, "door_propped_clear": 5,
    "controller_auto_restart": 3600,
    # Defensive only - services.cardholder_provisioning_check_loop() already
    # fires this at most once per hourly tick, never faster.
    "provisioning_updates": 1800,
    # Per credential, not per door - a lost card tried a few times in a
    # row (someone fumbling, or genuinely testing whether it still works)
    # collapses to one email rather than one per swipe.
    "lost_credential_used": 300,
    # Per door and card: one email for a responder going in and out a few
    # times, not one per swipe.
    "emergency_lockdown_entry": 120,
}
DEFAULT_COOLDOWN_SECONDS = 60
# services.renewal_tick() marks each person once per date, so a cooldown
# could only lose an email that is never tried again.
NO_COOLDOWN = {"door_online", "access_review", "access_review_urgent"}
MAX_EMAILS_PER_HOUR = 60
# Never dropped by the hourly cap: a burst of badge-scan or denial emails
# must not be what stops a lockdown or certificate warning going out.
CAP_EXEMPT = {"lockdown_start", "lockdown_end", "certificate_warning", "backup_overdue", "emergency_lockdown_entry", "access_review_urgent"}
SMTP_TIMEOUT_SECONDS = 15

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}$")


class NotificationError(Exception):
    """A problem worth showing an admin verbatim (Test email button)."""


# ---- validation / parsing --------------------------------------------------


def clean_line(value) -> str:
    """One line, no control characters - safe for a mail header."""
    # splitlines() also drops the Unicode line breaks the email package rejects.
    return re.sub(r"[\x00-\x1f\x7f]+", " ", " ".join(str(value).splitlines())).strip()


def parse_recipients(text: Optional[str]) -> list:
    out: list = []
    for part in re.split(r"[,;\s]+", text or ""):
        part = part.strip().strip("<>")
        if part and _EMAIL_RE.match(part) and part.lower() not in [o.lower() for o in out]:
            out.append(part)
    return out


def is_valid_address(addr: Optional[str]) -> bool:
    return bool(addr) and bool(_EMAIL_RE.match(addr.strip()))


# ---- SMTP ------------------------------------------------------------------


def send_email(settings, recipients: list, subject: str, body: str) -> None:
    """Deliver one message with the given settings, or raise
    NotificationError with a plain-language reason."""
    if not settings or not settings.host:
        raise NotificationError("No SMTP server is configured.")
    if not is_valid_address(settings.from_address):
        raise NotificationError("The 'From' address is missing or isn't a valid email address.")
    if not recipients:
        raise NotificationError("There are no valid recipient addresses.")
    msg = EmailMessage()
    msg["From"] = clean_line(settings.from_address)
    msg["To"] = ", ".join(clean_line(r) for r in recipients)
    msg["Subject"] = clean_line(subject)[:200]
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=clean_line(settings.from_address).split("@")[-1])
    msg["X-Auto-Response-Suppress"] = "All"
    msg.set_content(body)

    security = (settings.security or "none").lower()
    context = ssl.create_default_context()
    if not settings.verify_tls:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    server = None
    try:
        if security == "ssl":
            server = smtplib.SMTP_SSL(settings.host, settings.port, timeout=SMTP_TIMEOUT_SECONDS, context=context)
        else:
            server = smtplib.SMTP(settings.host, settings.port, timeout=SMTP_TIMEOUT_SECONDS)
            server.ehlo()
            if security == "starttls":
                if not server.has_extn("starttls"):
                    raise NotificationError("The server doesn't offer STARTTLS - choose 'None' or 'SSL/TLS'.")
                server.starttls(context=context)
                server.ehlo()
        if settings.username:
            server.login(settings.username, settings.password or "")
        refused = server.send_message(msg)
        if refused:
            raise NotificationError("The server refused these recipients: " + ", ".join(refused))
    except NotificationError:
        raise
    except smtplib.SMTPAuthenticationError as exc:
        raise NotificationError(f"The server rejected the username/password ({exc.smtp_code}).") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise NotificationError("The server refused the recipient address(es): " + ", ".join(exc.recipients)) from exc
    except smtplib.SMTPSenderRefused as exc:
        raise NotificationError(
            f"The server refused the 'From' address ({exc.smtp_code} {exc.smtp_error.decode(errors='replace')[:120]})."
        ) from exc
    except smtplib.SMTPResponseException as exc:
        raise NotificationError(f"The server answered {exc.smtp_code}: {exc.smtp_error.decode(errors='replace')[:160]}") from exc
    except ssl.SSLError as exc:
        raise NotificationError(
            f"TLS problem talking to the server ({exc.reason or exc}). If it uses a self-signed "
            "certificate, turn off 'Verify TLS certificate'."
        ) from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise NotificationError(f"Couldn't talk to {settings.host}:{settings.port} - {exc}") from exc
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass


# ---- background sender -----------------------------------------------------


class _Job:
    __slots__ = ("key", "subject", "lines", "cooldown_key", "when", "camera_url", "queued")

    def __init__(self, key, subject, lines, cooldown_key, when, camera_url=None):
        self.key = key
        self.subject = subject
        self.lines = lines
        self.cooldown_key = cooldown_key
        self.when = when
        self.camera_url = camera_url
        self.queued = time.monotonic()


# (0 for lockdowns, else 1; order queued; job): lockdown emails go first.
_queue: "queue.PriorityQueue" = queue.PriorityQueue()
_queue_order = itertools.count()
MAX_QUEUED = 500  # lockdown emails are queued even when it is full
URGENT = {"lockdown_start", "lockdown_end", "emergency_lockdown_entry"}
_worker: Optional[threading.Thread] = None
_last_sent: dict = {}
_sent_times: deque = deque()


def notify(
    key: str, subject: str, lines: list, cooldown_key: Optional[str] = None, camera_url: Optional[str] = None
) -> None:
    """Queue a notification (never blocks, never raises). The worker
    decides whether anyone wants it. camera_url, when given, is a WaveSync
    deep link straight to the camera/moment this event happened at - see
    wave.py's camera_link_for_door(), computed by the caller (which
    already has a DB session and the door/timestamp in hand) before
    queuing, since this function and the worker thread that eventually
    processes the job don't touch the DB for anything else."""
    if key not in URGENT and _queue.qsize() >= MAX_QUEUED:
        logger.warning("notification queue full - dropping %s", key)
        return
    job = _Job(key, subject, lines, cooldown_key or key, utcnow(), camera_url=camera_url)
    _queue.put((0 if key in URGENT else 1, next(_queue_order), job))


def _allowed_now(job: _Job, now: float) -> bool:
    while _sent_times and now - _sent_times[0] > 3600:
        _sent_times.popleft()
    if len(_sent_times) >= MAX_EMAILS_PER_HOUR and job.key not in CAP_EXEMPT:
        logger.warning("hourly email cap (%d) reached - dropping %s", MAX_EMAILS_PER_HOUR, job.key)
        return False
    if job.key not in NO_COOLDOWN:
        cooldown = COOLDOWN_SECONDS.get(job.key, DEFAULT_COOLDOWN_SECONDS)
        last = _last_sent.get(job.cooldown_key)
        # By when the events happened, not when a slow mail server got to them.
        if last is not None and job.queued - last < cooldown:
            return False
    return True


def _format_when(when: datetime.datetime, tz_name: Optional[str]) -> str:
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(tz_name) if tz_name else datetime.timezone.utc
    except Exception:
        tz = datetime.timezone.utc
    local = when.replace(tzinfo=datetime.timezone.utc).astimezone(tz)
    return local.strftime("%Y-%m-%d %H:%M:%S %Z")


def recipients_for(db, event_key: str) -> list:
    """Everyone who should get this event: active GUI accounts with an
    address who ticked the matching box. Door-access cardholders
    were dropped from this entirely - they're not people who use this
    app, so they never had anything to be notified about; only who
    logs into it does."""
    out: list = []
    flag = NOTIFY_FLAG_FOR_EVENT.get(event_key)
    if flag:
        rows = (
            db.query(models.GuiAccount.email)
            .filter(
                models.GuiAccount.active.is_(True),
                models.GuiAccount.email.isnot(None),
                getattr(models.GuiAccount, flag).is_(True),
            )
            .all()
        )
        for (email,) in rows:
            out.extend(parse_recipients(email))
    seen: set = set()
    unique = []
    for addr in out:
        if addr.lower() not in seen:
            seen.add(addr.lower())
            unique.append(addr)
    return unique


def _process(job: _Job) -> None:
    db = SessionLocal()
    try:
        settings = db.get(models.SmtpSettings, 1)
        if not settings or not settings.enabled or not settings.host:
            return
        recipients = recipients_for(db, job.key)
        if not recipients:
            return
        now = time.monotonic()
        if not _allowed_now(job, now):
            return
        app = db.get(models.AppSettings, 1)
        body = "\n".join(job.lines) + "\n\nWhen: " + _format_when(job.when, app.timezone if app else None)
        if job.camera_url:
            body += "\n\nCamera footage: " + job.camera_url
        if settings.gui_url:
            body += "\n\nOpen the Door Access GUI: " + settings.gui_url
        body += "\n\n-- \nSent by the Door Access system. Change what you receive under Settings -> Users & Sign-In -> Notifications."
        # One message each, so recipients don't see each other's addresses
        # and one refused address doesn't stop the rest.
        delivered = 0
        for recipient in recipients:
            try:
                send_email(settings, [recipient], "[Door Access] " + job.subject, body)
                delivered += 1
            except NotificationError as exc:
                logger.warning("could not send %s notification to %s: %s", job.key, recipient, exc)
            except Exception:
                logger.exception("could not send %s notification to %s", job.key, recipient)
        if delivered:
            _last_sent[job.cooldown_key] = job.queued
            _sent_times.append(now)
            logger.info("sent %s notification to %d of %d recipient(s)", job.key, delivered, len(recipients))
    except Exception:
        logger.exception("notification %s failed", job.key)
    finally:
        db.close()


def _run() -> None:
    while True:
        job = _queue.get()[2]
        try:
            _process(job)
        except Exception:
            logger.exception("notification worker error")


def start_worker() -> None:
    global _worker
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_run, name="notifications", daemon=True)
        _worker.start()


# ---- event helpers (called from the rest of the backend) -----------------------


_offline_notified: set = set()  # slugs whose "offline" email went out


def door_status_changed(slug: str, door_name: str, status: str,
                        minutes: Optional[int] = None, reason: Optional[str] = None) -> None:
    """From link_state.py's recorded changes only. "offline" is recorded
    only after the grace period has passed, so it's emailed straight away;
    "online" is emailed only when its "offline" was. "unstable"/"stable"
    (short drops, rolled up) are Events-tab only."""
    if status == "offline":
        _offline_notified.add(slug)
        silent = bool(reason) and reason.startswith("connected")
        notify(
            "door_offline",
            f"{door_name} is offline",
            [f"{door_name} has been unreachable for {minutes or '?'} minute(s)"
             + (" - it is connected to the server but not passing data." if silent else "."),
             "Badges still work from its saved list, but it can't report events or take remote commands."],
            cooldown_key=f"door_offline:{slug}",
        )
    elif status == "online" and slug in _offline_notified:
        _offline_notified.discard(slug)
        notify(
            "door_online",
            f"{door_name} is back online",
            [f"{door_name} is online again after about {minutes or '?'} minute(s) unreachable."],
            cooldown_key=f"door_online:{slug}",
        )


def lockdown_started(location: str, minutes: Optional[int], door_count: int, actor: str) -> None:
    notify(
        "lockdown_start",
        f"LOCKDOWN started at {location}",
        [
            f"A lockdown was started at {location} by {actor}.",
            f"Doors affected: {door_count}. Every badge except emergency services is denied and remote unlock is refused"
            + (f" for up to {minutes} minute(s)." if minutes else "."),
        ],
        cooldown_key=f"lockdown_start:{location}",
    )


def lockdown_ended(location: str, actor: str, how: str = "released") -> None:
    notify(
        "lockdown_end",
        f"Lockdown ended at {location}",
        [f"The lockdown at {location} was {how}" + (f" by {actor}." if actor else ".")],
        cooldown_key=f"lockdown_end:{location}",
    )


def door_propped(door_name: str) -> None:
    notify(
        "door_propped",
        f"{door_name} has been propped open",
        [f"{door_name}'s door sensor reports it has been open continuously for longer than the configured alert time."],
        cooldown_key=f"door_propped:{door_name}",
    )


def door_propped_cleared(door_name: str) -> None:
    notify(
        "door_propped_clear",
        f"{door_name} is no longer propped",
        [f"{door_name}'s door has closed (or was reset) after being propped open."],
        cooldown_key=f"door_propped_clear:{door_name}",
    )


def firmware_updated(door_name: str, version: str) -> None:
    notify(
        "ota_success",
        f"Firmware updated on {door_name}",
        [f"The controller for {door_name} installed firmware version {version} and is running it."],
        cooldown_key=f"ota_success:{door_name}",
    )


def group_activity(person: str, groups: list, door_name: str, granted: bool, camera_url: Optional[str] = None) -> None:
    notify(
        "group_activity",
        f"{person} {'badged in at' if granted else 'was denied at'} {door_name}",
        [
            f"{person} ({', '.join(groups)}) {'was let in at' if granted else 'was denied entry at'} {door_name}.",
        ],
        cooldown_key=f"group_activity:{person}",
        camera_url=camera_url,
    )


def firmware_update_failed(door_name: str, version: str) -> None:
    notify(
        "ota_failed",
        f"Firmware update failed on {door_name}",
        [
            f"The controller for {door_name} tried to install firmware version {version} and rolled back.",
            "It is still running its previous firmware and will not retry that version.",
        ],
        cooldown_key=f"ota_failed:{door_name}",
    )


def provisioning_updates(
    new_names: list, changed_names: list, removed_names: Optional[list] = None, left_names: Optional[list] = None,
    returned_names: Optional[list] = None,
) -> None:
    """One email per check, not per person.
    new_names/changed_names are "<name> — <context>" strings; each person gets
    their own line because context makes joined lines unreadable with multiple
    people.
    removed_names are plain names (no context) because there is no reliable
    way to distinguish why a name dropped off (approved, dismissed, or
    resolved).
    """
    removed_names = removed_names or []
    left_names = left_names or []
    returned_names = returned_names or []
    review_total = len(new_names) + len(changed_names) + len(left_names) + len(returned_names)
    if review_total:
        lines = [f"The provisioning feed check found {review_total} person(s) to review on the Updates tab."]
    else:
        lines = ["The provisioning feed check found nothing new to review on the Updates tab."]
    if left_names:
        lines.append("")
        lines.append("Reported as having left, but can still open doors until deactivated:")
        lines.extend(f"  - {name}" for name in left_names)
    if returned_names:
        lines.append("")
        lines.append("Turned off here, but active in RapidIdentity:")
        lines.extend(f"  - {name}" for name in returned_names)
    if new_names:
        lines.append("")
        lines.append("Added:")
        lines.extend(f"  - {name}" for name in new_names)
    if changed_names:
        lines.append("")
        lines.append("Updated:")
        lines.extend(f"  - {name}" for name in changed_names)
    if removed_names:
        lines.append("")
        lines.append("No longer pending (already handled or resolved since the last check):")
        lines.extend(f"  - {name}" for name in removed_names)
    subject = (
        f"{review_total} provisioning update(s) to review"
        if review_total
        else "Provisioning feed: items resolved since last check"
    )
    notify("provisioning_updates", subject, lines)


def controller_auto_restarted(door_name: str, block_kb: str) -> None:
    notify(
        "controller_auto_restart",
        f"Controller for {door_name} restarted itself (low memory)",
        [
            f"The controller for {door_name} had only {block_kb} of contiguous free memory left "
            "and was restarted automatically to clear it.",
            "Door access itself was unaffected - badge matching runs from its saved list either way.",
        ],
        cooldown_key=f"controller_auto_restart:{door_name}",
    )


# Readable text for the firmware's denial reasons. Anything not listed is
# shown as sent.
DENIAL_REASONS = {
    "lockdown": "building in lockdown",
    "lost_credential": "lost credential",
    "reader_wires_swapped": "the reader's D0/D1 wires look swapped (card shown is what it decodes to with them swapped back)",
    "reader_bad_read": "the reader sent something that isn't a 26-bit card (bad read, or an unsupported card format)",
    "reader_noise_d0": "electrical noise on the reader's D0 (green) wire",
    "reader_noise_d1": "electrical noise on the reader's D1 (white) wire",
}

# Wiring noise, not someone at the door: logged on the Events tab, but no
# denied-badge email and no camera bookmark.
READER_NOISE_DETAILS = {"reader_noise_d0", "reader_noise_d1"}


def access_denied(
    door_name: str, card_number: str, detail: Optional[str],
    cardholder_name: Optional[str] = None, cardholder_inactive: bool = False,
    camera_url: Optional[str] = None,
) -> None:
    lines = [f"A badge was denied at {door_name}.", f"Card: {card_number}"]
    if cardholder_name:
        # Resolved regardless of active/inactive (see post_events()'s own
        # comment) - specifically so a denied swipe by someone already
        # deactivated says so here, not just on the Events tab, which is
        # the whole point of flagging them inactive in the first place.
        who = f"Cardholder: {cardholder_name}"
        if cardholder_inactive:
            who += " (marked inactive)"
        lines.append(who)
    if detail:
        lines.append(f"Reason: {DENIAL_REASONS.get(detail, detail)}")
    notify(
        "access_denied", f"Access denied at {door_name}", lines,
        cooldown_key=f"access_denied:{door_name}", camera_url=camera_url,
    )


def lost_credential_used(
    door_name: str, card_number: str, granted: bool,
    cardholder_name: Optional[str] = None, camera_url: Optional[str] = None,
) -> None:
    """A credential marked Credential.is_lost was just scanned - this
    fires every time, granted or denied, regardless of the generic
    notify_blocked ("every denied badge") setting; see that column's own
    comment for why. cardholder_name is whoever the credential belongs
    to, not necessarily whoever physically has it right now - same
    "we can only ever know the credential, not the hand holding it"
    limitation as every other swipe in this system."""
    who = f" (belongs to {cardholder_name})" if cardholder_name else ""
    lines = [
        f"A credential reported lost{who} was used at {door_name}.",
        f"Card: {card_number}",
        "The door granted access." if granted
        else "The door denied access, as expected for a lost credential.",
    ]
    notify(
        "lost_credential_used", f"Lost credential used at {door_name}", lines,
        cooldown_key=f"lost_credential_used:{card_number}", camera_url=camera_url,
    )


def emergency_lockdown_entry(
    door_name: str, card_number: str, cardholder_name: Optional[str] = None, camera_url: Optional[str] = None,
) -> None:
    """An emergency services credential opened a door during a lockdown
    (services.compute_lockdown_override()). Every such entry is emailed."""
    who = f" ({cardholder_name})" if cardholder_name else ""
    notify(
        "emergency_lockdown_entry", f"Emergency badge opened {door_name} during lockdown",
        [
            f"An emergency services credential{who} opened {door_name} while the building was locked down.",
            f"Card: {card_number}",
            "Emergency services badges are allowed through a lockdown; every other badge is still denied.",
        ],
        cooldown_key=f"emergency_lockdown_entry:{door_name}:{card_number}", camera_url=camera_url,
    )


def access_renewal(lines: list, urgent: bool) -> None:
    """From services.renewal_loop(): people not managed by the feed whose end
    or review date is coming up. urgent: within a week, and not yet extended."""
    if urgent:
        subject = "URGENT: door access ends within a week"
        intro = "These people's door access ends (or emergency badge review falls due) within a week, and nobody has extended it yet:"
    else:
        subject = "Door access ending within a month: contractors and emergency services"
        intro = "These people are not managed by the RapidIdentity feed, and their door access ends (or emergency badge review falls due) within a month:"
    notify(
        "access_review_urgent" if urgent else "access_review", subject,
        [intro] + [f"  - {line}" for line in lines]
        + ["", "If they still need access, click \"Extend 1 year\" next to their name on the Updates tab. "
           "Contractor and other badges stop working after their end date."],
    )


# ---- periodic loops --------------------------------------------------------------


_last_pki_signature: Optional[str] = None
_last_pki_sent: float = 0.0


async def pki_watch_loop() -> None:
    """Emails when the certificate authority reports something needing
    attention (or the pki service stops reporting). Once per distinct
    problem per day, so it nags without spamming."""
    global _last_pki_signature, _last_pki_sent
    await asyncio.sleep(120)  # let the pki service publish its first status
    while True:
        try:
            status = await asyncio.to_thread(pki_files.read_status)
            problems = list(status.get("warnings") or [])
            if status.get("error"):
                problems.insert(0, status["error"])
            if not status.get("available"):
                problems = [status.get("message") or "The certificate service isn't reporting."]
            if problems:
                sig = "|".join(problems)
                now = time.monotonic()
                if sig != _last_pki_signature or now - _last_pki_sent > 86400:
                    _last_pki_signature, _last_pki_sent = sig, now
                    notify("certificate_warning", "Security certificates need attention", problems,
                           cooldown_key="certificate_warning")
            else:
                _last_pki_signature = None
        except Exception:
            logger.exception("pki_watch_loop tick failed")
        await asyncio.sleep(3600)


async def backup_watch_loop() -> None:
    """Emails once a day while the weekly backup is overdue."""
    await asyncio.sleep(1800)  # a fresh install makes its first backup at startup
    last_sent = None
    while True:
        try:
            last = await asyncio.to_thread(backup_status.last_backup)
            if not backup_status.is_overdue(last):
                last_sent = None
            elif last_sent is None or time.monotonic() - last_sent > 86400:
                last_sent = time.monotonic()
                when = f"The last one finished {last:%Y-%m-%d %H:%M} UTC." if last else "None has been recorded."
                notify("backup_overdue", "DoorKey backup is overdue", [
                    f"DoorKey should back itself up every {backup_status.INTERVAL_DAYS} days. {when}",
                    "Check the log on the server: docker compose logs backup",
                ])
        except Exception:
            logger.exception("backup_watch_loop tick failed")
        await asyncio.sleep(3600)
