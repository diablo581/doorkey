"""Link diagnostics: why a controller's Wi-Fi/broker link drops.
Two sources feed models.ControllerLinkLog:
- the board itself, on `doors/<slug>/diag` (firmware's linkLogAdd() /
  sendDiagnostics()): every Wi-Fi drop with the driver's reason code, every
  broker drop or failed connect, roams, and scans of the APs it can hear;
- Mist, which sees the other side: deauths, handshake timeouts and
  transmission failures for the controller's MAC (services.mist_sync_loop).
"""

import datetime
import json
import logging
import os
import threading

import httpx

from sqlalchemy.orm import Session

from . import models
from .clock import utcnow
from .database import SessionLocal

logger = logging.getLogger(__name__)

LINK_LOG_KEEP_DAYS = 14

# ESP-IDF 5.5 wifi_err_reason_t (esp_wifi_types_generic.h). The 1-xx range is
# the 802.11 reason code the AP (or the board) sent; 200+ are the driver's own.
WIFI_REASONS = {
    1: "unspecified",
    2: "authentication expired",
    3: "deauthenticated: station leaving",
    4: "disassociated: inactivity",
    5: "AP has too many clients",
    6: "class 2 frame from non-authenticated station",
    7: "class 3 frame from non-associated station",
    8: "disassociated: station leaving",
    9: "association before authentication",
    10: "power capability not acceptable",
    11: "supported channels not acceptable",
    12: "BSS transition",
    13: "invalid element",
    14: "MIC failure",
    15: "4-way handshake timeout",
    16: "group key handshake timeout",
    17: "handshake element differs",
    18: "invalid group cipher",
    19: "invalid pairwise cipher",
    20: "invalid AKMP",
    23: "802.1X authentication failed",
    24: "cipher suite rejected",
    34: "too many missed ACKs",
    39: "timeout",
    200: "beacon timeout (AP not heard)",
    201: "no AP found",
    202: "authentication failed",
    203: "association failed",
    204: "handshake timeout",
    205: "connection failed",
    206: "AP TSF reset",
    207: "roaming",
    208: "association comeback time too long",
    209: "SA query timeout",
    210: "no AP found with compatible security",
    211: "no AP found in auth-mode threshold",
    212: "no AP found in RSSI threshold",
}

# PubSubClient state() codes.
MQTT_STATES = {
    -4: "no reply from the broker (keepalive timeout)",
    -3: "connection lost",
    -2: "could not connect (network or TLS)",
    -1: "disconnected",
    1: "broker refused: protocol version",
    2: "broker refused: client id",
    3: "broker unavailable",
    4: "broker refused: bad username/password",
    5: "broker refused: not authorized",
}

# Firmware LinkLogKind.
DEVICE_KINDS = {
    1: "wifi_lost",
    2: "wifi_joined",
    3: "mqtt_lost",
    4: "mqtt_failed",
    5: "heartbeat_failed",
    6: "roam",
    7: "roam_fallback",  # firmware before 2026-12-29
    8: "radio_restart",
}


# Xtensa EXCCAUSE values (the ones a crash on this board can produce).
EXCEPTION_CAUSES = {
    0: "illegal instruction",
    2: "instruction fetch error",
    3: "load/store error",
    4: "level-1 interrupt",
    5: "alloca",
    6: "integer divide by zero",
    8: "privileged instruction",
    9: "unaligned load or store",
    12: "instruction fetch from a bad address (PIF data error)",
    13: "load/store from a bad address (PIF data error)",
    14: "instruction fetch from a bad address (PIF address error)",
    15: "load/store from a bad address (PIF address error)",
    20: "instruction fetch prohibited",
    28: "load from a prohibited address (often a null pointer)",
    29: "store to a prohibited address (often a null pointer)",
}

FIRMWARE_BUILDER_URL = os.getenv("FIRMWARE_BUILDER_URL", "http://firmware-builder:8001")


def describe_crash(crash: dict) -> str:
    task = crash.get("task") or "?"
    pc = crash.get("pc") or 0
    cause = crash.get("cause")
    text = f"Crashed in task \"{task}\" at 0x{pc:08x}"
    if isinstance(cause, int):
        text += f": {EXCEPTION_CAUSES.get(cause, f'exception cause {cause}')}"
        if cause in (28, 29) and isinstance(crash.get("vaddr"), int):
            text += f" (address 0x{crash['vaddr']:08x})"
    build = crash.get("ver") or ""
    sha = crash.get("sha") or ""
    text += f". Build {build or 'unknown'}" + (f" (ELF {sha[:16]})" if sha else "")
    if crash.get("bt_corrupt"):
        text += ". Call chain is incomplete (stack was corrupted)"
    return text


