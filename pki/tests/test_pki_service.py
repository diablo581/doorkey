"""Run: cd pki && python -m pytest -q   (needs `cryptography` + `pytest`).

Time is injected (Config.now_fn) so decades of renewals/expiry can be
exercised in milliseconds - the whole point of these tests is the
"what happens in year N" behaviour."""
import datetime
import json
import os
import shutil
import sys

import pytest
from cryptography import x509

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pki_service as pki  # noqa: E402

UTC = datetime.timezone.utc
T0 = datetime.datetime(2026, 9, 23, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, days):
        self.t = self.t + datetime.timedelta(days=days)


@pytest.fixture
def env(tmp_path):
    clock = Clock(T0)
    cfg = pki.Config(
        pki_dir=str(tmp_path),
        ca_key_bits=2048,
        leaf_key_bits=2048,
        now_fn=clock,
    )
    return cfg, clock


def write_names(cfg, names):
    os.makedirs(os.path.dirname(cfg.control_config), exist_ok=True)
    with open(cfg.control_config, "w") as f:
        json.dump({"names": names}, f)


def leaf_cert(cfg):
    with open(os.path.join(cfg.current_link, "server.pem"), "rb") as f:
        return x509.load_pem_x509_certificate(f.read())


def ca_cert(cfg):
    with open(cfg.ca_pem, "rb") as f:
        return x509.load_pem_x509_certificate(f.read())


def test_fresh_install_builds_a_valid_chain(env):
    cfg, clock = env
    write_names(cfg, ["door.example.org", "10.1.2.3"])
    status = pki.run_once(cfg)
    assert status["ok"], status
    ca, leaf = ca_cert(cfg), leaf_cert(cfg)
    leaf.verify_directly_issued_by(ca)
    # 100-year CA, 10-year server cert, leaf notBefore == CA notBefore.
    assert (ca.not_valid_after_utc - ca.not_valid_before_utc).days >= 36499
    assert (leaf.not_valid_after_utc - clock()).days == 3650
    assert leaf.not_valid_before_utc == ca.not_valid_before_utc
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert set(san.get_values_for_type(x509.DNSName)) == {"door.example.org", "10.1.2.3", "localhost", "127.0.0.1"}
    assert {str(i) for i in san.get_values_for_type(x509.IPAddress)} == {"10.1.2.3", "127.0.0.1"}
    eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku)[0].dotted_string == "1.3.6.1.5.5.7.3.1"
    assert leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    # Public artifacts exist and the CA there is the CA on disk.
    assert open(cfg.public_ca, "rb").read() == open(cfg.ca_pem, "rb").read()
    assert open(cfg.public_bundle, "rb").read() == open(cfg.ca_pem, "rb").read()
    assert os.path.islink(cfg.current_link) and not os.path.isabs(os.readlink(cfg.current_link))
    assert os.stat(os.path.join(cfg.current_link, "server.key")).st_mode & 0o777 == 0o600
    assert os.stat(cfg.ca_key).st_mode & 0o777 == 0o600


def test_idempotent(env):
    cfg, _ = env
    write_names(cfg, ["door.example.org"])
    pki.run_once(cfg)
    ca_fp, leaf_fp = pki.fingerprint(ca_cert(cfg)), pki.fingerprint(leaf_cert(cfg))
    link = os.readlink(cfg.current_link)
    for _ in range(3):
        pki.run_once(cfg)
    assert pki.fingerprint(ca_cert(cfg)) == ca_fp
    assert pki.fingerprint(leaf_cert(cfg)) == leaf_fp
    assert os.readlink(cfg.current_link) == link


def test_name_change_reissues_leaf_but_never_the_ca(env):
    cfg, clock = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    ca_fp, leaf_fp = pki.fingerprint(ca_cert(cfg)), pki.fingerprint(leaf_cert(cfg))
    clock.advance(1)
    write_names(cfg, ["a.example.org", "b.example.org"])
    pki.run_once(cfg)
    assert pki.fingerprint(ca_cert(cfg)) == ca_fp
    assert pki.fingerprint(leaf_cert(cfg)) != leaf_fp
    assert pki.leaf_dns_names(leaf_cert(cfg)) == {"a.example.org", "b.example.org", "localhost", "127.0.0.1"}


def test_reissue_flag(env):
    cfg, clock = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    before = pki.fingerprint(leaf_cert(cfg))
    clock.advance(1)
    open(cfg.reissue_flag, "w").close()
    pki.run_once(cfg)
    assert pki.fingerprint(leaf_cert(cfg)) != before
    assert not os.path.exists(cfg.reissue_flag)


