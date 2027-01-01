import base64
import datetime
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Firmware Builder")

FIRMWARE_DIR = "/firmware"
OUTPUT_DIR = "/output"
BUILD_DIR = os.path.join(FIRMWARE_DIR, ".pio", "build", "esp32dev")
# Debug symbols (firmware.elf) of recent builds, so a crash report from any
# of them can be turned into function names (/symbolize). Under .pio, which
# is git-ignored and only ever mounted into this container.
ELF_ARCHIVE_DIR = os.path.join(FIRMWARE_DIR, ".pio", "elf-archive")
ELF_INDEX_PATH = os.path.join(ELF_ARCHIVE_DIR, "index.json")
ELF_KEEP = 25
# The backend waits longer than this plus the merge step (routers/firmware.py).
PIO_TIMEOUT_S = 900
ADDR2LINE = "/root/.platformio/packages/toolchain-xtensa-esp-elf/bin/xtensa-esp32-elf-addr2line"
# esp_app_desc_t starts 0x20 into an app image; app_elf_sha256 is 0x90 into
# that. This is the same checksum a core dump summary reports.
APP_ELF_SHA_OFFSET = 0x20 + 0x90

# OTA image signing key. Mounted only into this container, never into the
# backend: a compromised backend can ask for a build, but it can't sign an
# image it swaps in later, because it never holds this key. Every flashed
# controller has the public half compiled in, so a lost or replaced key means
# reflashing each one over USB.
KEYS_DIR = "/keys"
PRIVATE_KEY_PATH = os.path.join(KEYS_DIR, "signing_key.pem")
PUBLIC_KEY_PATH = os.path.join(KEYS_DIR, "signing_pub.pem")
# The key a prepared rotation will switch to (prepare_/promote_key_rotation).
NEXT_PRIVATE_KEY_PATH = os.path.join(KEYS_DIR, "signing_key_next.pem")
NEXT_PUBLIC_KEY_PATH = os.path.join(KEYS_DIR, "signing_pub_next.pem")
PREVIOUS_DIR = os.path.join(KEYS_DIR, "previous")
_signing_key_lock = threading.Lock()


def _write_file(path: str, data: bytes, mode: int) -> None:
    """Writes data beside path and renames it into place, so a crash can't
    leave a truncated key. Created with its final mode: a private key is
    never readable by others, not even briefly."""
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _generate_keypair() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _private_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def _public_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def _load_or_create_signing_key_locked() -> rsa.RSAPrivateKey:
    """The active signing key, generated on a fresh install. Callers must hold
    _signing_key_lock (it isn't reentrant)."""
    if os.path.exists(PRIVATE_KEY_PATH):
        with open(PRIVATE_KEY_PATH, "rb") as f:
            return serialization.load_pem_private_key(f.read(), password=None)
    os.makedirs(KEYS_DIR, exist_ok=True)
    key = _generate_keypair()
    _write_file(PRIVATE_KEY_PATH, _private_pem(key), 0o600)
    _write_file(PUBLIC_KEY_PATH, _public_pem(key), 0o644)
    return key


def _fingerprint_for_public_pem(pub_pem: bytes) -> str:
    pub = serialization.load_pem_public_key(pub_pem)
    der = pub.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()[:16]


def _was_promoted_from(fingerprint: str) -> bool:
    """True if a key with this fingerprint was retired by a rotation here."""
    for path in glob.glob(os.path.join(PREVIOUS_DIR, "*.pub")):
        with open(path, "rb") as f:
            if _fingerprint_for_public_pem(f.read()) == fingerprint:
                return True
    return False


