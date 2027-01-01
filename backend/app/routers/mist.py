import datetime
import logging
import re

import httpx
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from .. import models, schemas, services
from ..auth import get_actor, require_admin
from ..database import get_db
from ..clock import from_timestamp, utcnow

# Read-only Juniper Mist integration: which access point a controller is on,
# for the Controllers tab (services.mist_sync_loop()). A read-only API token
# is enough.
router = APIRouter(prefix="/api/admin/mist", tags=["mist"])

logger = logging.getLogger("mist")

# Global API host ("Global 01" region) - correct for most US-based orgs.
# A different region (e.g. EMEA 01, APAC) would need this rewritten to that
# region's own host; no admin-facing setting for it since this project has
# exactly one real deployment and Test Connection below is how you'd find
# out this needs changing (a 401/404 against the right org_id despite a
# correct-looking key is the tell).
MIST_API_BASE = "https://api.mist.com/api/v1"
REQUEST_TIMEOUT_S = 15.0


class MistError(Exception):
    pass


def _headers(api_key: str) -> dict:
    return {"Authorization": f"Token {api_key}", "Content-Type": "application/json"}


def normalize_mac(mac: str) -> str:
    """Mist's API normalizes every MAC to lowercase with no separators
    (e.g. "90ec7747aabb"), confirmed against Mist's own OpenAPI examples -
    while Controller.mac_address is stored exactly as the ESP32's
    WiFi.macAddress() reports it (colon-separated, uppercase, e.g.
    "90:EC:77:47:AA:BB"). Normalize both sides through this before
    comparing, rather than assuming either side's casing/formatting."""
    return re.sub(r"[^0-9a-f]", "", mac.lower())


def _get(path: str, api_key: str, params: dict | None = None) -> dict:
    data = _request(path, api_key, params)
    if not isinstance(data, dict):
        raise MistError("Mist API sent an unexpected response shape")
    return data


def _get_list(path: str, api_key: str, params: dict | None = None) -> list:
    data = _request(path, api_key, params)
    if not isinstance(data, list):
        raise MistError("Mist API sent an unexpected response shape")
    return data


