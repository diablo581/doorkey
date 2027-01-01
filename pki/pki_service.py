#!/usr/bin/env python3
"""Private PKI for the door-access stack: this project's own root CA plus
the server certificate Mosquitto (MQTT/TLS) and the device gateway
(REST/TLS) present to controllers.

The stack is its own CA, so nothing a controller trusts depends on a public
CA, a reverse proxy or the internet, and bare IPs and internal names work.

Design rules:

* The root CA is valid for 100 years and is NEVER regenerated
  automatically. Devices trust the CA, not the server cert, so the server
  cert can be reissued freely (new name, renewal, key change) without
  touching a single device. If the CA is missing, half-present or
  unreadable on anything but a fresh install, this service reports an error
  instead of making a new one, which would strand every controller.
* The server cert is valid for 10 years and renewed automatically well
  before it runs out (default: 5 years early), so renewal has a huge
  margin for this service to be broken/unnoticed for a long time. Status
  (status.json, shown in the web GUI) warns long before either cert
  matters.
* Every server cert is issued with notBefore = the CA's own notBefore, so
  a device whose clock is merely "not badly wrong" still validates it.
* Server cert changes are published with one atomic symlink swap
  (server/current -> versions/<stamp>), so a consumer can never read a
  certificate from one issuance and a key from another.
* A CA rotation path exists (prepare-rotation / promote-rotation) for the
  day the CA itself needs replacing (compromise, algorithm retirement):
  firmware is built to trust the old and new CA together, so the fleet can
  be moved over with ordinary OTA updates instead of a truck roll.
"""

import datetime
import ipaddress
import json
import logging
import os
import shutil
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

logger = logging.getLogger("pki")

UTC = datetime.timezone.utc

# A host clock earlier than this is wrong (dead RTC battery, old VM snapshot).
# No CA is created off such a clock: its notBefore is in every device's trust
# anchor for 100 years.
MIN_SANE_CLOCK = datetime.datetime(2026, 1, 1, tzinfo=UTC)


class PkiError(Exception):
    """Something a human must look at, never fixed by making new trust material."""


@dataclass
class Config:
    pki_dir: str = "/pki"
    ca_valid_days: int = 36500  # 100 years
    leaf_valid_days: int = 3650  # 10 years
    renew_before_days: int = 1825  # renew once < 5 years remain
    ca_key_bits: int = 4096
    leaf_key_bits: int = 3072
    check_interval_seconds: int = 30
    key_uid: int = 1883  # eclipse-mosquitto's own uid - see server key perms
    key_gid: int = 1883
    extra_names: list = field(default_factory=list)
    ca_warn_days: int = 3650  # warn when the CA has < 10 years left
    leaf_warn_days: int = 730  # warn when the server cert has < 2 years left
    now_fn: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(UTC)

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ
        return cls(
            pki_dir=e.get("PKI_DIR", "/pki"),
            ca_valid_days=int(e.get("PKI_CA_VALID_DAYS", 36500)),
            leaf_valid_days=int(e.get("PKI_LEAF_VALID_DAYS", 3650)),
            renew_before_days=int(e.get("PKI_RENEW_BEFORE_DAYS", 1825)),
            ca_key_bits=int(e.get("PKI_CA_KEY_BITS", 4096)),
            leaf_key_bits=int(e.get("PKI_LEAF_KEY_BITS", 3072)),
            check_interval_seconds=int(e.get("PKI_CHECK_INTERVAL_SECONDS", 30)),
            key_uid=int(e.get("PKI_KEY_UID", 1883)),
            key_gid=int(e.get("PKI_KEY_GID", 1883)),
            extra_names=[n for n in e.get("PKI_EXTRA_NAMES", "").split(",") if n.strip()],
        )

    # ---- paths -------------------------------------------------------
    def p(self, *parts: str) -> str:
        return os.path.join(self.pki_dir, *parts)

    @property
    def ca_key(self):
        return self.p("ca", "ca.key")

    @property
    def ca_pem(self):
        return self.p("ca", "ca.pem")

    @property
    def next_key(self):
        return self.p("ca", "next", "ca.key")

    @property
    def next_pem(self):
        return self.p("ca", "next", "ca.pem")

    @property
    def server_dir(self):
        return self.p("server")

    @property
    def current_link(self):
        return self.p("server", "current")

    @property
    def public_ca(self):
        return self.p("public", "ca.pem")

    @property
    def public_bundle(self):
        return self.p("public", "trust-bundle.pem")

    @property
    def status_file(self):
        return self.p("public", "status.json")

    @property
    def control_config(self):
        return self.p("control", "config.json")

    @property
    def reissue_flag(self):
        return self.p("control", "reissue.flag")