def test_old_versions_are_pruned_but_current_survives(env):
    cfg, clock = env
    for i in range(6):
        clock.advance(1)
        write_names(cfg, [f"n{i}.example.org"])
        pki.run_once(cfg)
    versions = os.listdir(os.path.join(cfg.server_dir, "versions"))
    assert len(versions) == 3
    assert os.path.basename(os.readlink(cfg.current_link)) in versions
    leaf_cert(cfg)  # current still readable


def test_server_cert_auto_renews_long_before_expiry_and_ca_is_untouched(env):
    cfg, clock = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    ca_fp, first = pki.fingerprint(ca_cert(cfg)), leaf_cert(cfg)
    # 4 years in: still > 5 years left, no renewal.
    clock.advance(365 * 4)
    pki.run_once(cfg)
    assert pki.fingerprint(leaf_cert(cfg)) == pki.fingerprint(first)
    # Cross the renew-before threshold (5y left): renews itself.
    clock.advance(365 * 2)
    status = pki.run_once(cfg)
    renewed = leaf_cert(cfg)
    assert pki.fingerprint(renewed) != pki.fingerprint(first)
    assert (renewed.not_valid_after_utc - clock()).days == 3650
    renewed.verify_directly_issued_by(ca_cert(cfg))
    assert pki.fingerprint(ca_cert(cfg)) == ca_fp
    assert status["ok"]


def test_thirty_years_of_operation_never_lapses(env):
    cfg, clock = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    for _ in range(30):
        clock.advance(365)
        status = pki.run_once(cfg)
        leaf = leaf_cert(cfg)
        assert leaf.not_valid_after_utc > clock() + datetime.timedelta(days=1800), clock()
        assert status["ok"], status


def test_renewal_survives_the_service_being_dead_for_years(env):
    cfg, clock = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    # Nothing runs for 9 years (the 10-year cert is still valid, just
    # 1 year from the end), then the service wakes up and renews at once.
    clock.advance(365 * 9)
    assert leaf_cert(cfg).not_valid_after_utc > clock()
    pki.run_once(cfg)
    assert (leaf_cert(cfg).not_valid_after_utc - clock()).days > 3000


def test_half_present_ca_is_never_replaced(env):
    cfg, _ = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    leaf_fp = pki.fingerprint(leaf_cert(cfg))
    os.unlink(cfg.ca_key)
    status = pki.run_once(cfg)
    assert not status["ok"] and "half-present" in status["error"]
    assert not os.path.exists(cfg.ca_key)  # nothing was invented
    assert pki.fingerprint(leaf_cert(cfg)) == leaf_fp  # old server cert keeps serving


def test_corrupt_or_mismatched_ca_is_an_error_not_a_reset(env):
    cfg, _ = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    good = open(cfg.ca_pem, "rb").read()
    open(cfg.ca_pem, "wb").write(b"garbage")
    assert "can't be read" in pki.run_once(cfg)["error"]
    open(cfg.ca_pem, "wb").write(good)
    # A different, valid CA cert with the wrong key:
    other_key, other_cert = pki.build_ca(cfg, T0)
    open(cfg.ca_pem, "wb").write(pki._pem_cert(other_cert))
    assert "don't match" in pki.run_once(cfg)["error"]
    open(cfg.ca_pem, "wb").write(good)
    assert pki.run_once(cfg)["ok"]


def test_wrong_host_clock_refuses_to_mint_a_ca(env):
    cfg, clock = env
    clock.t = datetime.datetime(2020, 1, 1, tzinfo=UTC)
    write_names(cfg, ["a.example.org"])
    status = pki.run_once(cfg)
    assert "clock" in status["error"]
    assert not os.path.exists(cfg.ca_pem)


def test_clock_before_the_cas_creation_does_not_reissue_every_cycle(env):
    """Dead RTC battery after a reboot: each reissue would restart the broker."""
    cfg, clock = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    link = os.readlink(cfg.current_link)
    clock.t = datetime.datetime(2020, 1, 1, tzinfo=UTC)
    for _ in range(3):
        status = pki.run_once(cfg)
        clock.advance(1)
    assert os.readlink(cfg.current_link) == link
    assert not status["ok"] and any("clock" in w for w in status["warnings"])
    clock.t = T0
    assert pki.run_once(cfg)["ok"]


def test_lost_ca_directory_is_an_error_not_a_fresh_install(env):
    cfg, _ = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    leaf_fp = pki.fingerprint(leaf_cert(cfg))
    shutil.rmtree(os.path.dirname(cfg.ca_key))
    status = pki.run_once(cfg)
    assert "is gone" in status["error"]
    assert not os.path.exists(cfg.ca_key)
    assert pki.fingerprint(leaf_cert(cfg)) == leaf_fp