def _request(path: str, api_key: str, params: dict | None = None):
    try:
        resp = httpx.get(
            f"{MIST_API_BASE}{path}", headers=_headers(api_key), params=params or {},
            timeout=REQUEST_TIMEOUT_S,
        )
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise MistError(f"could not reach the Mist API: {exc}") from exc
    if resp.status_code == 401:
        raise MistError("Mist rejected the API key (401 Unauthorized)")
    if resp.status_code == 404:
        raise MistError("Mist org not found (404) - check the org ID")
    if resp.status_code != 200:
        raise MistError(f"Mist API error {resp.status_code}: {resp.text[:500]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise MistError(f"Mist API sent something that isn't JSON: {exc}") from exc
    return data


def get_org_name(org_id: str, api_key: str) -> str:
    return _get(f"/orgs/{org_id}", api_key).get("name") or org_id


def fetch_client_ap_macs(
    org_id: str, api_key: str
) -> dict[str, tuple[str, datetime.datetime | None, str | None]]:
    """Every wireless client Mist has seen in the last day: normalized client MAC
    -> (normalized AP MAC, when, Mist site id). Stops at 1000 clients with no
    paging, which is enough for a display feature.
    """
    data = _get(f"/orgs/{org_id}/clients/search", api_key, params={"duration": "1d", "limit": 1000})
    out: dict[str, tuple[str, datetime.datetime | None, str | None]] = {}
    for item in data.get("results", []):
        mac = item.get("mac")
        ap_mac = item.get("last_ap")
        if not mac or not ap_mac:
            continue
        ts = item.get("timestamp")
        seen_at = from_timestamp(ts) if isinstance(ts, (int, float)) else None
        out[normalize_mac(mac)] = (normalize_mac(ap_mac), seen_at, item.get("site_id"))
    return out


def fetch_client_by_mac(
    org_id: str, mac: str, api_key: str
) -> tuple[str, datetime.datetime | None, str | None] | None:
    """One client's (AP MAC, when, site id), the same shape as
    fetch_client_ap_macs(). The bulk search stops at 1000 clients, and a
    school district passes that in a day, so a controller can be missing
    from it; services.py asks for those one at a time."""
    data = _get(
        f"/orgs/{org_id}/clients/search", api_key,
        params={"mac": normalize_mac(mac), "duration": "1d", "limit": 1},
    )
    for item in data.get("results", []):
        ap_mac = item.get("last_ap")
        if not ap_mac:
            continue
        ts = item.get("timestamp")
        seen_at = from_timestamp(ts) if isinstance(ts, (int, float)) else None
        return (normalize_mac(ap_mac), seen_at, item.get("site_id"))
    return None


def fetch_site_client_signal(site_id: str, api_key: str) -> dict[str, tuple[int, datetime.datetime | None]]:
    """How strongly the APs hear each client currently associated at one
    site: normalized client MAC -> (rssi dBm, when Mist last updated it).
    The org-wide clients/search above carries no signal figures; this
    per-site call does."""
    out: dict[str, tuple[int, datetime.datetime | None]] = {}
    for item in _get_list(f"/sites/{site_id}/stats/clients", api_key, params={"limit": 1000}):
        mac = item.get("mac")
        rssi = item.get("rssi")
        if not mac or not isinstance(rssi, (int, float)) or not -127 <= rssi < 0:
            continue
        ts = item.get("last_seen")
        seen_at = from_timestamp(ts) if isinstance(ts, (int, float)) else None
        out[normalize_mac(mac)] = (int(round(rssi)), seen_at)
    return out


def fetch_client_events(site_id: str, mac: str, api_key: str, duration: str = "1h") -> list[dict]:
    """Mist's connection events for one wireless client (associations,
    deauths with their 802.11 reason, handshake timeouts, DHCP...), oldest
    first: [{"at", "type", "ap", "rssi", "text"}]. For the Controllers tab's
    Wi-Fi diagnostics (link_diag.py)."""
    data = _get(
        f"/sites/{site_id}/clients/events/search",
        api_key,
        params={"mac": normalize_mac(mac), "duration": duration, "limit": 500},
    )
    out = []
    for item in data.get("results", []):
        ts = item.get("timestamp")
        kind = item.get("type")
        if not isinstance(ts, (int, float)) or not isinstance(kind, str):
            continue
        rssi = item.get("rssi")
        out.append(
            {
                "at": from_timestamp(ts),
                "type": kind[:60],
                "ap": normalize_mac(item["ap"]) if isinstance(item.get("ap"), str) else None,
                "rssi": int(rssi) if isinstance(rssi, (int, float)) and -127 <= rssi < 0 else None,
                "text": item.get("text") if isinstance(item.get("text"), str) else None,
            }
        )
    out.sort(key=lambda e: e["at"])
    return out


def fetch_site_ap_radios(site_id: str, api_key: str) -> dict[str, str]:
    """Radio MAC -> AP name for every AP at a site. An AP's BSSIDs are the
    16 addresses starting at each radio's MAC, so this names the APs a
    controller reports in its scans."""
    out = {}
    for ap in _get_list(f"/sites/{site_id}/stats/devices", api_key, params={"type": "ap", "limit": 1000}):
        name = ap.get("name")
        if not name:
            continue
        for radio in (ap.get("radio_stat") or {}).values():
            if isinstance(radio, dict) and isinstance(radio.get("mac"), str):
                out[normalize_mac(radio["mac"])] = name
    return out


def fetch_ap_names(org_id: str, api_key: str) -> dict[str, str]:
    """mac -> display name for every device in the org (APs, switches,
    gateways all mixed together - this endpoint's response schema has no
    type field to filter by). Harmless: only entries that actually match a
    client's last_ap above ever get used, and that's only ever a real AP."""
    data = _get(f"/orgs/{org_id}/devices", api_key)
    return {
        normalize_mac(d["mac"]): d["name"]
        for d in data.get("results", [])
        if d.get("mac") and d.get("name")
    }


def _get_settings(db: Session) -> models.MistSettings:
    settings = db.get(models.MistSettings, 1)
    if not settings:
        settings = models.MistSettings(id=1)
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


@router.get("/settings", response_model=schemas.MistSettingsOut, dependencies=[Depends(require_admin)])
def get_mist_settings(db: Session = Depends(get_db)):
    settings = _get_settings(db)
    return schemas.MistSettingsOut(
        org_id=settings.org_id, api_key_set=bool(settings.api_key), updated_at=settings.updated_at
    )


@router.put("/settings", response_model=schemas.MistSettingsOut, dependencies=[Depends(require_admin)])
def update_mist_settings(
    payload: schemas.MistSettingsIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    settings = _get_settings(db)
    settings.org_id = (payload.org_id or "").strip() or None
    if payload.clear_api_key:
        settings.api_key = None
    elif (payload.api_key or "").strip():
        settings.api_key = payload.api_key.strip()
    settings.updated_at = utcnow()
    services.record_audit_log(
        db, actor, "update_mist_settings", "mist_settings",
        detail=f"org={payload.org_id or '-'} key={'changed' if payload.api_key else 'cleared' if payload.clear_api_key else 'kept'}",
    )
    db.commit()
    db.refresh(settings)
    return schemas.MistSettingsOut(
        org_id=settings.org_id, api_key_set=bool(settings.api_key), updated_at=settings.updated_at
    )


@router.post("/test", response_model=schemas.MistTestOut, dependencies=[Depends(require_admin)])
def test_mist_connection(db: Session = Depends(get_db)):
    settings = _get_settings(db)
    if not settings.org_id or not settings.api_key:
        return schemas.MistTestOut(ok=False, error="set an org ID and API key first")
    try:
        org_name = get_org_name(settings.org_id, settings.api_key)
    except MistError as exc:
        return schemas.MistTestOut(ok=False, error=str(exc))
    return schemas.MistTestOut(ok=True, org_name=org_name)