# ---- small filesystem helpers ------------------------------------------


def _atomic_write(path: str, data: bytes, mode: int, uid: Optional[int] = None, gid: Optional[int] = None):
    """Write `data` to `path` so a reader sees either the old file or the
    complete new one, never a partial write."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if uid is not None and os.geteuid() == 0:
            os.chown(tmp, uid, gid if gid is not None else -1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _read_bytes(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _pem_cert(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def _pem_key(key) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def fingerprint(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA256()).hex().upper()


def _pretty_fp(hexstr: str) -> str:
    return ":".join(hexstr[i : i + 2] for i in range(0, len(hexstr), 2))


# ---- names -------------------------------------------------------------


def normalize_names(raw_names, extra_names=()) -> list:
    """Hostnames/IPs the server cert must cover, deduped, order-preserving.

    "localhost" and "127.0.0.1" are always included last, for debugging from
    the host itself. Anything that isn't a plausible hostname or IP is dropped
    with a warning, so one bad name can't fail the whole issuance (a
    certificate name must be ASCII; non-ASCII letters raise when it's built)."""
    out: list = []
    seen: set = set()
    for n in list(raw_names or []) + list(extra_names or []) + ["localhost", "127.0.0.1"]:
        if not isinstance(n, str):
            continue
        n = n.strip().lower().rstrip(".")
        if not n or n in seen:
            continue
        try:
            ipaddress.ip_address(n)
        except ValueError:
            ok = (
                n.isascii()
                and len(n) <= 253
                and all(
                    part
                    and len(part) <= 63
                    and all(c.isalnum() or c == "-" for c in part)
                    and not part.startswith("-")
                    and not part.endswith("-")
                    for part in n.split(".")
                )
            )
            if not ok:
                logger.warning("ignoring invalid certificate name %r", n)
                continue
        seen.add(n)
        out.append(n)
    return out


def _san_extension(names: list) -> x509.SubjectAlternativeName:
    """One SAN entry per name. An IP additionally gets a dNSName carrying
    its literal text: firmware validates with mbedTLS 2.x, which only
    matches the hostname it connected to against dNSName entries (it
    skips iPAddress SANs entirely), so a device configured with a bare IP
    would otherwise never validate. Other TLS stacks just ignore the
    extra entry."""
    entries: list = []
    for n in names:
        try:
            entries.append(x509.IPAddress(ipaddress.ip_address(n)))
        except ValueError:
            pass
        entries.append(x509.DNSName(n))
    return x509.SubjectAlternativeName(entries)


def leaf_dns_names(cert: x509.Certificate) -> set:
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return set()
    return set(san.get_values_for_type(x509.DNSName))


# ---- certificate creation ----------------------------------------------


def _new_key(bits: int):
    return rsa.generate_private_key(public_exponent=65537, key_size=bits)


