"""Backend side of the private-PKI feature: reads what the `pki` compose
service publishes (status, CA, trust bundle) and tells it which hostnames
the server certificate must cover. Plain files on two shared mounts - the
backend never sees the CA's private key and the pki service never needs
the backend or database to be up.

Layout (see pki/pki_service.py):
  /pki/public   (read-only here)  ca.pem, trust-bundle.pem, status.json
  /pki/control  (read/write here) config.json, reissue.flag
"""

import datetime
import json
import logging
import os
from typing import Optional

logger = logging.getLogger("pki")

PUBLIC_DIR = os.environ.get("PKI_PUBLIC_DIR", "/pki/public")
CONTROL_DIR = os.environ.get("PKI_CONTROL_DIR", "/pki/control")

# status.json is rewritten every ~30s by the pki service; if it hasn't
# been touched in this long the service itself is down/stuck, which the
# GUI must say plainly rather than showing a stale "all good".
STATUS_STALE_AFTER = datetime.timedelta(minutes=10)


def _read(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def read_status() -> dict:
    raw = _read(os.path.join(PUBLIC_DIR, "status.json"))
    if raw is None:
        return {
            "available": False,
            "ok": False,
            "message": "The pki service hasn't published anything yet - is it running? "
            "(docker compose ps pki / docker compose logs pki)",
        }
    try:
        status = json.loads(raw)
        checked = datetime.datetime.fromisoformat(status["checked_at"])
    except Exception:
        return {"available": False, "ok": False, "message": "status.json from the pki service is unreadable."}
    age = datetime.datetime.now(datetime.timezone.utc) - checked
    status["available"] = True
    if age > STATUS_STALE_AFTER:
        status["ok"] = False
        status["stale"] = True
        status.setdefault("warnings", []).append(
            f"The pki service hasn't reported in for {int(age.total_seconds() // 60)} minutes - "
            "certificate renewal can't happen while it's down. Check `docker compose logs pki`."
        )
    return status


def read_ca_pem() -> Optional[bytes]:
    return _read(os.path.join(PUBLIC_DIR, "ca.pem"))


def read_trust_bundle() -> Optional[str]:
    """What firmware builds embed: the current CA, plus the next one
    while a CA rotation is in progress. None until the pki service has
    created the CA (fresh install, first seconds after `up`)."""
    raw = _read(os.path.join(PUBLIC_DIR, "trust-bundle.pem"))
    if not raw or b"BEGIN CERTIFICATE" not in raw:
        return None
    return raw.decode("ascii")


def _read_control() -> dict:
    raw = _read(os.path.join(CONTROL_DIR, "config.json"))
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def get_extra_names() -> list:
    names = _read_control().get("extra_names")
    return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []


def _atomic_write(path: str, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_names(backend_host: Optional[str], extra_names: Optional[list] = None) -> list:
    """(Re)write the hostnames the server cert should cover: the host
    devices are built to connect to, plus any extra names an admin added.
    The pki service picks the change up within ~30s and reissues the
    server certificate on its own. Returns the list written."""
    extra_raw = extra_names if extra_names is not None else get_extra_names()
    extra: list = []
    for n in extra_raw:
        n = n.strip()
        if n and n not in extra:
            extra.append(n)
    names: list = []
    for n in [(backend_host or "").strip()] + extra:
        if n and n not in names:
            names.append(n)
    payload = {
        "names": names,
        "extra_names": extra,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    _atomic_write(os.path.join(CONTROL_DIR, "config.json"), json.dumps(payload, indent=2).encode())
    return names


def request_reissue():
    _atomic_write(os.path.join(CONTROL_DIR, "reissue.flag"), b"1\n")


def sync_names_best_effort(backend_host: Optional[str]) -> None:
    """Never raises: the pki mount may not exist in a dev setup, and a
    hiccup here must not fail saving firmware settings or starting up."""
    try:
        write_names(backend_host)
    except Exception as exc:
        logger.warning("could not update pki control config: %s", exc)