def _load_signing_key_for_build(expected_fingerprint: str) -> rsa.RSAPrivateKey:
    """The signing key for a build. expected_fingerprint is the key the backend
    recorded at its last successful build (empty on a fresh install). Refuses
    to create a new key, or to sign with a different one, when one is on
    record: controllers would reject and blacklist the result, and nothing
    would show why. A key that replaced the recorded one through a promoted
    rotation is fine; the backend records it after this build."""
    with _signing_key_lock:
        if expected_fingerprint and not os.path.exists(PRIVATE_KEY_PATH):
            raise HTTPException(
                409,
                f"OTA signing key is missing, but the backend already has a build signed with key "
                f"{expected_fingerprint} - refusing to silently generate a new one, which would strand "
                "every already-flashed controller's ability to receive future OTA updates until it's "
                "individually reflashed over USB. Restore data/firmware-signing from backup instead of "
                "building again.",
            )
        key = _load_or_create_signing_key_locked()
    if expected_fingerprint:
        fp = _fingerprint_for_public_pem(_public_pem(key))
        if fp != expected_fingerprint and not _was_promoted_from(expected_fingerprint):
            raise HTTPException(
                409,
                f"OTA signing key on disk (fingerprint {fp}) doesn't match what the backend expects "
                f"({expected_fingerprint}) - refusing to sign a build with it. If this key was restored "
                "from an older backup or replaced outside the normal prepare/promote rotation flow, "
                "resolve the mismatch before building again.",
            )
    return key


def _rotation_prepared() -> bool:
    """Both halves must exist: a crash between writing them leaves one behind,
    which is not a key anything was built to trust."""
    return os.path.exists(NEXT_PRIVATE_KEY_PATH) and os.path.exists(NEXT_PUBLIC_KEY_PATH)


def _load_next_public_pem() -> str:
    """The prepared key's public half, or "". Every build embeds it next to the
    current one, so the fleet trusts the new key before it signs anything."""
    if not _rotation_prepared():
        return ""
    with open(NEXT_PUBLIC_KEY_PATH) as f:
        return f.read()


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def rotation_status() -> dict:
    with _signing_key_lock:
        current_fp = _fingerprint_for_public_pem(_public_pem(_load_or_create_signing_key_locked()))
    prepared = _rotation_prepared()
    # Same YYYYMMDDHHMMSS UTC shape as a build's version stamp, so the
    # backend can tell which controllers run a build made since Prepare.
    prepared_at = (
        datetime.datetime.fromtimestamp(os.path.getmtime(NEXT_PUBLIC_KEY_PATH), datetime.timezone.utc).strftime(
            "%Y%m%d%H%M%S"
        )
        if prepared
        else None
    )
    previous = sorted(os.listdir(PREVIOUS_DIR)) if os.path.isdir(PREVIOUS_DIR) else []
    return {
        "current_key_fingerprint": current_fp,
        "rotation_prepared": prepared,
        "rotation_prepared_at": prepared_at,
        "previous_keys": [p for p in previous if p.endswith(".pub")],
    }


def prepare_key_rotation() -> dict:
    """Step 1 of 2. Creates the next key. Builds from here on embed both public
    halves but are still signed with the current key, the only one controllers
    in the field trust."""
    with _signing_key_lock:
        _load_or_create_signing_key_locked()
        if _rotation_prepared():
            raise HTTPException(
                409, "a rotation is already prepared - promote it (or remove it) before preparing another"
            )
        next_key = _generate_keypair()
        _write_file(NEXT_PRIVATE_KEY_PATH, _private_pem(next_key), 0o600)
        _write_file(NEXT_PUBLIC_KEY_PATH, _public_pem(next_key), 0o644)
    return rotation_status()


def promote_key_rotation() -> dict:
    """Step 2 of 2. Makes the prepared key the signing key. A controller that
    never ran a build made since prepare_key_rotation() rejects every update
    after this (the backend checks for those before calling)."""
    with _signing_key_lock:
        if not _rotation_prepared():
            raise HTTPException(409, "no prepared rotation to promote - call prepare first")
        current = _load_or_create_signing_key_locked()
        os.makedirs(PREVIOUS_DIR, exist_ok=True)
        stamp = _utcnow().strftime("%Y%m%dT%H%M%SZ")
        # Archive by copy, then switch with one rename: at every step there is
        # a complete active key on disk.
        _write_file(os.path.join(PREVIOUS_DIR, f"signing-{stamp}.pem"), _private_pem(current), 0o600)
        _write_file(os.path.join(PREVIOUS_DIR, f"signing-{stamp}.pub"), _public_pem(current), 0o644)
        os.replace(NEXT_PRIVATE_KEY_PATH, PRIVATE_KEY_PATH)
        os.replace(NEXT_PUBLIC_KEY_PATH, PUBLIC_KEY_PATH)
    return rotation_status()


