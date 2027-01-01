"""Per-controller MQTT credentials and broker ACLs.
Each controller gets a unique username (ctl-<id>) and password derived via
HMAC(server_secret, controller_api_key).
Passwords are not stored; controllers fetch them over TLS from GET
/api/controller/mqtt-credentials.
Mosquitto uses generated passwd and acl files in the shared auth directory.
Files are regenerated at startup, on controller claim/reassign/remove, and
periodically via services.mqtt_auth_sync_loop.
SIGHUP reloads Mosquitto (connections stay up); revoked ACLs take effect
immediately on next publish/deliver.
Backend uses shared .env credentials (MQTT_USERNAME/MQTT_PASSWORD).
Integrations get named, revocable logins via models.MqttIntegration, scoped to
read-only or read+control (never lockdown/restart/allow-list).
"""

import base64
import hashlib
import hmac
import logging
import os
import re
import threading
from typing import Optional

from sqlalchemy.orm import Session

from . import models

logger = logging.getLogger("mqtt_auth")

AUTH_DIR = os.environ.get("MQTT_AUTH_DIR", "/mosquitto-auth")
MQTT_USERNAME = os.environ.get("MQTT_USERNAME", "")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")
# Secret the per-device passwords are derived from. Defaults to the admin
# key (already a strong server-side secret every deployment has); set
# MQTT_DEVICE_SECRET to decouple the two so rotating one doesn't rotate the
# other (devices recover on their own either way - see main.cpp).
DEVICE_SECRET = os.environ.get("MQTT_DEVICE_SECRET") or os.environ.get("ADMIN_API_KEY", "")

# Broker files are read by Mosquitto after it drops to its own uid.
MOSQUITTO_UID = int(os.environ.get("MQTT_BROKER_UID", "1883"))
MOSQUITTO_GID = int(os.environ.get("MQTT_BROKER_GID", "1883"))

# A slug ends up inside MQTT topic names and ACL lines. Anything with an
# MQTT wildcard (+ #), a topic separator, or whitespace would either break
# the topic or - worse - widen the ACL, so such a door is left out of the
# ACL entirely (its controller simply gets no topic access) rather than
# trusted.
_SAFE_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")


def is_safe_slug(slug: str) -> bool:
    return bool(_SAFE_SLUG.fullmatch(slug or ""))


# Discovery entities a controller publishes for its own door (main.cpp's
# publishHaDiscovery): (component, object-id suffix). Listed explicitly so
# a compromised controller can announce only ITS OWN Home Assistant
# entities, not arbitrary ones.
_DISCOVERY = [
    ("button", "unlock"),
    ("binary_sensor", "status"),
    ("sensor", "last_access"),
    ("switch", "hold"),
    ("lock", "lock"),
    ("binary_sensor", "lockdown"),
]


def discovery_topics(slug: str) -> list:
    return [f"homeassistant/{component}/door_{slug}_{suffix}/config" for component, suffix in _DISCOVERY]


def device_username(controller: models.Controller) -> str:
    return f"ctl-{controller.id}"


def device_password(controller: models.Controller) -> Optional[str]:
    if not controller.api_key or not DEVICE_SECRET:
        return None
    msg = f"mqtt-device-v1|{controller.id}|{controller.api_key}".encode()
    digest = hmac.new(DEVICE_SECRET.encode(), msg, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:24]).decode()  # 32 chars


def integration_username(integration: models.MqttIntegration) -> str:
    return f"integ-{integration.id}"


def integration_password(integration: models.MqttIntegration) -> Optional[str]:
    """Same derive-don't-store shape as device_password() above, with its
    own version-prefixed domain (mqtt-integration-v1) so the two can never
    collide even if an id and a secret_key happened to coincide."""
    if not integration.secret_key or not DEVICE_SECRET:
        return None
    msg = f"mqtt-integration-v1|{integration.id}|{integration.secret_key}".encode()
    digest = hmac.new(DEVICE_SECRET.encode(), msg, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:24]).decode()


def mosquitto_hash(username: str, password: str) -> str:
    """Mosquitto 2.x password-file entry: PBKDF2-HMAC-SHA512, 101 rounds,
    12-byte salt (mosquitto_passwd's own format, `$7$`). The salt is
    derived from the username + server secret instead of random so an
    unchanged credential always renders to identical bytes - otherwise
    every regeneration would look like a change and reload the broker."""
    salt = hmac.new(DEVICE_SECRET.encode() or b"x", f"salt|{username}".encode(), hashlib.sha256).digest()[:12]
    dk = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 101, dklen=64)
    return f"$7${101}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def _controller_slugs(controller: models.Controller) -> list:
    slugs = []
    for relay in getattr(controller, "relays", []) or []:
        door = getattr(relay, "door", None)
        if door is not None and door.slug and door.slug not in slugs:
            slugs.append(door.slug)
    return slugs