def symbolize_crash_row(row_id: int, crash: dict) -> None:
    """Asks firmware-builder to turn the crash's addresses into function
    names with the crashed build's archived symbols, and appends them to the
    row. Runs in its own thread; a builder that is busy or has no symbols for
    that build just leaves the addresses."""
    addresses = [crash.get("pc")] + list(crash.get("bt") or [])
    addresses = [a for a in addresses if isinstance(a, int) and a > 0]
    try:
        resp = httpx.post(
            f"{FIRMWARE_BUILDER_URL}/symbolize",
            json={"elf_sha": crash.get("sha") or "", "version": crash.get("ver") or "", "addresses": addresses},
            timeout=60,
        )
        if resp.status_code == 200:
            data = resp.json()
            extra = f"\nSymbols from build {data.get('version')}:\n" + "\n".join(data.get("lines") or [])
        else:
            extra = "\nNo symbols for this build; addresses: " + " ".join(f"0x{a:08x}" for a in addresses)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("crash symbolization failed: %s", exc)
        extra = "\nCould not reach the firmware builder for symbols; addresses: " + " ".join(
            f"0x{a:08x}" for a in addresses
        )
    db = SessionLocal()
    try:
        row = db.get(models.ControllerLinkLog, row_id)
        if row is not None:
            row.detail = ((row.detail or "") + extra)[:8000]
            db.commit()
    finally:
        db.close()