# One build at a time: every build shares one source tree and build directory.
# The same lock covers releases and key rotation, which touch the same files.
_build_lock = threading.Lock()


def _read_elf_index() -> dict:
    try:
        with open(ELF_INDEX_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def archive_elf(version: str, app_bin_path: str, elf_path: str) -> str:
    """Keeps this build's firmware.elf as <version>.elf, indexed by the ELF
    checksum embedded in the app image. Returns that checksum (hex)."""
    with open(app_bin_path, "rb") as f:
        f.seek(APP_ELF_SHA_OFFSET)
        elf_sha = f.read(32).hex()
    os.makedirs(ELF_ARCHIVE_DIR, exist_ok=True)
    shutil.copyfile(elf_path, os.path.join(ELF_ARCHIVE_DIR, f"{version}.elf"))
    index = _read_elf_index()
    index[version] = elf_sha
    for old in sorted(index)[:-ELF_KEEP]:
        index.pop(old, None)
        try:
            os.remove(os.path.join(ELF_ARCHIVE_DIR, f"{old}.elf"))
        except OSError:
            pass
    tmp = ELF_INDEX_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(index, f, indent=1, sort_keys=True)
    os.replace(tmp, ELF_INDEX_PATH)
    return elf_sha


class SymbolizeRequest(BaseModel):
    elf_sha: str = ""      # full or leading part, as a core dump reports it
    version: str = ""      # used when no archived build matches elf_sha
    addresses: list[int]


@app.post("/symbolize")
def symbolize(req: SymbolizeRequest):
    """Code addresses from a crash report -> "function at file:line", using
    the archived symbols of the build that crashed."""
    index = _read_elf_index()
    sha = req.elf_sha.strip().lower()
    version = None
    matched_by = None
    if len(sha) >= 8 and re.fullmatch(r"[0-9a-f]+", sha):
        hits = [v for v, s in index.items() if s.startswith(sha)]
        if len(hits) == 1:
            version, matched_by = hits[0], "elf_sha"
    if version is None and re.fullmatch(r"\d{14}", req.version or "") and req.version in index:
        version, matched_by = req.version, "version"
    if version is None:
        raise HTTPException(404, "no archived build matches this crash")
    elf = os.path.join(ELF_ARCHIVE_DIR, f"{version}.elf")
    addrs = [a for a in req.addresses[:32] if isinstance(a, int) and 0 <= a < 2**32]
    if not addrs:
        return {"version": version, "matched_by": matched_by, "lines": []}
    result = subprocess.run(
        [ADDR2LINE, "-pfiaC", "-e", elf] + [hex(a) for a in addrs],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise HTTPException(500, "addr2line failed: " + result.stderr[-1000:])
    return {"version": version, "matched_by": matched_by, "lines": result.stdout.splitlines()}


class BuildRequest(BaseModel):
    # PEM text of every CA the firmware should trust (normally just the
    # stack's own private CA; two during a CA rotation). Generated by the
    # `pki` compose service, passed through by the backend - never edited
    # by hand. Becomes src/ca_cert.h.
    ca_pem: str
    wifi_ssid: str
    wifi_password: str
    backend_host: str
    backend_port: int = 8443
    mqtt_host: str
    mqtt_port: int = 8883
    # Optional local NTP server, tried before the public pool. Empty = public only.
    ntp_server: str = ""
    # Two-letter Wi-Fi country code. Empty = the driver's default.
    wifi_country: str = ""
    provision_key: str
    # No defaults: the backend always sends what's saved in Settings.
    wiegand_d0_pin: int
    wiegand_d1_pin: int
    relay_pin: int
    relay_active_high: bool = True
    # The key that signed the backend's last successful build, or empty if it
    # has never recorded one. See _load_signing_key_for_build().
    expected_signing_key_fingerprint: str = ""
    # Versions devices are still offered; their images are never cleaned up.
    keep_versions: list[str] = []


def image_path(version: str) -> str:
    """The app image devices download, one file per version, never rewritten:
    a build or release can't change a file that is being downloaded."""
    if not re.fullmatch(r"\d{14}", version):
        raise HTTPException(400, "bad firmware version")
    return os.path.join(OUTPUT_DIR, f"firmware-{version}.bin")


def remove_old_images(keep: list[str]) -> None:
    """Keeps those offered and the newest three, for boards part-way through a download."""
    versions = sorted(m[1] for m in (re.fullmatch(r"firmware-(\d{14})\.bin", n) for n in os.listdir(OUTPUT_DIR)) if m)
    for version in versions[:-3]:
        if version not in keep:
            os.remove(image_path(version))


def c_string(value: str) -> str:
    """Quotes a value as a C string literal. Values go verbatim into config.h,
    so a quote, backslash or newline in a WiFi password must not end the
    literal."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


CONFIG_TEMPLATE = """#pragma once

// Generated by the web GUI's firmware builder (POST /api/admin/firmware/build).
// Overwritten on every build - don't hand-edit. See config.h.example
// for what each setting does and how to set these manually instead.

#define WIFI_SSID       {wifi_ssid}
#define WIFI_PASSWORD   {wifi_password}

#define BACKEND_HOST    {backend_host}
#define BACKEND_PORT    {backend_port}

#define MQTT_HOST       {mqtt_host}
#define MQTT_PORT       {mqtt_port}
// No MQTT username/password here: each controller fetches its own login
// from the backend over TLS after it's claimed (see main.cpp's
// fetchMqttCredentials()), so the firmware image holds no MQTT secret.

{ntp_line}
{country_line}
#define PROVISION_KEY   {provision_key}

#define WIEGAND_D0_PIN  {wiegand_d0_pin}
#define WIEGAND_D1_PIN  {wiegand_d1_pin}

#define RELAY_PIN       {relay_pin}
#define RELAY_ACTIVE_HIGH {relay_active_high}

// Build-time version stamp — a plain timestamp, not hand-bumped. The
// backend compares this against what a device reports to decide
// whether an OTA update is available; see routers/controller.py.
#define FIRMWARE_VERSION {firmware_version}
"""


OTA_VERIFY_PUB_TEMPLATE = """#pragma once

// Generated by the web GUI's firmware builder (POST /api/admin/firmware/build)
// from this stack's own OTA-signing keypair (data/firmware-signing/) - don't
// hand-edit; overwritten on every build. main.cpp's verifyOtaSignature()
// accepts a signature from EITHER key, so a controller can still verify
// updates through a signing-key rotation. OTA_VERIFY_PUBLIC_KEY_PEM_2 is
// empty when no rotation is in progress.
static const char* OTA_VERIFY_PUBLIC_KEY_PEM = R"EOF(
{pem})EOF";
static const char* OTA_VERIFY_PUBLIC_KEY_PEM_2 = R"EOF(
{pem2})EOF";
"""


CA_CERT_TEMPLATE = """#pragma once

