import collections
import datetime
import json
import os
import threading
import time
import logging
from concurrent.futures import ThreadPoolExecutor

import paho.mqtt.client as mqtt

from . import link_diag, models, notifications
from .database import SessionLocal
from .clock import utcnow

logger = logging.getLogger("mqtt")

MQTT_HOST = os.environ.get("MQTT_HOST", "localhost")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USERNAME = os.environ.get("MQTT_USERNAME", "")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")

# Last-seen online/offline value per door slug, this process's lifetime
# only (not persisted) — lets _on_message tell a real transition apart
# from the retained message simply replaying current state on (re)connect
# or on every resubscribe. See _on_message.
_last_status: dict[str, str] = {}

# When each door's status last turned "online" (None = not known, e.g. the
# first retained replay after this process started) and the recent connect
# times - what link_state.py judges "really online" and "keeps reconnecting"
# from. Not persisted.
FLAP_WINDOW_S = 1800
_status_since: dict[str, object] = {}
_recent_connects: dict[str, collections.deque] = {}
REPLAY_WINDOW_S = 5
_replay_until = datetime.datetime.min

# Same idea for doors/<slug>/position/state ("open"/"closed"/"propped") —
# see _on_position_message.
_last_position: dict[str, str] = {}

# What each controller itself last reported on its retained
# doors/<slug>/lockdown/state topic ("ON"/"OFF") - the only evidence that a
# lockdown command actually took effect at a door, as opposed to merely
# having been accepted by this API. Empty for a door whose controller has
# never reported (or since this process last connected to the broker).
_lockdown_state: dict[str, str] = {}

# One worker: a board in a crash loop queues its reports, not a thread each.
_crash_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="crash-symbols")

_connected = False

_client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
if MQTT_USERNAME:
    _client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)


def is_connected() -> bool:
    return _connected

# How long a hold started from Home Assistant may last, the same as the
# board's own limit (HOLD_OPEN_MAX_MS).
EXTERNAL_HOLD_MAX = datetime.timedelta(hours=8)
# slug -> [(payload, sent at)]: our own hold commands, which the broker also
# sends back to us.
_own_holds: dict = {}
_own_holds_lock = threading.Lock()


def link_status(door_slug: str):
    """(status, since, connects in the last FLAP_WINDOW_S) for one door.
    status is "online"/"offline", or None if the broker has never said."""
    cutoff = utcnow() - datetime.timedelta(seconds=FLAP_WINDOW_S)
    connects = _recent_connects.get(door_slug)
    recent = sum(1 for t in tuple(connects) if t >= cutoff) if connects else 0
    return _last_status.get(door_slug), _status_since.get(door_slug), recent


def lockdown_confirmed(door_slug: str):
    """True/False = what the controller last reported; None = it has
    never reported, or we aren't connected to the broker to know."""
    if not _connected:
        return None
    state = _lockdown_state.get(door_slug)
    return None if state is None else state == "ON"


def _on_connect(client, userdata, flags, reason_code, properties=None):
    global _connected
    if getattr(reason_code, "is_failure", False):
        # e.g. "Not authorized" / "Bad user name or password": the broker
        # answered and refused us. Nothing this backend publishes (unlock,
        # hold, LOCKDOWN) goes anywhere until this is fixed.
        _connected = False
        logger.error("MQTT broker refused the connection: %s - check MQTT_USERNAME/MQTT_PASSWORD in .env", reason_code)
        return
    _connected = True
    logger.info("MQTT connected to %s:%s", MQTT_HOST, MQTT_PORT)
    # Re-subscribing here (not just once at startup) means a broker
    # reconnect after an outage re-establishes this automatically, same
    # as paho's own reconnect_delay_set handles the connection itself.
    client.subscribe("doors/+/status", qos=1)
    client.subscribe("doors/+/position/state", qos=1)
    client.subscribe("doors/+/lockdown/state", qos=1)
    client.subscribe("doors/+/hold/set", qos=1)
    client.subscribe("doors/+/heartbeat", qos=0)
    client.subscribe("doors/+/diag", qos=0)
    # The retained status of every door is about to be replayed. Treat that
    # replay as the current state, not as a fresh connect by each board.
    global _replay_until
    _replay_until = utcnow() + datetime.timedelta(seconds=REPLAY_WINDOW_S)
    # Never publish empty "clear the retained message" payloads to unlock/set
    # or restart/set here: older firmware takes one as a command, and it once
    # opened a door and rebooted the board.


