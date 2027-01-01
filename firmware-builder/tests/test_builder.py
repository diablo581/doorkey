"""Run: cd firmware-builder && python -m pytest -q

The compiler and esptool are faked; everything else in a build (generated
headers, key handling, signing, publishing) is the real code."""
import base64
import hashlib
import os
import subprocess
import sys
import time

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import main  # noqa: E402

CA = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"


@pytest.fixture
def box(tmp_path, monkeypatch):
    keys, fw, out = tmp_path / "keys", tmp_path / "fw", tmp_path / "out"
    build = fw / ".pio" / "build" / "esp32dev"
    for d in (keys, fw / "src", out, build):
        d.mkdir(parents=True)
    for name, value in {
        "KEYS_DIR": keys, "PRIVATE_KEY_PATH": keys / "signing_key.pem", "PUBLIC_KEY_PATH": keys / "signing_pub.pem",
        "NEXT_PRIVATE_KEY_PATH": keys / "signing_key_next.pem", "NEXT_PUBLIC_KEY_PATH": keys / "signing_pub_next.pem",
        "PREVIOUS_DIR": keys / "previous", "FIRMWARE_DIR": fw, "OUTPUT_DIR": out, "BUILD_DIR": build,
        "ELF_ARCHIVE_DIR": fw / ".pio" / "elf", "ELF_INDEX_PATH": fw / ".pio" / "elf" / "index.json",
    }.items():
        monkeypatch.setattr(main, name, str(value))
    monkeypatch.setattr(main, "find_boot_app0", lambda: "boot_app0.bin")

    def compile_ok():
        (build / "firmware.bin").write_bytes(os.urandom(4096))
        (build / "firmware.elf").write_bytes(b"elf")
        return subprocess.CompletedProcess([], 0, "", "")

    def merge_ok(cmd, **_):
        with open(cmd[cmd.index("-o") + 1], "wb") as f:
            f.write(b"merged")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(main, "_run_pio", compile_ok)
    monkeypatch.setattr(main.subprocess, "run", merge_ok)
    return tmp_path


def request(**kw):
    fields = dict(
        ca_pem=CA, wifi_ssid="ssid", wifi_password="pw", backend_host="10.0.0.1", mqtt_host="10.0.0.1",
        provision_key="key", wiegand_d0_pin=26, wiegand_d1_pin=27, relay_pin=12,
    )
    return main.BuildRequest(**{**fields, **kw})


def verify(box, result):
    with open(main.PRIVATE_KEY_PATH, "rb") as f:
        pub = serialization.load_pem_private_key(f.read(), None).public_key()
    image = (box / "out" / f"firmware-{result['version']}.bin").read_bytes()
    assert hashlib.sha256(image).hexdigest() == result["sha256"]
    message = result["version"].encode() + hashlib.sha256(image).digest()
    pub.verify(base64.b64decode(result["signature"]), message, padding.PKCS1v15(), hashes.SHA256())
    with pytest.raises(InvalidSignature):
        pub.verify(base64.b64decode(result["signature"]), b"2" * 14 + message[14:], padding.PKCS1v15(), hashes.SHA256())


def test_build_signs_version_and_image_and_publishes_both_files(box):
    result = main.build(request())
    verify(box, result)
    assert (box / "out" / "firmware-merged.bin").read_bytes() == b"merged"
    assert sorted(p.name for p in (box / "out").iterdir()) == sorted(
        ["firmware-merged.bin", f"firmware-{result['version']}.bin"])
    assert main._read_elf_index() == {result["version"]: result["elf_sha256"]}


def test_values_cannot_break_out_of_the_generated_header(box):
    main.build(request(wifi_password='a"\n#define RELAY_PIN 3\\', provision_key="{relay_pin}"))
    config = (box / "fw" / "src" / "config.h").read_text()
    assert '#define WIFI_PASSWORD   "a\\"\\n#define RELAY_PIN 3\\\\"\n' in config
    assert '#define PROVISION_KEY   "{relay_pin}"\n' in config
    assert [line for line in config.splitlines() if line.startswith("#define RELAY_PIN ")] == ["#define RELAY_PIN       12"]


@pytest.mark.parametrize("bad", [
    {"ca_pem": "nope"}, {"ca_pem": CA + ')EOF";'}, {"ntp_server": 'x"; evil'}, {"wifi_country": "USA"},
])
def test_bad_input_is_refused_before_anything_is_written(box, bad):
    with pytest.raises(HTTPException) as e:
        main.build(request(**bad))
    assert e.value.status_code == 400
    assert list((box / "fw" / "src").iterdir()) == []