// Generated by the web GUI's firmware builder (POST /api/admin/firmware/build)
// from this stack's own private CA (the `pki` compose service) - don't
// hand-edit; overwritten on every build. This is the ONLY thing a
// controller trusts: it validates the MQTT broker's and the device
// gateway's server certificate against it. The CA lives ~100 years and is
// never regenerated automatically, so the server certificate can be
// renewed/reissued freely without touching any deployed controller. More
// than one certificate here means a CA rotation is in progress.
static const char* ROOT_CA_PEM = R"EOF(
{pem})EOF";
"""


def validate_ca_pem(pem: str) -> str:
    """Refuse anything that isn't plain PEM certificate text - this is
    pasted into a C raw string literal, so a stray terminator or a
    non-certificate must never reach the compiler (or, worse, compile
    into firmware that silently trusts nothing)."""
    pem = pem.replace("\r\n", "\n").strip() + "\n"
    if ')EOF"' in pem:
        raise HTTPException(400, "ca_pem contains a raw-string terminator")
    blocks = pem.count("-----BEGIN CERTIFICATE-----")
    if blocks < 1 or blocks != pem.count("-----END CERTIFICATE-----"):
        raise HTTPException(400, "ca_pem must contain one or more complete PEM certificates")
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=-\n ")
    if not set(pem) <= allowed:
        raise HTTPException(400, "ca_pem contains characters that don't belong in PEM certificate text")
    return pem


def find_boot_app0() -> str:
    matches = glob.glob(
        os.path.expanduser("~/.platformio/packages/framework-arduinoespressif32/**/boot_app0.bin"),
        recursive=True,
    )
    if not matches:
        raise HTTPException(
            500, "could not find boot_app0.bin under ~/.platformio/packages - esp32 platform not installed?"
        )
    return matches[0]


def _run_pio() -> subprocess.CompletedProcess:
    """Runs `pio run` in its own process group, so a timeout kills the compilers
    it started too. Otherwise they keep writing to the shared build directory
    while the next build runs."""
    proc = subprocess.Popen(
        ["pio", "run"],
        cwd=FIRMWARE_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=PIO_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise HTTPException(504, f"pio run did not finish within {PIO_TIMEOUT_S} seconds") from None
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/signing-key/status")
def signing_key_status():
    return rotation_status()


@app.post("/signing-key/prepare-rotation")
def signing_key_prepare_rotation():
    if not _build_lock.acquire(blocking=False):
        raise HTTPException(409, "a firmware build is in progress - wait for it to finish")
    try:
        return prepare_key_rotation()
    finally:
        _build_lock.release()


@app.post("/signing-key/promote-rotation")
def signing_key_promote_rotation():
    if not _build_lock.acquire(blocking=False):
        raise HTTPException(409, "a firmware build is in progress - wait for it to finish")
    try:
        return promote_key_rotation()
    finally:
        _build_lock.release()


class ReleaseRequest(BaseModel):
    version: str
    sha256: str


@app.post("/release")
def release(req: ReleaseRequest):
    """Checks that the build about to be offered to every controller is still
    the one the backend recorded. The backend then offers its version."""
    if not _build_lock.acquire(blocking=False):
        raise HTTPException(409, "a firmware build is in progress - release again when it finishes")
    try:
        path = image_path(req.version)
        if not os.path.exists(path):
            raise HTTPException(404, "the image of that build is gone - build first")
        with open(path, "rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        if digest != req.sha256:
            raise HTTPException(409, "the image no longer matches the build being released - build again first")
        return {"ok": True, "sha256": req.sha256}
    finally:
        _build_lock.release()


@app.post("/build")
def build(req: BuildRequest):
    if not _build_lock.acquire(blocking=False):
        raise HTTPException(409, "a firmware build is already in progress - wait for it to finish")
    try:
        ca_pem = validate_ca_pem(req.ca_pem)
        firmware_version = _utcnow().strftime("%Y%m%d%H%M%S")
        ntp_server = req.ntp_server.strip()
        if ntp_server and not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", ntp_server):
            raise HTTPException(400, "ntp_server must be a hostname or IP address")
        ntp_line = (
            f'#define NTP_SERVER      {c_string(ntp_server)}   // tried before the public pool'
            if ntp_server
            else "// NTP_SERVER not set: the public pool servers are used"
        )
        wifi_country = req.wifi_country.strip().upper()
        if wifi_country and not re.fullmatch(r"[A-Z]{2}", wifi_country):
            raise HTTPException(400, "wifi_country must be a two-letter country code")
        country_line = (
            f'#define WIFI_COUNTRY    {c_string(wifi_country)}   // channels and transmit power for this country'
            if wifi_country
            else "// WIFI_COUNTRY not set: the Wi-Fi driver's default is used"
        )
        config_h = CONFIG_TEMPLATE.format(
            wifi_ssid=c_string(req.wifi_ssid),
            wifi_password=c_string(req.wifi_password),
            backend_host=c_string(req.backend_host),
            backend_port=req.backend_port,
            mqtt_host=c_string(req.mqtt_host),
            mqtt_port=req.mqtt_port,
            ntp_line=ntp_line,
            country_line=country_line,
            provision_key=c_string(req.provision_key),
            wiegand_d0_pin=req.wiegand_d0_pin,
            wiegand_d1_pin=req.wiegand_d1_pin,
            relay_pin=req.relay_pin,
            relay_active_high="true" if req.relay_active_high else "false",
            firmware_version=c_string(firmware_version),
        )
        config_path = os.path.join(FIRMWARE_DIR, "src", "config.h")
        with open(config_path, "w") as f:
            f.write(config_h)
        with open(os.path.join(FIRMWARE_DIR, "src", "ca_cert.h"), "w") as f:
            f.write(CA_CERT_TEMPLATE.format(pem=ca_pem))

        # Needed before compiling: the public half is part of the image.
        signing_key = _load_signing_key_for_build(req.expected_signing_key_fingerprint)
        signing_pub_pem = _public_pem(signing_key)
        signing_key_fingerprint = _fingerprint_for_public_pem(signing_pub_pem)
        next_pub_pem = _load_next_public_pem()
        with open(os.path.join(FIRMWARE_DIR, "src", "ota_verify_pub.h"), "w") as f:
            f.write(OTA_VERIFY_PUB_TEMPLATE.format(pem=signing_pub_pem.decode(), pem2=next_pub_pem))

        compile_result = _run_pio()
        if compile_result.returncode != 0:
            raise HTTPException(
                500,
                "pio run failed:\n"
                + compile_result.stdout[-4000:]
                + "\n"
                + compile_result.stderr[-4000:],
            )

        boot_app0 = find_boot_app0()
        out_path = os.path.join(OUTPUT_DIR, "firmware-merged.bin")
        merged_tmp = out_path + ".building"

        merge_result = subprocess.run(
            [
                "python3", "-m", "esptool", "--chip", "esp32", "merge_bin",
                "-o", merged_tmp,
                "--flash_mode", "dio", "--flash_freq", "40m", "--flash_size", "4MB",
                "0x1000", os.path.join(BUILD_DIR, "bootloader.bin"),
                "0x8000", os.path.join(BUILD_DIR, "partitions.bin"),
                "0xe000", boot_app0,
                "0x10000", os.path.join(BUILD_DIR, "firmware.bin"),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if merge_result.returncode != 0:
            raise HTTPException(500, "merge_bin failed:\n" + merge_result.stderr[-4000:])

        # The app image alone, as devices fetch it over OTA (written to their
        # inactive slot, unlike firmware-merged.bin above).
        with open(os.path.join(BUILD_DIR, "firmware.bin"), "rb") as f:
            ota_bin = f.read()
        sha256 = hashlib.sha256(ota_bin)
        # The signature covers the version label as well as the image, so an
        # older signed image can't be replayed under a newer version. Devices
        # check exactly this, with PKCS#1 v1.5 (mbedtls_pk_verify's default).
        # Firmware already in the field does the checking: changing this
        # format makes every controller reject updates.
        signature = signing_key.sign(
            firmware_version.encode() + sha256.digest(), padding.PKCS1v15(), hashes.SHA256()
        )

        try:
            elf_sha = archive_elf(
                firmware_version, os.path.join(BUILD_DIR, "firmware.bin"), os.path.join(BUILD_DIR, "firmware.elf")
            )
        except OSError as exc:  # never fail a good build over the symbol archive
            elf_sha = None
            print(f"could not archive firmware.elf: {exc}")

        # Published last, by rename, so nothing half-written is ever served.
        ota_tmp = image_path(firmware_version) + ".building"
        with open(ota_tmp, "wb") as f:
            f.write(ota_bin)
        os.replace(merged_tmp, out_path)
        os.replace(ota_tmp, image_path(firmware_version))
        try:
            remove_old_images(req.keep_versions)
        except OSError as exc:
            print(f"could not remove old images: {exc}")

        return {
            "ok": True,
            "size_bytes": os.path.getsize(out_path),
            "version": firmware_version,
            "ota_bin_size_bytes": len(ota_bin),
            "sha256": sha256.hexdigest(),
            "signature": base64.b64encode(signature).decode(),
            "signing_key_fingerprint": signing_key_fingerprint,
            "elf_sha256": elf_sha,
        }
    finally:
        _build_lock.release()