def build_ca(cfg: Config, now: datetime.datetime):
    key = _new_key(cfg.ca_key_bits)
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Door Access Control"),
            x509.NameAttribute(
                NameOID.COMMON_NAME, "Door Access Control Root CA " + now.strftime("%Y-%m-%d")
            ),
        ]
    )
    not_before = now - datetime.timedelta(days=1)  # tolerate small host/device clock skew
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_before + datetime.timedelta(days=cfg.ca_valid_days))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def build_leaf(cfg: Config, ca_cert: x509.Certificate, ca_key, names: list, now: datetime.datetime):
    key = _new_key(cfg.leaf_key_bits)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0][:64])])
    # notBefore = the CA's notBefore, not "now": see module docstring.
    not_before = ca_cert.not_valid_before_utc
    not_after = min(
        now + datetime.timedelta(days=cfg.leaf_valid_days),
        ca_cert.not_valid_after_utc,
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(_san_extension(names), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


# ---- CA storage --------------------------------------------------------


def load_ca(cfg: Config):
    """Returns (cert, key) or None if there's no CA at all. Anything
    in-between (only one file, or unparsable, or key/cert mismatch) raises
    PkiError: the one wrong response to a damaged CA is to make a new one."""
    cert_bytes = _read_bytes(cfg.ca_pem)
    key_bytes = _read_bytes(cfg.ca_key)
    if cert_bytes is None and key_bytes is None:
        return None
    if cert_bytes is None or key_bytes is None:
        raise PkiError(
            f"CA is half-present ({cfg.ca_pem} / {cfg.ca_key}) - refusing to create a new one, "
            "which would strand every controller. Restore both files from backup."
        )
    try:
        cert = x509.load_pem_x509_certificate(cert_bytes)
        key = serialization.load_pem_private_key(key_bytes, password=None)
    except Exception as exc:
        raise PkiError(f"CA files exist but can't be read ({exc}) - restore from backup.") from exc
    if cert.public_key().public_numbers() != key.public_key().public_numbers():
        raise PkiError("CA certificate and CA key don't match each other - restore from backup.")
    return cert, key


def _write_if_changed(path: str, data: bytes, mode: int):
    if _read_bytes(path) != data:
        _atomic_write(path, data, mode)


def _publish_public(cfg: Config, ca_cert, next_cert=None):
    """Public (non-secret) artifacts the rest of the stack reads: the CA
    to download/embed, and the trust bundle firmware builds use."""
    _write_if_changed(cfg.public_ca, _pem_cert(ca_cert), 0o644)
    bundle = _pem_cert(ca_cert)
    if next_cert is not None:
        bundle += _pem_cert(next_cert)
    _write_if_changed(cfg.public_bundle, bundle, 0o644)


def ensure_ca(cfg: Config):
    """Load the CA, creating it only on a completely fresh install."""
    existing = load_ca(cfg)
    if existing is not None:
        cert, key = existing
        # Re-publish in case the public dir was wiped/never populated.
        next_cert = _load_next_cert(cfg)
        _publish_public(cfg, cert, next_cert)
        return cert, key
    if os.path.lexists(cfg.public_ca) or os.path.lexists(cfg.current_link):
        raise PkiError(
            f"the CA ({os.path.dirname(cfg.ca_key)}) is gone, but this stack already had one - refusing to "
            "create a new one, which would strand every controller. Restore data/pki from backup."
        )
    now = cfg.now_fn()
    if now < MIN_SANE_CLOCK:
        raise PkiError(
            f"host clock reads {now.isoformat()} - refusing to create the root CA off an "
            "obviously wrong clock (it would be baked into every device's trust anchor). "
            "Fix the host's time and this will proceed on its own."
        )
    logger.warning("no CA found - creating a new root CA (fresh install)")
    key, cert = build_ca(cfg, now)
    # Build the whole ca/ directory off to the side and rename it into
    # place, so a crash mid-creation can never leave a lone key or cert
    # behind (which load_ca would - correctly - refuse to touch).
    ca_dir = os.path.dirname(cfg.ca_key)
    staging = ca_dir + ".creating"
    shutil.rmtree(staging, ignore_errors=True)  # a previous crashed attempt, never published
    os.makedirs(staging, mode=0o700)
    _atomic_write(os.path.join(staging, "ca.key"), _pem_key(key), 0o600)
    _atomic_write(os.path.join(staging, "ca.pem"), _pem_cert(cert), 0o644)
    if os.path.isdir(ca_dir) and not os.listdir(ca_dir):
        os.rmdir(ca_dir)
    os.rename(staging, ca_dir)
    _publish_public(cfg, cert)
    return cert, key


def _load_next_cert(cfg: Config) -> Optional[x509.Certificate]:
    data = _read_bytes(cfg.next_pem)
    if data is None:
        return None
    try:
        return x509.load_pem_x509_certificate(data)
    except Exception:
        return None


# ---- server certificate ------------------------------------------------


def _read_leaf(cfg: Config):
    """(cert, key) of the currently published server cert, or None."""
    cert_bytes = _read_bytes(os.path.join(cfg.current_link, "server.pem"))
    key_bytes = _read_bytes(os.path.join(cfg.current_link, "server.key"))
    if cert_bytes is None or key_bytes is None:
        return None
    try:
        return (
            x509.load_pem_x509_certificate(cert_bytes),
            serialization.load_pem_private_key(key_bytes, password=None),
        )
    except Exception:
        return None


def read_control_config(cfg: Config):
    """Names requested by the backend, or None if there's no usable
    config (in which case the caller keeps whatever the current cert
    already covers rather than guessing)."""
    data = _read_bytes(cfg.control_config)
    if data is None:
        return None
    try:
        obj = json.loads(data)
        names = obj.get("names")
        if not isinstance(names, list):
            return None
        return names
    except Exception:
        logger.warning("control/config.json is unreadable - ignoring it this cycle")
        return None


def leaf_reissue_reason(cfg: Config, leaf, ca_cert, desired: list, now, flagged: bool) -> Optional[str]:
    """Why the server cert should be (re)issued right now, or None.

    A clock earlier than the cert's notBefore is not a reason: a new cert gets
    the same notBefore (the CA's), so it would be reissued every cycle and
    restart the broker each time. build_status() warns about the clock."""
    if flagged:
        return "reissue requested"
    if leaf is None:
        return "no server certificate present"
    cert, key = leaf
    if cert.public_key().public_numbers() != key.public_key().public_numbers():
        return "server certificate and key don't match"
    try:
        cert.verify_directly_issued_by(ca_cert)
    except Exception:
        return "server certificate isn't signed by the current CA"
    remaining = cert.not_valid_after_utc - now
    if remaining < datetime.timedelta(days=cfg.renew_before_days):
        # Only if renewing buys time: a server cert can't outlive its CA, so in
        # the CA's last years this would reissue every cycle for no gain.
        would_expire = min(now + datetime.timedelta(days=cfg.leaf_valid_days), ca_cert.not_valid_after_utc)
        if would_expire - cert.not_valid_after_utc > datetime.timedelta(days=1):
            return (
                f"server certificate has {max(remaining.days, 0)} days left "
                f"(renewing at <{cfg.renew_before_days})"
            )
    if leaf_dns_names(cert) != set(desired):
        return "requested names changed"
    return None


def issue_server_cert(cfg: Config, ca_cert, ca_key, names: list, now):
    key, cert = build_leaf(cfg, ca_cert, ca_key, names, now)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    version_dir = os.path.join(cfg.server_dir, "versions", stamp)
    n = 0
    while os.path.exists(version_dir):  # two issuances in one second (tests)
        n += 1
        version_dir = os.path.join(cfg.server_dir, "versions", f"{stamp}-{n}")
    os.makedirs(version_dir, mode=0o755)
    _atomic_write(os.path.join(version_dir, "server.key"), _pem_key(key), 0o600, cfg.key_uid, cfg.key_gid)
    _atomic_write(os.path.join(version_dir, "server.pem"), _pem_cert(cert), 0o644)
    # Relative target so the link resolves under whichever mount path a
    # consumer container uses for this directory.
    rel_target = os.path.join("versions", os.path.basename(version_dir))
    tmp_link = cfg.current_link + ".tmp"
    if os.path.lexists(tmp_link):
        os.unlink(tmp_link)
    os.symlink(rel_target, tmp_link)
    os.replace(tmp_link, cfg.current_link)  # the one atomic flip
    _prune_versions(cfg, keep=3)
    logger.warning("issued server certificate for %s (valid until %s)", names, cert.not_valid_after_utc.date())
    return cert


def _prune_versions(cfg: Config, keep: int):
    root = os.path.join(cfg.server_dir, "versions")
    try:
        current = os.path.basename(os.readlink(cfg.current_link))
        entries = sorted(e for e in os.listdir(root))
    except FileNotFoundError:
        return
    for stale in entries[:-keep]:
        if stale == current:
            continue
        shutil.rmtree(os.path.join(root, stale), ignore_errors=True)


# ---- CA rotation -------------------------------------------------------


def prepare_rotation(cfg: Config):
    """Create a second CA and start trusting it alongside the current one.
    Firmware built from here on carries BOTH, so the fleet can be moved
    with ordinary OTA updates before promote_rotation() switches the
    server over."""
    ensure_ca(cfg)
    if _load_next_cert(cfg) is not None:
        raise PkiError("a rotation is already prepared - promote it or remove ca/next by hand first")
    now = cfg.now_fn()
    key, cert = build_ca(cfg, now)
    os.makedirs(os.path.dirname(cfg.next_key), mode=0o700, exist_ok=True)
    _atomic_write(cfg.next_key, _pem_key(key), 0o600)
    _atomic_write(cfg.next_pem, _pem_cert(cert), 0o644)
    current_cert, _ = load_ca(cfg)
    _publish_public(cfg, current_cert, cert)
    return cert


def promote_rotation(cfg: Config):
    """Switch the CA over to the prepared one. Only do this once every
    controller runs firmware built after prepare_rotation()."""
    cur = load_ca(cfg)
    next_cert = _load_next_cert(cfg)
    next_key_bytes = _read_bytes(cfg.next_key)
    if cur is None or next_cert is None or next_key_bytes is None:
        raise PkiError("no prepared rotation to promote (run prepare-rotation first)")
    prev_dir = cfg.p("ca", "previous")
    os.makedirs(prev_dir, mode=0o700, exist_ok=True)
    stamp = cfg.now_fn().strftime("%Y%m%dT%H%M%SZ")
    shutil.copyfile(cfg.ca_pem, os.path.join(prev_dir, f"ca-{stamp}.pem"))
    shutil.copyfile(cfg.ca_key, os.path.join(prev_dir, f"ca-{stamp}.key"))
    os.chmod(os.path.join(prev_dir, f"ca-{stamp}.key"), 0o600)
    _atomic_write(cfg.ca_key, next_key_bytes, 0o600)
    _atomic_write(cfg.ca_pem, _pem_cert(next_cert), 0o644)
    shutil.rmtree(os.path.dirname(cfg.next_pem), ignore_errors=True)
    _publish_public(cfg, next_cert)
    return next_cert


# ---- status ------------------------------------------------------------


def _cert_info(cert: x509.Certificate, now) -> dict:
    return {
        "subject": cert.subject.rfc4514_string(),
        "fingerprint_sha256": _pretty_fp(fingerprint(cert)),
        "not_before": cert.not_valid_before_utc.isoformat(),
        "not_after": cert.not_valid_after_utc.isoformat(),
        "days_left": (cert.not_valid_after_utc - now).days,
    }


def build_status(cfg: Config, now, ca_cert, leaf, error: Optional[str], last_issued: Optional[str]) -> dict:
    warnings: list = []
    ca_info = _cert_info(ca_cert, now) if ca_cert else None
    leaf_info = None
    if leaf is not None:
        leaf_info = _cert_info(leaf[0], now)
        leaf_info["names"] = sorted(leaf_dns_names(leaf[0]))
    if ca_info and ca_info["days_left"] < cfg.ca_warn_days:
        warnings.append(
            f"The root CA expires in {ca_info['days_left']} days - plan a CA rotation "
            "(docker compose exec pki python pki_service.py prepare-rotation) well before then."
        )
    if leaf_info and leaf_info["days_left"] < cfg.leaf_warn_days:
        warnings.append(
            f"The server certificate expires in {leaf_info['days_left']} days and hasn't renewed - "
            "check the pki service's logs."
        )
    if ca_cert and now < ca_cert.not_valid_before_utc:
        warnings.append(
            f"The host clock reads {now.isoformat()}, which is before the root CA was created - fix the host's time."
        )
    next_cert = _load_next_cert(cfg)
    return {
        "ok": error is None and not warnings and leaf is not None and ca_cert is not None,
        "checked_at": now.isoformat(),
        "error": error,
        "warnings": warnings,
        "ca": ca_info,
        "server": leaf_info,
        "last_issued_at": last_issued,
        "rotation": (
            {"next_ca_prepared": True, "next_fingerprint_sha256": _pretty_fp(fingerprint(next_cert))}
            if next_cert
            else {"next_ca_prepared": False}
        ),
        "renew_before_days": cfg.renew_before_days,
    }


def write_status(cfg: Config, status: dict):
    _atomic_write(cfg.status_file, json.dumps(status, indent=2).encode(), 0o644)


# ---- main cycle --------------------------------------------------------

def issued_at(cfg: Config) -> Optional[str]:
    """When the current server cert was issued, from its version dir name."""
    try:
        name = os.path.basename(os.readlink(cfg.current_link))
        stamp = name.split("-")[0]
        return datetime.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).isoformat()
    except (OSError, ValueError):
        return None


def run_once(cfg: Config) -> dict:
    """One check/repair pass. Never raises for an expected problem: it
    records it in status.json and leaves whatever is currently published
    untouched (a working old cert always beats no cert)."""
    now = cfg.now_fn()
    error = None
    ca_cert = None
    leaf = None
    try:
        ca_cert, ca_key = ensure_ca(cfg)
        leaf = _read_leaf(cfg)
        requested = read_control_config(cfg)
        if requested is None and leaf is not None:
            # No (usable) control config: keep covering exactly what the
            # existing cert covers instead of guessing.
            desired = normalize_names(sorted(leaf_dns_names(leaf[0])))
        else:
            desired = normalize_names(requested or [], cfg.extra_names)
        flagged = os.path.exists(cfg.reissue_flag)
        reason = leaf_reissue_reason(cfg, leaf, ca_cert, desired, now, flagged)
        if reason:
            logger.warning("issuing server certificate: %s", reason)
            issue_server_cert(cfg, ca_cert, ca_key, desired, now)
            if flagged:
                try:
                    os.unlink(cfg.reissue_flag)
                except FileNotFoundError:
                    pass
            leaf = _read_leaf(cfg)
    except PkiError as exc:
        error = str(exc)
        logger.error("%s", error)
    except Exception as exc:  # keep the service alive; it retries next cycle
        error = f"unexpected error: {exc}"
        logger.exception("pki cycle failed")
    status = build_status(cfg, now, ca_cert, leaf, error, issued_at(cfg))
    try:
        write_status(cfg, status)
    except Exception:
        logger.exception("could not write status.json")
    return status


def main(argv):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = Config.from_env()
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd == "run":
        logger.warning("pki service starting (dir=%s)", cfg.pki_dir)
        while True:
            run_once(cfg)
            time.sleep(cfg.check_interval_seconds)
    elif cmd in ("once", "status"):
        print(json.dumps(run_once(cfg), indent=2))
    elif cmd == "prepare-rotation":
        cert = prepare_rotation(cfg)
        print("Prepared a second CA:", _pretty_fp(fingerprint(cert)))
        print("Rebuild firmware now: builds trust both CAs. Promote once every controller runs one.")
    elif cmd == "promote-rotation":
        if "--yes" not in argv:
            print("This switches the server to the new CA. Every controller must already run firmware")
            print("built after prepare-rotation, or it will lose its connection. Re-run with --yes.")
            return 2
        cert = promote_rotation(cfg)
        run_once(cfg)
        print("Promoted. New CA:", _pretty_fp(fingerprint(cert)))
    else:
        print("usage: pki_service.py [run|once|status|prepare-rotation|promote-rotation --yes]")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