def _on_disconnect(client, userdata, flags, reason_code, properties=None):
    global _connected
    _connected = False
    # Stale the moment we can't hear the controllers any more.
    _lockdown_state.clear()
    logger.warning("MQTT disconnected (%s) - commands won't reach controllers until it reconnects", reason_code)


def _on_status_message(slug: str, new_status: str) -> None:
    """Tracks the door's retained `doors/<slug>/status` LWT topic
    (online/offline). This is only the broker's view of the connection:
    link_state.py decides whether the door counts as online, and records
    the Events-tab rows and emails. The first message seen for a slug is
    the current state being replayed, so its start time is unknown."""
    if new_status not in ("online", "offline"):
        return
    previous = _last_status.get(slug)
    _last_status[slug] = new_status
    now = utcnow()
    if previous is None or now < _replay_until:
        if previous != new_status:
            _status_since[slug] = None
        return
    if new_status == "online":
        # A board publishes "online" on every connect, so a repeat with no
        # "offline" between is still a new connection.
        _status_since[slug] = now
        _recent_connects.setdefault(slug, collections.deque(maxlen=32)).append(now)


def _heartbeat_int(data: dict, key: str, low: int, high: int):
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        return None
    return value


def _on_heartbeat_message(slug: str, payload: str) -> None:
    """`doors/<slug>/heartbeat`: a small JSON document each board sends every
    minute over its existing broker connection. It proves the link is
    passing data, and carries the health numbers without a TLS handshake."""
    try:
        data = json.loads(payload)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    db = SessionLocal()
    try:
        controller = (
            db.query(models.Controller)
            .join(models.ControllerRelay, models.ControllerRelay.controller_id == models.Controller.id)
            .join(models.Door, models.Door.id == models.ControllerRelay.door_id)
            .filter(models.Door.slug == slug, models.ControllerRelay.relay_index == 0)
            .first()
        )
        if controller is None:
            return
        controller.last_heartbeat_at = utcnow()
        for key, column, low, high in (
            ("rssi", "wifi_rssi_dbm", -127, -1),
            ("up", "uptime_seconds", 0, 2**31 - 1),
            ("heap", "free_heap_bytes", 0, 2**31 - 1),
            ("blk", "largest_free_block_bytes", 0, 2**31 - 1),
            ("q", "queued_event_bytes", 0, 2**31 - 1),
        ):
            value = _heartbeat_int(data, key, low, high)
            if value is not None:
                setattr(controller, column, value)
        # Transmit power in quarter-dBm, as the driver reports it.
        tx_quarter_dbm = _heartbeat_int(data, "tx", -8, 84)
        if tx_quarter_dbm is not None:
            controller.wifi_tx_power_dbm = tx_quarter_dbm / 4.0
        bssid = link_diag._hex_bssid(data.get("bssid"))
        if bssid is not None:
            controller.wifi_bssid = bssid
        channel = _heartbeat_int(data, "ch", 1, 196)
        if channel is not None:
            controller.wifi_channel = channel
        db.commit()
    finally:
        db.close()


def _on_diag_message(slug: str, payload: str) -> None:
    """`doors/<slug>/diag`: the board's link log and AP scans - see
    link_diag.py."""
    try:
        data = json.loads(payload)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    db = SessionLocal()
    try:
        controller = (
            db.query(models.Controller)
            .join(models.ControllerRelay, models.ControllerRelay.controller_id == models.Controller.id)
            .join(models.Door, models.Door.id == models.ControllerRelay.door_id)
            .filter(models.Door.slug == slug, models.ControllerRelay.relay_index == 0)
            .first()
        )
        if controller is None:
            return
        crashes = link_diag.apply_device_report(db, controller, data, utcnow())
        db.commit()
        for row, crash in crashes:
            logger.warning("controller %s reported a crash: %s", controller.id, row.detail)
            # The builder call can take seconds; keep it off the MQTT thread.
            _crash_pool.submit(link_diag.symbolize_crash_row, row.id, crash)
    finally:
        db.close()