def test_non_ascii_name_is_dropped_not_fatal(env):
    cfg, _ = env
    write_names(cfg, ["t\u00fcr.example.org", "good.example.org"])
    assert pki.run_once(cfg)["ok"]
    assert pki.leaf_dns_names(leaf_cert(cfg)) == {"good.example.org", "localhost", "127.0.0.1"}


def test_no_config_keeps_existing_names_and_bad_names_are_dropped(env):
    cfg, _ = env
    write_names(cfg, ["good.example.org", "bad name!", "", "-nope.example.org", 5])
    pki.run_once(cfg)
    assert pki.leaf_dns_names(leaf_cert(cfg)) == {"good.example.org", "localhost", "127.0.0.1"}
    fp = pki.fingerprint(leaf_cert(cfg))
    os.unlink(cfg.control_config)
    pki.run_once(cfg)
    assert pki.fingerprint(leaf_cert(cfg)) == fp
    open(cfg.control_config, "w").write("{not json")
    pki.run_once(cfg)
    assert pki.fingerprint(leaf_cert(cfg)) == fp


def test_ca_lifetime_warning_appears_a_decade_ahead(env):
    cfg, clock = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    clock.advance(365 * 89)  # ~11 years left: no warning yet
    assert not any("root CA expires" in w for w in pki.run_once(cfg)["warnings"])
    clock.advance(365 * 2)  # ~9 years left
    status = pki.run_once(cfg)
    assert any("root CA expires" in w for w in status["warnings"])
    assert not status["ok"]


def test_no_reissue_loop_in_the_cas_final_years(env):
    cfg, clock = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    clock.advance(365 * 96)  # CA has ~4 years left; new certs get clipped to its end
    pki.run_once(cfg)
    versions = set(os.listdir(os.path.join(cfg.server_dir, "versions")))
    link = os.readlink(cfg.current_link)
    for _ in range(50):
        clock.advance(1)
        pki.run_once(cfg)
    assert os.readlink(cfg.current_link) == link  # no endless reissuing
    assert set(os.listdir(os.path.join(cfg.server_dir, "versions"))) == versions


def test_ca_rotation_flow(env):
    cfg, clock = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    old_ca = ca_cert(cfg)
    pki.prepare_rotation(cfg)
    bundle = open(cfg.public_bundle, "rb").read()
    assert bundle.count(b"BEGIN CERTIFICATE") == 2
    assert pki.run_once(cfg)["rotation"]["next_ca_prepared"]
    with pytest.raises(pki.PkiError):
        pki.prepare_rotation(cfg)  # can't stack rotations
    # Server keeps using the OLD ca until promotion:
    leaf_cert(cfg).verify_directly_issued_by(old_ca)
    clock.advance(30)
    pki.promote_rotation(cfg)
    status = pki.run_once(cfg)
    new_ca = ca_cert(cfg)
    assert pki.fingerprint(new_ca) != pki.fingerprint(old_ca)
    leaf_cert(cfg).verify_directly_issued_by(new_ca)
    assert open(cfg.public_bundle, "rb").read().count(b"BEGIN CERTIFICATE") == 1
    assert not status["rotation"]["next_ca_prepared"]
    assert any(n.startswith("ca-") for n in os.listdir(os.path.join(cfg.pki_dir, "ca", "previous")))
    with pytest.raises(pki.PkiError):
        pki.promote_rotation(cfg)  # nothing prepared anymore


def test_crashed_ca_creation_leaves_no_half_ca(env, monkeypatch):
    cfg, _ = env
    write_names(cfg, ["a.example.org"])
    real = pki._atomic_write
    calls = {"n": 0}

    def flaky(path, *a, **k):
        if path.endswith("ca.pem") and ".creating" in path:
            calls["n"] += 1
            raise OSError("disk full")
        return real(path, *a, **k)

    monkeypatch.setattr(pki, "_atomic_write", flaky)
    status = pki.run_once(cfg)
    assert "unexpected" in status["error"]
    assert not os.path.exists(cfg.ca_key) and not os.path.exists(cfg.ca_pem)
    monkeypatch.setattr(pki, "_atomic_write", real)
    assert pki.run_once(cfg)["ok"]  # next cycle recovers cleanly


def test_status_file_is_written_and_valid_json(env):
    cfg, _ = env
    write_names(cfg, ["a.example.org"])
    pki.run_once(cfg)
    s = json.load(open(cfg.status_file))
    assert s["ca"]["days_left"] > 36000 and s["server"]["days_left"] >= 3649
    assert s["ca"]["fingerprint_sha256"].count(":") == 31