def test_failed_merge_leaves_the_published_files_alone(box, monkeypatch):
    main.build(request())
    before = {p.name: p.read_bytes() for p in (box / "out").iterdir()}
    monkeypatch.setattr(main.subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(cmd, 1, "", "boom"))
    with pytest.raises(HTTPException):
        main.build(request())
    assert {p.name: p.read_bytes() for p in (box / "out").iterdir()} == before


def test_release_needs_the_recorded_hash(box):
    result = main.build(request())
    with pytest.raises(HTTPException) as e:
        main.release(main.ReleaseRequest(version=result["version"], sha256="0" * 64))
    assert e.value.status_code == 409
    for version, status in (("20200101000000", 404), ("../../etc/passwd", 400)):
        with pytest.raises(HTTPException) as e:
            main.release(main.ReleaseRequest(version=version, sha256=result["sha256"]))
        assert e.value.status_code == status
    assert main.release(main.ReleaseRequest(version=result["version"], sha256=result["sha256"]))["ok"]


def test_old_images_are_removed_but_never_an_offered_one(box):
    out = box / "out"
    for year in range(2020, 2026):
        (out / f"firmware-{year}0101000000.bin").write_bytes(b"x")
    (out / "README.txt").write_text("keep")
    result = main.build(request(keep_versions=["20200101000000"]))
    assert sorted(p.name for p in out.iterdir()) == sorted([
        "README.txt", "firmware-merged.bin", "firmware-20200101000000.bin", "firmware-20240101000000.bin",
        "firmware-20250101000000.bin", f"firmware-{result['version']}.bin"])


def test_rotation_embeds_both_keys_then_builds_with_the_new_one(box):
    first = main.build(request())["signing_key_fingerprint"]
    main.prepare_key_rotation()
    with pytest.raises(HTTPException):
        main.prepare_key_rotation()
    dual = main.build(request(expected_signing_key_fingerprint=first))
    assert dual["signing_key_fingerprint"] == first
    assert (box / "fw" / "src" / "ota_verify_pub.h").read_text().count("BEGIN PUBLIC KEY") == 2

    promoted = main.promote_key_rotation()
    assert promoted["current_key_fingerprint"] != first and not promoted["rotation_prepared"]
    # The backend still has the old key on record until this build returns.
    result = main.build(request(expected_signing_key_fingerprint=first))
    assert result["signing_key_fingerprint"] == promoted["current_key_fingerprint"]
    verify(box, result)
    assert (box / "fw" / "src" / "ota_verify_pub.h").read_text().count("BEGIN PUBLIC KEY") == 1
    for name in ("signing_key.pem", f"previous/{promoted['previous_keys'][0][:-4]}.pem"):
        assert (box / "keys" / name).stat().st_mode & 0o777 == 0o600


def test_missing_or_foreign_signing_key_is_refused(box):
    first = main.build(request())["signing_key_fingerprint"]
    os.remove(main.PRIVATE_KEY_PATH)
    with pytest.raises(HTTPException) as e:
        main.build(request(expected_signing_key_fingerprint=first))
    assert e.value.status_code == 409 and not os.path.exists(main.PRIVATE_KEY_PATH)
    main.rotation_status()  # creates a key nothing trusts
    with pytest.raises(HTTPException) as e:
        main.build(request(expected_signing_key_fingerprint=first))
    assert e.value.status_code == 409


def test_half_written_next_key_is_not_a_rotation(box):
    """A crash between the two writes must not let an untrusted key be promoted."""
    current = main.rotation_status()["current_key_fingerprint"]
    main.prepare_key_rotation()
    os.remove(main.NEXT_PUBLIC_KEY_PATH)
    with pytest.raises(HTTPException):
        main.promote_key_rotation()
    assert main.rotation_status()["current_key_fingerprint"] == current
    assert main._load_next_public_pem() == ""
    assert main.prepare_key_rotation()["rotation_prepared"]


def test_status_survives_a_missing_public_key_file(box):
    fp = main.rotation_status()["current_key_fingerprint"]
    os.remove(main.PUBLIC_KEY_PATH)
    assert main.rotation_status()["current_key_fingerprint"] == fp


def test_compile_timeout_kills_the_compilers_too(tmp_path, monkeypatch):
    marker = tmp_path / "still-running"
    pio = tmp_path / "pio"
    pio.write_text(f"#!/bin/sh\n(sleep 1; touch {marker}) &\nwait\n")
    pio.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(main, "FIRMWARE_DIR", str(tmp_path))
    monkeypatch.setattr(main, "PIO_TIMEOUT_S", 0.2)
    with pytest.raises(HTTPException) as e:
        main._run_pio()
    assert e.value.status_code == 504
    time.sleep(1.2)
    assert not marker.exists()
