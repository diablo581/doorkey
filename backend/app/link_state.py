"""Whether a controller is really online.
online: broker says connected, and a request or heartbeat has arrived since
connect and recently enough.
unstable: broker says connected but nothing has been proved, or the board
keeps reconnecting.
offline: broker says disconnected (or has never heard from it).
pending: just connected, proof not in yet - no state change is recorded.
unknown: this backend has no broker connection, so it can't tell.
Proof is either an authenticated REST request (Controller.last_seen) or an
MQTT heartbeat (Controller.last_heartbeat_at).
"""

import asyncio
import collections
import datetime
import logging
from typing import Optional

from . import models, mqtt_client, notifications, services
from .database import SessionLocal
from .clock import utcnow

logger = logging.getLogger("link_state")

HEARTBEAT_FRESH_S = 150   # heartbeat every 60 s; two may be lost
POLL_FRESH_S = 1500       # boards without a heartbeat prove themselves by the 20-minute poll
CONNECT_GRACE_S = 120     # time a fresh connect has to produce its first proof
FLAP_CONNECTS = 4         # this many connects inside mqtt_client.FLAP_WINDOW_S is "keeps reconnecting"
CLOCK_SLACK_S = 5
WATCH_INTERVAL_S = 15


def compute(status, since, recent_connects, last_seen, last_heartbeat, now):
    """Pure decision; returns (state, detail). `since` is when the broker
    status turned online, or None when that isn't known (first sighting
    after a backend start)."""
    if status != "online":
        return "offline", None
    if recent_connects >= FLAP_CONNECTS:
        return "unstable", f"reconnected {recent_connects} times in the last 30 minutes"
    start = since - datetime.timedelta(seconds=CLOCK_SLACK_S) if since else None
    heartbeat_live = last_heartbeat is not None and (
        last_heartbeat >= start if start else (now - last_heartbeat).total_seconds() <= POLL_FRESH_S
    )
    window = HEARTBEAT_FRESH_S if heartbeat_live else POLL_FRESH_S
    proofs = [t for t in (last_seen, last_heartbeat) if t is not None and (start is None or t >= start)]
    last_proof = max(proofs) if proofs else None
    if last_proof is not None and (now - last_proof).total_seconds() <= window:
        return "online", None
    if since is not None and last_proof is None and (now - since).total_seconds() < CONNECT_GRACE_S:
        return "pending", None
    if last_proof is None:
        return "unstable", "connected to the broker but has not completed a request"
    minutes = int((now - last_proof).total_seconds() // 60)
    return "unstable", f"connected to the broker but silent for {minutes} minute(s)"


def for_controller(controller: models.Controller, now: Optional[datetime.datetime] = None):
    """(state, detail) for one controller; (None, None) when it has no door."""
    door = controller.primary_door if controller.api_key else None
    if door is None:
        return None, None
    if not mqtt_client.is_connected():
        return "unknown", "the server has no broker connection"
    status, since, connects = mqtt_client.link_status(door.slug)
    return compute(status, since, connects, controller.last_seen, controller.last_heartbeat_at,
                   now or utcnow())


# ---- what gets recorded --------------------------------------------------------
# Records offline, online, unstable, and stable states.
# offline: unreachable for the whole grace period
# (SmtpSettings.offline_grace_minutes, default 10).
# online: back after a recorded "offline", with duration.
# unstable: FLAP_DROPS (3) or more drops shorter than the grace period within
# an hour (FLAP_WINDOW_S=3600); one row per episode.
# stable: end of an episode; an hour up with no drop (STABLE_AFTER_S=3600).

FLAP_DROPS = 3
FLAP_WINDOW_S = 3600
STABLE_AFTER_S = 3600
DEFAULT_GRACE_MINUTES = 10


class _Track:
    """Per-controller memory, this process's lifetime."""

    def __init__(self, recorded, down_since, flapping, now):
        self.recorded = recorded        # "online" or "offline", as last recorded
        self.down_since = down_since    # when it stopped being reachable, or None
        self.flapping = flapping        # an "unstable" episode is open
        self.drops = collections.deque()
        self.up_since = now
        self.last_since = None          # broker connect time seen last tick


_tracks: dict[int, _Track] = {}


def _duration(seconds: float) -> str:
    minutes = max(1, int(seconds // 60))
    if minutes < 120:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def step(track: _Track, reachable: bool, reason: Optional[str], since, now, grace_s: int):
    """Advances one controller's record; returns the events to record as
    (event_type, detail, minutes_down). Pure apart from `track`."""
    events = []
    reconnected = since is not None and track.last_since is not None and since != track.last_since
    track.last_since = since if since is not None else track.last_since
    if reachable:
        if track.down_since is not None:
            gone = (now - track.down_since).total_seconds()
            if track.recorded == "offline":
                events.append(("online", f"back after {_duration(gone)}", int(gone // 60)))
                track.recorded = "online"
            else:
                track.drops.append(now)
            track.down_since = None
            track.up_since = now
        elif reconnected:
            # Dropped and came back between two checks.
            track.drops.append(now)
            track.up_since = now
    else:
        if track.down_since is None:
            track.down_since = now
        gone = (now - track.down_since).total_seconds()
        if track.recorded == "online" and gone >= grace_s:
            detail = f"unreachable for {_duration(gone)}" + (f" ({reason})" if reason else "")
            events.append(("offline", detail, int(gone // 60)))
            track.recorded = "offline"
    while track.drops and (now - track.drops[0]).total_seconds() > FLAP_WINDOW_S:
        track.drops.popleft()
    if not track.flapping and len(track.drops) >= FLAP_DROPS:
        track.flapping = True
        events.append(("unstable", f"dropped {len(track.drops)} times in the last hour, "
                                   f"each for under {_duration(grace_s)}", None))
    elif (track.flapping and reachable and track.recorded == "online" and not track.drops
          and (now - track.up_since).total_seconds() >= STABLE_AFTER_S):
        track.flapping = False
        events.append(("stable", "no drops for an hour", None))
    return events


def _new_track(db, door_id: int, reachable: bool, now) -> _Track:
    """Starts from what the Events tab last said, so a backend restart
    neither repeats nor loses an offline or an open unstable episode."""
    def last(*types):
        return (db.query(models.ControllerEvent)
                .filter(models.ControllerEvent.door_id == door_id,
                        models.ControllerEvent.event_type.in_(types))
                .order_by(models.ControllerEvent.occurred_at.desc(), models.ControllerEvent.id.desc())
                .first())
    link = last("online", "offline")
    flap = last("unstable", "stable")
    flapping = flap is not None and flap.event_type == "unstable"
    if link is not None and link.event_type == "offline":
        return _Track("offline", link.occurred_at, flapping, now)
    return _Track("online", None if reachable else now, flapping, now)


def _grace_seconds(db) -> int:
    settings = db.get(models.SmtpSettings, 1)
    minutes = settings.offline_grace_minutes if settings else DEFAULT_GRACE_MINUTES
    return max(1, minutes) * 60


def _tick() -> None:
    db = SessionLocal()
    try:
        if not mqtt_client.is_connected():
            return
        now = utcnow()
        grace_s = _grace_seconds(db)
        changed = False
        seen = set()
        for controller in db.query(models.Controller).filter(models.Controller.api_key.isnot(None)).all():
            door = controller.primary_door
            if door is None:
                continue
            seen.add(controller.id)
            status, since, _connects = mqtt_client.link_status(door.slug)
            # Reconnect counting is done here, per drop, so it's left out of
            # the reachability decision.
            raw, reason = compute(status, since, 0, controller.last_seen,
                                  controller.last_heartbeat_at, now)
            reachable = raw == "online"
            track = _tracks.get(controller.id)
            if track is None:
                track = _tracks[controller.id] = _new_track(db, door.id, reachable, now)
                track.last_since = since
            for event_type, detail, minutes in step(track, reachable, reason, since, now, grace_s):
                services.record_controller_event(db, door.id, event_type, detail)
                notifications.door_status_changed(door.slug, door.label, event_type, minutes, reason)
                changed = True
        for gone in set(_tracks) - seen:
            _tracks.pop(gone, None)
        if changed:
            db.commit()
    finally:
        db.close()


async def watch_loop() -> None:
    while True:
        await asyncio.sleep(WATCH_INTERVAL_S)
        try:
            await asyncio.to_thread(_tick)
        except Exception:
            logger.exception("link_state watch tick failed")
