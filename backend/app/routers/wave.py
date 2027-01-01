import datetime
import logging
import types
from concurrent.futures import ThreadPoolExecutor

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import models, schemas, services
from ..auth import get_actor, require_admin
from ..database import get_db
from ..clock import utcnow

# Wisenet WAVE VMS integration for camera lookup and best-effort denial
# bookmarking.
# Does not pull footage; bookmarks are markers for existing recordings.
# Multiple WaveServer rows are supported but usually unnecessary due to WAVE's
# System merging.
# Add multiple rows only for genuinely separate, unmerged WAVE Systems.
router = APIRouter(prefix="/api/admin/wave", tags=["wave"])

logger = logging.getLogger("wave")

REQUEST_TIMEOUT_S = 15.0
MAX_ERROR_BODY_CHARS = 2000


@router.get(
    "/servers",
    response_model=list[schemas.WaveServerOut],
    dependencies=[Depends(require_admin)],
)
def list_servers(db: Session = Depends(get_db)):
    return db.query(models.WaveServer).order_by(models.WaveServer.name).all()


@router.post(
    "/servers",
    response_model=schemas.WaveServerOut,
    dependencies=[Depends(require_admin)],
)
def create_server(payload: schemas.WaveServerIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    server = models.WaveServer(**payload.model_dump())
    db.add(server)
    db.flush()
    services.record_audit_log(
        db, actor, "create_wave_server", "wave_server", server.id, server.name, detail=f"url={server.server_url}"
    )
    db.commit()
    db.refresh(server)
    return server


@router.put(
    "/servers/{server_id}",
    response_model=schemas.WaveServerOut,
    dependencies=[Depends(require_admin)],
)
def update_server(
    server_id: int, payload: schemas.WaveServerIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    server = db.get(models.WaveServer, server_id)
    if not server:
        raise HTTPException(404, "server not found")
    if not payload.password and (
        payload.server_url != server.server_url
        or payload.username != server.username
        or payload.auth_type != server.auth_type
        or (server.verify_tls and not payload.verify_tls)
    ):
        # Otherwise the kept password could be pointed at a server the
        # caller controls and handed over by the next Test Connection.
        raise HTTPException(400, "re-enter the password when changing the server address, username, login type, or turning off TLS verification")
    for field, value in payload.model_dump().items():
        if field == "password" and not value:
            continue  # the stored password is never sent to the GUI, so blank = keep it
        setattr(server, field, value)
    server.updated_at = utcnow()
    services.record_audit_log(
        db, actor, "update_wave_server", "wave_server", server.id, server.name, detail=f"url={server.server_url}"
    )
    db.commit()
    db.refresh(server)
    return server


@router.delete("/servers/{server_id}", dependencies=[Depends(require_admin)])
def delete_server(server_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    server = db.get(models.WaveServer, server_id)
    if not server:
        raise HTTPException(404, "server not found")
    services.record_audit_log(db, actor, "delete_wave_server", "wave_server", server.id, server.name)
    db.delete(server)
    db.commit()
    return {"ok": True}


class WaveError(Exception):
    """Anything that went wrong talking to a Wave server - callers turn
    this into their own ok=False/502 response rather than a raw 500."""


# Fixed, not admin-configurable: Hanwha's own WAVE Sync cloud host, per its
# knowledgebase's own code sample (sync.wavevms.com/docs/developers/
# knowledgebase/278-how-does-authentication-work) - CLOUD_DOMAIN_NAME there
# is literally this value. Every WaveServer with auth_type="cloud" logs in
# against this one host regardless of where server_url itself points.
WAVE_SYNC_CLOUD_HOST = "https://sync.wavevms.com"


def _login(server: models.WaveServer) -> str:
    """WAVE is Hanwha's build of Nx Witness. REST v3 needs VMS 6.0 or newer. Both
    logins below return a Bearer token for /rest/v3/ calls; they differ only
    in how it is obtained.
    """
    if server.auth_type == "cloud":
        return _login_cloud(server)
    return _login_local(server)


# Bearer tokens for the denial-bookmark path, keyed by everything that
# would change which login they belong to. Without this every denied swipe
# re-sent the WAVE username/password - letting anyone on the LAN trigger a
# credential transmission at will (swipe any unknown card) while spoofing
# the NVR, since verify_tls is usually off for self-signed appliances.
_token_cache: dict[tuple, str] = {}


def _token_key(server: models.WaveServer) -> tuple:
    return (server.id, server.server_url, server.username, server.auth_type, server.updated_at)


def _cached_token(server: models.WaveServer) -> str:
    key = _token_key(server)
    token = _token_cache.get(key)
    if token is None:
        token = _login(server)
        for stale in [k for k in list(_token_cache) if k[0] == server.id]:
            _token_cache.pop(stale, None)  # another thread may have got there first
        _token_cache[key] = token
    return token


def _forget_token(server: models.WaveServer) -> None:
    _token_cache.pop(_token_key(server), None)


def _login_local(server: models.WaveServer) -> str:
    """Local or LDAP account created directly on this VMS Server.
    WaveSync/cloud accounts have no local password to check here.
    """
    url = f"{server.server_url.rstrip('/')}/rest/v3/login/sessions"
    try:
        resp = httpx.post(
            url,
            json={"username": server.username, "password": server.password, "setCookie": False},
            timeout=REQUEST_TIMEOUT_S,
            verify=server.verify_tls,
        )
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise WaveError(f"could not reach the Wave server: {exc}") from exc

    if resp.status_code != 200:
        raise WaveError(resp.text[:MAX_ERROR_BODY_CHARS])

    try:
        token = resp.json()["token"]
    except (ValueError, KeyError, TypeError) as exc:
        raise WaveError(f"unexpected login response: {exc}") from exc
    return token


def _login_cloud(server: models.WaveServer) -> str:
    """WAVE Sync (cloud) account - for a site with no way to create a local
    account on the server itself.
    1. GET {server_url}/rest/v3/system/info (unauthenticated) to read this
      server's own `cloudId` - confirms it's actually connected to WAVE Sync
      at all, and identifies *which* cloud system to authenticate against (a
      login attempt with no cloudId would be ambiguous/global).
    2. POST to the fixed WAVE_SYNC_CLOUD_HOST (never server_url - this call
      goes to the cloud, not the LAN appliance) for an OAuth2 password-grant
      token scoped to that cloudId. The resulting access_token is used exactly
      like a local session token afterward - same Bearer header, same
      /rest/v3/devices call in _list_devices().
    """
    info_url = f"{server.server_url.rstrip('/')}/rest/v3/system/info"
    try:
        resp = httpx.get(info_url, timeout=REQUEST_TIMEOUT_S, verify=server.verify_tls)
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise WaveError(f"could not reach the Wave server: {exc}") from exc
    if resp.status_code != 200:
        raise WaveError(resp.text[:MAX_ERROR_BODY_CHARS])
    try:
        cloud_id = resp.json().get("cloudId")
    except (ValueError, AttributeError) as exc:
        raise WaveError(f"unexpected response from the Wave server: {exc}") from exc
    if not cloud_id:
        raise WaveError("this server isn't connected to WAVE Sync (no cloud system id reported)")

    try:
        resp = httpx.post(
            f"{WAVE_SYNC_CLOUD_HOST}/cdb/oauth2/token",
            json={
                "grant_type": "password",
                "response_type": "token",
                "client_id": "3rdParty",
                "scope": f"cloudSystemId={cloud_id}",
                "username": server.username,
                "password": server.password,
            },
            timeout=REQUEST_TIMEOUT_S,
            # Always verified - this is Hanwha's own public cloud host with
            # a real cert, not the district's self-signed LAN appliance
            # server.verify_tls exists for.
        )
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise WaveError(f"could not reach WAVE Sync: {exc}") from exc
    if resp.status_code != 200:
        raise WaveError(resp.text[:MAX_ERROR_BODY_CHARS])
    try:
        return resp.json()["access_token"]
    except (ValueError, KeyError, TypeError) as exc:
        raise WaveError(f"unexpected WAVE Sync login response: {exc}") from exc


def _list_devices(server: models.WaveServer, token: str) -> list[dict]:
    # Returns every device in the (possibly merged, multi-server) System
    # this server belongs to, each tagged with its own serverId - see the
    # module docstring on why most sites don't need a second WaveServer row.
    url = f"{server.server_url.rstrip('/')}/rest/v3/devices"
    try:
        resp = httpx.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=REQUEST_TIMEOUT_S,
            verify=server.verify_tls,
        )
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise WaveError(f"could not reach the Wave server: {exc}") from exc

    if resp.status_code != 200:
        raise WaveError(resp.text[:MAX_ERROR_BODY_CHARS])

    try:
        devices = resp.json()
        if not isinstance(devices, list):
            raise ValueError("expected a JSON array")
    except (ValueError, TypeError) as exc:
        raise WaveError(f"unexpected response body: {exc}") from exc
    return devices


WAVE_SYNC_VIEW_BASE = "https://sync.wavevms.com/systems"


def _cache_cloud_id(db: Session, server: models.WaveServer) -> None:
    """Best-effort refresh of WaveServer.cloud_id.
    Called from test_connection() only; /rest/v3/system/info requires no auth.
    Skipped in list_cameras()/create_denial_bookmark() to avoid overhead on
    hot paths, as cloud_id changes rarely.
    """
    try:
        url = f"{server.server_url.rstrip('/')}/rest/v3/system/info"
        resp = httpx.get(url, timeout=REQUEST_TIMEOUT_S, verify=server.verify_tls)
        if resp.status_code != 200:
            return
        cloud_id = resp.json().get("cloudId")
    except (httpx.RequestError, httpx.InvalidURL, ValueError, AttributeError):
        return
    if cloud_id and cloud_id != server.cloud_id:
        server.cloud_id = cloud_id
        db.commit()


def view_url(server: models.WaveServer, camera_id: str, occurred_at: datetime.datetime) -> str | None:
    """Returns a deep link to a camera at a specific epoch time, or None if the
    server's cloud_id is not cached. The URL format is
    https://sync.wavevms.com/systems/<cloudId>/view/<cameraId>?time=<epochMs>.
    Callers should omit the link rather than erroring if None is returned.
    """
    if not server.cloud_id:
        return None
    # occurred_at is naive-UTC (see create_denial_bookmark()'s comment on
    # the same conversion) - must be tagged UTC explicitly before
    # .timestamp(), not left to the process's local timezone.
    occurred_at_utc = occurred_at.replace(tzinfo=datetime.timezone.utc)
    time_ms = int(occurred_at_utc.timestamp() * 1000)
    # Defense in depth against a Door.wave_camera_id saved before
    # list_cameras() started normalizing this (see its comment) - a
    # stale bracketed id already in the database would otherwise keep
    # producing a dead link until someone re-picks the camera.
    camera_id = camera_id.strip("{}")
    return f"{WAVE_SYNC_VIEW_BASE}/{server.cloud_id}/view/{camera_id}?time={time_ms}"


def camera_link_for_door(db: Session, door: models.Door, occurred_at: datetime.datetime) -> str | None:
    """Single-event convenience wrapper around view_url() for callers that
    have exactly one door/moment in hand (notifications.py's per-swipe
    email hooks) - not for admin.py's list_events(), which prefetches
    Door/WaveServer maps once for a whole page of results instead of
    querying per row. Same "no camera, no cached cloud_id -> just None"
    fallback as view_url()."""
    if not door.wave_camera_id or not door.wave_server_id:
        return None
    server = db.get(models.WaveServer, door.wave_server_id)
    if not server:
        return None
    return view_url(server, door.wave_camera_id, occurred_at)


@router.post(
    "/servers/{server_id}/test-connection",
    response_model=schemas.WaveTestOut,
    dependencies=[Depends(require_admin)],
)
def test_connection(server_id: int, db: Session = Depends(get_db)):
    server = db.get(models.WaveServer, server_id)
    if not server:
        raise HTTPException(404, "server not found")
    try:
        token = _login(server)
        devices = _list_devices(server, token)
    except WaveError as exc:
        return schemas.WaveTestOut(ok=False, error=str(exc))
    _cache_cloud_id(db, server)
    return schemas.WaveTestOut(ok=True, camera_count=len(devices))


@router.get(
    "/cameras",
    response_model=list[schemas.WaveCameraOut],
    dependencies=[Depends(require_admin)],
)
def list_cameras(db: Session = Depends(get_db)):
    """Every device every configured server reports, not just those typed
    "Camera": some WAVE versions omit the type, and a list that is too long
    beats a hidden camera. A server that fails is skipped, unless they all
    fail.
    """
    servers = db.query(models.WaveServer).all()
    if not servers:
        raise HTTPException(400, "add a Wave server connection first")

    cameras: list[schemas.WaveCameraOut] = []
    errors: list[str] = []
    for server in servers:
        try:
            # The cached token, not a fresh login per Doors-tab load: with
            # verify_tls usually off, every login is the password sent to
            # whatever answers at that address.
            try:
                devices = _list_devices(server, _cached_token(server))
            except WaveError:
                _forget_token(server)  # expired or revoked - log in once more
                devices = _list_devices(server, _cached_token(server))
        except WaveError as exc:
            errors.append(f"{server.name}: {exc}")
            continue
        for d in devices:
            if not isinstance(d, dict):
                continue
            # Strip braces from device IDs. Some drivers report Windows-GUID
            # format ("{...}") which the web client's view/<id> route does not
            # recognize. Normalize here so consumers like view_url() and the
            # Doors-tab picker do not need to handle it.
            device_id = str(d.get("id") or "").strip("{}")
            name = d.get("name")
            if not device_id or not name:
                continue
            cameras.append(schemas.WaveCameraOut(
                id=device_id, name=name, server_id=server.id, server_name=server.name
            ))

    if errors and not cameras:
        raise HTTPException(502, "; ".join(errors))
    return sorted(cameras, key=lambda c: (c.server_name, c.name))


# Denials only. The camera records anyway; a bookmark just makes a moment easy
# to find, and one per granted swipe would be noise.
BOOKMARK_LEAD_MS = 5_000  # start the bookmark a few seconds before the swipe
BOOKMARK_DURATION_MS = 15_000  # ...and run it a few seconds past it


# One worker, so bookmarks go out in order and a dead WAVE server can tie
# up at most one thread - never the controller's own request.
_bookmark_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wave-bookmark")


def create_denial_bookmark(db: Session, door: models.Door, event: models.AccessEvent) -> None:
    """Best-effort: must never fail or slow the controller's event-report call.
    HTTP calls to WAVE (up to three, 15s timeout each) run on a background
    thread.
    Silently does nothing if door has no camera assigned or its camera's
    server connection was deleted (wave_server_id NULL).
    """
    if not door.wave_camera_id or not door.wave_server_id:
        return
    server = db.get(models.WaveServer, door.wave_server_id)
    if not server:
        return
    # Plain copies: the worker runs after this request's DB session is gone.
    server_copy = types.SimpleNamespace(
        id=server.id, server_url=server.server_url, username=server.username, password=server.password,
        auth_type=server.auth_type, verify_tls=server.verify_tls, updated_at=server.updated_at,
    )
    door_copy = types.SimpleNamespace(name=door.name, slug=door.slug, wave_camera_id=door.wave_camera_id)
    event_copy = types.SimpleNamespace(occurred_at=event.occurred_at, card_number=event.card_number)
    _bookmark_pool.submit(_post_denial_bookmark, server_copy, door_copy, event_copy)


def _post_denial_bookmark(server, door, event) -> None:
    try:
        # occurred_at is naive-UTC (same convention as every other
        # datetime in this app, e.g. models.py's utcnow() defaults) - .timestamp()
        # on a naive datetime assumes the *process's local* timezone, so
        # it must be tagged UTC explicitly first rather than relying on
        # the container happening to run in UTC.
        occurred_at_utc = event.occurred_at.replace(tzinfo=datetime.timezone.utc)
        start_ms = int(occurred_at_utc.timestamp() * 1000) - BOOKMARK_LEAD_MS
        # Same bracketed-id defense as view_url() - see list_cameras()'s
        # comment on where this actually gets normalized going forward.
        camera_id = door.wave_camera_id.strip("{}")
        url = f"{server.server_url.rstrip('/')}/rest/v3/devices/{camera_id}/bookmarks"
        body = {
            "name": "Access denied",
            "description": f"{door.name}: card {event.card_number}",
            "startTimeMs": start_ms,
            "durationMs": BOOKMARK_DURATION_MS,
            "tags": ["access-denied", door.slug],
        }

        def post(token: str) -> httpx.Response:
            return httpx.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json=body,
                timeout=REQUEST_TIMEOUT_S,
                verify=server.verify_tls,
            )

        resp = post(_cached_token(server))
        if resp.status_code == 401:  # token expired - log in again, once
            _forget_token(server)
            resp = post(_cached_token(server))
        if resp.status_code not in (200, 201):
            logger.warning(
                "Wave bookmark create failed for door %s: HTTP %s %s",
                door.slug, resp.status_code, resp.text[:200],
            )
    except (WaveError, httpx.RequestError, httpx.InvalidURL) as exc:
        logger.warning("Wave bookmark create failed for door %s: %s", door.slug, exc)
    except Exception:  # a worker thread has nobody to raise to
        logger.exception("Wave bookmark create failed for door %s", door.slug)