def _hex_bssid(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.lower()
    if len(value) != 12 or any(ch not in "0123456789abcdef" for ch in value) or value == "0" * 12:
        return None
    return value


def _int(value, low: int, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        return None
    return value


def describe_device_entry(kind: str, code: int) -> str:
    if kind == "wifi_lost":
        return f"Wi-Fi lost: {WIFI_REASONS.get(code, f'reason {code}')} ({code})"
    if kind == "wifi_joined":
        return "Wi-Fi joined"
    if kind == "mqtt_lost":
        return f"Broker session ended: {MQTT_STATES.get(code, f'state {code}')}"
    if kind == "mqtt_failed":
        return f"Broker connect failed: {MQTT_STATES.get(code, f'state {code}')}"
    if kind == "heartbeat_failed":
        return "Heartbeat could not be sent; dropped the broker session"
    if kind == "roam":
        why = "repeated drops on the previous AP" if code == 1 else "weak signal"
        return f"Moved to another AP ({why})"
    if kind == "roam_fallback":
        return "Chosen AP stopped answering; joining any AP"
    if kind == "radio_restart":
        failed = " (the driver refused to stop or start)" if code == 1 else ""
        return f"Wi-Fi stayed down; restarted the radio{failed}"
    return kind


# ---- AP names for BSSIDs ----------------------------------------------------
# AP names for BSSIDs. BSSIDs are in a block of 16 starting at each radio's
# MAC. Filled by Mist sync; empty if Mist isn't configured.
_radio_lock = threading.Lock()
_radio_names: dict[int, str] = {}


def set_radio_names(radios: dict[str, str]) -> None:
    table = {}
    for mac, name in radios.items():
        try:
            table[int(mac, 16)] = name
        except ValueError:
            continue
    with _radio_lock:
        _radio_names.clear()
        _radio_names.update(table)


def ap_name_for_bssid(bssid: str | None) -> str | None:
    if not bssid:
        return None
    try:
        value = int(bssid, 16)
    except ValueError:
        return None
    with _radio_lock:
        for start, name in _radio_names.items():
            if start <= value < start + 16:
                return name
    return None


# ---- Device reports ----------------------------------------------------------


def apply_device_report(db: Session, controller: models.Controller, data: dict, now: datetime.datetime) -> list:
    """One `doors/<slug>/diag` message: a crash report, a scan, or a batch
    of log entries. `ago` (seconds) is relative to when the board sent it.
    Returns [(row, crash)] for crash rows still to be symbolized (after the
    caller commits - see symbolize_crash_row())."""
    pending = []
    crash = data.get("crash")
    if isinstance(crash, dict):
        clean = {
            "task": str(crash.get("task") or "")[:16],
            "pc": _int(crash.get("pc"), 0, 2**32 - 1) or 0,
            "cause": _int(crash.get("cause"), 0, 255),
            "vaddr": _int(crash.get("vaddr"), 0, 2**32 - 1),
            "sha": "".join(ch for ch in str(crash.get("sha") or "").lower() if ch in "0123456789abcdef")[:64],
            "ver": str(crash.get("ver") or "")[:20] if str(crash.get("ver") or "").isdigit() else "",
            "bt_corrupt": crash.get("bt_corrupt") is True,
            "bt": [a for a in (crash.get("bt") or [])[:16] if _int(a, 1, 2**32 - 1)],
        }
        row = models.ControllerLinkLog(
            controller_id=controller.id,
            occurred_at=now,
            source="device",
            kind="crash",
            detail=describe_crash(clean),
        )
        db.add(row)
        pending.append((row, clean))
    scan = data.get("scan")
    if isinstance(scan, dict):
        aps = []
        for ap in scan.get("aps") or []:
            if not isinstance(ap, dict):
                continue
            bssid = _hex_bssid(ap.get("b"))
            rssi = _int(ap.get("r"), -127, 0)
            if bssid is None or rssi is None:
                continue
            aps.append({"b": bssid, "r": rssi, "ch": _int(ap.get("ch"), 0, 196)})
        ago = _int(scan.get("ago"), 0, 86400) or 0
        why = scan.get("why") if scan.get("why") in ("survey", "weak", "trouble") else "survey"
        controller.wifi_scan = json.dumps(
            {
                "why": why,
                "cur": _hex_bssid(scan.get("cur")),
                "cur_rssi": _int(scan.get("cur_rssi"), -127, 0),
                "aps": aps[:10],
            }
        )
        controller.wifi_scan_at = now - datetime.timedelta(seconds=ago)

    entries = data.get("log")
    if isinstance(entries, list):
        for entry in entries[:16]:
            if not isinstance(entry, dict):
                continue
            kind = DEVICE_KINDS.get(_int(entry.get("k"), 0, 255))
            if kind is None:
                continue
            code = _int(entry.get("c"), -32768, 32767) or 0
            ago = _int(entry.get("ago"), 0, 10 * 86400) or 0
            rssi = _int(entry.get("r"), -127, -1)
            channel = _int(entry.get("ch"), 1, 196)
            detail = describe_device_entry(kind, code)
            if channel:
                detail += f", channel {channel}"
            db.add(
                models.ControllerLinkLog(
                    controller_id=controller.id,
                    occurred_at=now - datetime.timedelta(seconds=ago),
                    source="device",
                    kind=kind,
                    detail=detail[:300],
                    count=_int(entry.get("n"), 1, 65535) or 1,
                    bssid=_hex_bssid(entry.get("b")),
                    rssi=rssi,
                )
            )
        dropped = _int(data.get("dropped"), 1, 2**31 - 1)
        if dropped:
            db.add(
                models.ControllerLinkLog(
                    controller_id=controller.id,
                    occurred_at=now,
                    source="device",
                    kind="log_overflow",
                    detail=f"{dropped} older entries were lost before they could be sent",
                )
            )
    return pending


# ---- Mist events ---------------------------------------------------------------


def store_mist_events(db: Session, controller: models.Controller, events: list[dict]) -> int:
    """Adds Mist client events not already stored. Each is
    {"at", "type", "ap", "rssi", "text"}. Returns how many were new."""
    if not events:
        return 0
    oldest = min(e["at"] for e in events)
    existing = {
        (row.occurred_at, row.kind)
        for row in db.query(models.ControllerLinkLog.occurred_at, models.ControllerLinkLog.kind).filter(
            models.ControllerLinkLog.controller_id == controller.id,
            models.ControllerLinkLog.source == "mist",
            models.ControllerLinkLog.occurred_at >= oldest,
        )
    }
    added = 0
    for e in events:
        key = (e["at"], e["type"])
        if key in existing:
            continue  # Mist often repeats an event with the same timestamp
        existing.add(key)
        db.add(
            models.ControllerLinkLog(
                controller_id=controller.id,
                occurred_at=e["at"],
                source="mist",
                kind=e["type"],
                detail=(e.get("text") or "")[:300] or None,
                bssid=e.get("ap"),
                rssi=e.get("rssi"),
            )
        )
        added += 1
    return added


def prune(db: Session) -> None:
    cutoff = utcnow() - datetime.timedelta(days=LINK_LOG_KEEP_DAYS)
    db.query(models.ControllerLinkLog).filter(models.ControllerLinkLog.occurred_at < cutoff).delete(
        synchronize_session=False
    )