def render(db: Session) -> tuple:
    """(passwd_text, acl_text) for the broker, from the current DB + env."""
    passwd = []
    acl = [
        "# Generated by the backend (app/mqtt_auth.py) - do not edit by hand.",
        "# Regenerated on startup, on every controller change, and every minute.",
    ]
    if MQTT_USERNAME and MQTT_PASSWORD:
        passwd.append(f"{MQTT_USERNAME}:{mosquitto_hash(MQTT_USERNAME, MQTT_PASSWORD)}")
        acl += ["", "# backend + Home Assistant (shared credential from .env)", f"user {MQTT_USERNAME}", "topic readwrite #"]
    controllers = db.query(models.Controller).filter(models.Controller.api_key.isnot(None)).order_by(models.Controller.id).all()
    for c in controllers:
        pw = device_password(c)
        if not pw:
            continue
        user = device_username(c)
        passwd.append(f"{user}:{mosquitto_hash(user, pw)}")
        acl += ["", f"# controller {c.id}", f"user {user}"]
        for slug in _controller_slugs(c):
            if not is_safe_slug(slug):
                logger.warning("door slug %r isn't safe for MQTT topics - controller %s gets no topic access for it", slug, c.id)
                continue
            base = f"doors/{slug}"
            acl += [
                f"topic readwrite {base}/status",  # read: to correct a late "offline" from another board
                f"topic write {base}/hold/state",
                f"topic write {base}/lockdown/state",
                f"topic write {base}/last_event",
                f"topic write {base}/position/state",
                f"topic write {base}/heartbeat",
                f"topic write {base}/diag",
                f"topic read {base}/allowlist",
                f"topic read {base}/unlock/set",
                f"topic read {base}/hold/set",
                f"topic read {base}/lockdown/set",
                f"topic read {base}/restart/set",
            ]
            acl += [f"topic write {topic}" for topic in discovery_topics(slug)]
    integrations = db.query(models.MqttIntegration).order_by(models.MqttIntegration.id).all()
    for integ in integrations:
        pw = integration_password(integ)
        if not pw:
            continue
        user = integration_username(integ)
        passwd.append(f"{user}:{mosquitto_hash(user, pw)}")
        acl += [
            "",
            f"# integration {integ.id} ({' '.join(integ.name.split())})",
            f"user {user}",
            "topic read doors/+/status",
            "topic read doors/+/hold/state",
            "topic read doors/+/lockdown/state",
            "topic read doors/+/last_event",
            "topic read doors/+/position/state",
            "topic read homeassistant/#",
        ]
        if integ.permission == "control":
            acl += ["topic write doors/+/unlock/set", "topic write doors/+/hold/set"]
    # Each entry must be exactly one line: a CR/LF smuggled in through any
    # DB-sourced value would add its own passwd/ACL directive.
    for line in passwd + acl:
        if "\n" in line or "\r" in line:
            raise ValueError("refusing to render broker auth files: line contains a newline")
    return "\n".join(passwd) + ("\n" if passwd else ""), "\n".join(acl) + "\n"


def _write_if_changed(path: str, text: str) -> bool:
    data = text.encode()
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return False
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chown(tmp, MOSQUITTO_UID, MOSQUITTO_GID)
    except (PermissionError, OSError):
        pass  # not root (dev/test) - the broker's entrypoint re-owns these on start anyway
    os.replace(tmp, path)
    return True


# Requests and the periodic loop both sync. Rendering is inside the lock too,
# or a slower pass could write back what a newer one had just revoked.
_sync_lock = threading.Lock()


def sync(db: Session) -> bool:
    """Regenerate the broker's passwd/acl from the DB. Returns True if
    anything changed. ACL first: a device that authenticates a moment
    before its rules exist would just be denied, whereas rules that
    outlive a removed password grant nothing (no such login)."""
    with _sync_lock:
        passwd_text, acl_text = render(db)
        changed_acl = _write_if_changed(os.path.join(AUTH_DIR, "acl"), acl_text)
        changed_pw = _write_if_changed(os.path.join(AUTH_DIR, "passwd"), passwd_text)
    if changed_acl or changed_pw:
        logger.info("mqtt broker auth files updated (%s)", ", ".join(n for n, c in (("acl", changed_acl), ("passwd", changed_pw)) if c))
    return changed_acl or changed_pw


def sync_best_effort(db: Session) -> None:
    """Never raises - a missing auth mount (dev setup) or a transient DB
    hiccup must not fail the admin action that triggered it; the periodic
    loop picks it up on the next tick."""
    try:
        sync(db)
    except Exception as exc:
        logger.warning("could not update mqtt broker auth files: %s", exc)