def _on_position_message(slug: str, new_position: str) -> None:
    """Only log "propped" transitions for doors with has_position_sensor. Ignore
    open/close changes and baseline/replay sightings.
    """
    if new_position not in ("open", "closed", "propped"):
        return
    previous = _last_position.get(slug)
    _last_position[slug] = new_position
    if previous is None or previous == new_position:
        return
    db = SessionLocal()
    try:
        door = db.query(models.Door).filter_by(slug=slug).first()
        if not door or not door.has_position_sensor:
            return
        if new_position == "propped":
            db.add(
                models.ControllerEvent(
                    door_id=door.id, event_type="door_propped", occurred_at=utcnow()
                )
            )
            db.commit()
            notifications.door_propped(door.label)
        elif previous == "propped":
            db.add(
                models.ControllerEvent(
                    door_id=door.id, event_type="door_propped_clear", occurred_at=utcnow()
                )
            )
            db.commit()
            notifications.door_propped_cleared(door.label)
    finally:
        db.close()


def _on_hold_command(slug: str, payload: str) -> None:
    """A hold started or released by someone else on the broker (Home
    Assistant). Recorded like one from the GUI and published again retained,
    so a board that restarts gets it back and the Doors tab shows it."""
    if payload not in ("ON", "OFF"):
        return
    now = time.monotonic()
    with _own_holds_lock:
        own = _own_holds[slug] = [sent for sent in _own_holds.get(slug, []) if now - sent[1] < 30]
        echo = next((sent for sent in own if sent[0] == payload), None)
        if echo:
            own.remove(echo)
            return
    db = SessionLocal()
    try:
        door = db.query(models.Door).filter_by(slug=slug).with_for_update().first()
        if not door:
            return
        if payload == "ON":
            if door.lockdown_until and door.lockdown_until > utcnow():
                return  # the board refuses it too
            if door.hold_until:
                return  # already held; keep the end time it has
            door.hold_until = utcnow() + EXTERNAL_HOLD_MAX
        else:
            door.hold_until = None
        db.commit()
        set_hold_open(slug, payload == "ON")
    finally:
        db.close()


def _on_message(client, userdata, msg):
    try:
        parts = msg.topic.split("/")
        payload = msg.payload.decode("utf-8", errors="replace").strip()
        if len(parts) == 3 and parts[0] == "doors" and parts[2] == "status":
            _on_status_message(parts[1], payload)
        elif len(parts) == 3 and parts[0] == "doors" and parts[2] == "heartbeat":
            _on_heartbeat_message(parts[1], payload)
        elif len(parts) == 3 and parts[0] == "doors" and parts[2] == "diag":
            _on_diag_message(parts[1], payload)
        elif len(parts) == 4 and parts[0] == "doors" and parts[2] == "position" and parts[3] == "state":
            _on_position_message(parts[1], payload)
        elif len(parts) == 4 and parts[0] == "doors" and parts[2] == "lockdown" and parts[3] == "state":
            if payload in ("ON", "OFF"):
                _lockdown_state[parts[1]] = payload
        elif len(parts) == 4 and parts[0] == "doors" and parts[2] == "hold" and parts[3] == "set" and not msg.retain:
            _on_hold_command(parts[1], payload)
    except Exception:  # pragma: no cover - never let a bad message kill the MQTT thread
        logger.exception("Failed handling message on topic %s", msg.topic)


_client.on_connect = _on_connect
_client.on_disconnect = _on_disconnect
_client.on_message = _on_message


def _publish(topic: str, payload: str, retain: bool, qos: int = 1) -> bool:
    """Best-effort, never raises. Returns False if paho reports a non-success
    return code, rather than passing silently.
    """
    try:
        info = _client.publish(topic, payload, qos=qos, retain=retain)
    except Exception as exc:  # pragma: no cover
        logger.warning("MQTT publish failed for %s: %s", topic, exc)
        return False
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        logger.error("MQTT publish to %s was not sent (%s)", topic, mqtt.error_string(info.rc))
        return False
    return True


def connect():
    # connect_async() defers the actual socket/DNS work to the network
    # loop thread and paho retries it automatically (see
    # reconnect_delay_set below) - unlike a plain connect(), a transient
    # failure here (e.g. mosquitto's DNS entry not ready yet at compose
    # startup) doesn't permanently strand this client with publishes
    # silently failing for the rest of the process lifetime.
    if not MQTT_USERNAME or not MQTT_PASSWORD:
        # The broker refuses anonymous logins, so this can't work - say so
        # once, loudly, instead of failing quietly forever.
        logger.error("MQTT_USERNAME/MQTT_PASSWORD are not set in .env - the broker will refuse this backend, "
                     "and no unlock, hold or lockdown command will reach any controller")
    _client.reconnect_delay_set(min_delay=1, max_delay=30)
    try:
        _client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
        _client.loop_start()
    except Exception as exc:  # pragma: no cover - best-effort connect
        logger.warning("MQTT connect failed: %s", exc)


def publish_allowlist(door_slug: str):
    """Retains a small trigger payload to avoid silently dropping larger messages
    on the firmware's fixed 2048-byte MQTT buffer. Controllers reconnecting
    later use this to immediately fetch current state via REST.
    """
    topic = f"doors/{door_slug}/allowlist"
    payload = json.dumps({"changed_at": utcnow().isoformat()})
    return _publish(topic, payload, retain=True)


def clear_door_topics(door_slug: str, discovery_topics: list) -> None:
    """A deleted door's retained messages would otherwise sit on the broker
    forever: Home Assistant keeps showing its entities, and a new door that
    later reuses the slug would inherit whatever was retained - including a
    lockdown/set ON. An empty retained payload is how MQTT deletes one."""
    base = f"doors/{door_slug}"
    for suffix in ("allowlist", "hold/set", "lockdown/set", "status", "hold/state",
                   "lockdown/state", "last_event", "position/state"):
        _publish(f"{base}/{suffix}", "", retain=True)
    for topic in discovery_topics:
        _publish(topic, "", retain=True)
    _lockdown_state.pop(door_slug, None)
    _last_status.pop(door_slug, None)
    _status_since.pop(door_slug, None)
    _recent_connects.pop(door_slug, None)
    _last_position.pop(door_slug, None)


def trigger_momentary_unlock(door_slug: str):
    """One-off 'buzz it open' — same relay pulse as a valid card swipe.
    Not retained: it's an action, not a state to replay on reconnect.
    QoS 0 for the same reason: paho keeps a QoS 1 message it couldn't send
    and delivers it on reconnect, which would open the door long after the
    click."""
    topic = f"doors/{door_slug}/unlock/set"
    return _publish(topic, "PRESS", retain=False, qos=0)


def set_hold_open(door_slug: str, active: bool):
    """Hold the door unlocked (or release the hold) until told otherwise
    — for scheduled windows like practice access. Retained so a
    controller that reconnects mid-window (e.g. after a brief WiFi
    drop) picks the current desired state back up automatically."""
    topic = f"doors/{door_slug}/hold/set"
    payload = "ON" if active else "OFF"
    with _own_holds_lock:
        _own_holds.setdefault(door_slug, []).append((payload, time.monotonic()))
    return _publish(topic, payload, retain=True)


def restart_controller(door_slug: str):
    """Ask the controller for this door to reboot itself. Not retained -
    an action, not a state to replay on reconnect (same as
    trigger_momentary_unlock). Used both by the admin GUI's manual
    Restart button and by services.py's heap_watch_loop automation."""
    topic = f"doors/{door_slug}/restart/set"
    return _publish(topic, "RESTART", retain=False, qos=0)  # never delivered late


def set_lockdown(door_slug: str, active: bool):
    """Force-deny all access at this door - badge reads AND remote
    unlock/hold commands, not just 'no hold-open' - until released.
    Retained so a controller that reconnects mid-lockdown (WiFi blip,
    OTA reboot) picks the current state back up automatically instead of
    silently returning to normal operation."""
    topic = f"doors/{door_slug}/lockdown/set"
    payload = "ON" if active else "OFF"
    return _publish(topic, payload, retain=True)
