"""Regressions: provisioning review, notifications and the heap watch."""

import datetime
import time
import types

import pytest
from fastapi import HTTPException

from app import models, mqtt_client, notifications, schemas, services
from app.clock import utcnow
from app.routers import admin, mist, wave
from app.routers import cardholder_provisioning as cp


@pytest.fixture()
def feed(db, monkeypatch):
    db.add(models.CardholderProvisioningSettings(
        id=1, server_url="https://feed", consumer_key="k", consumer_secret="s", last_full_resync_at=utcnow()))
    db.commit()
    records = []
    monkeypatch.setattr(cp, "_call_feed", lambda settings, since: records)
    return records


def person(i="p1", given="Pat", sn="Doe", codes="010", **kw):
    return {"idautoID": i, "givenName": given, "sn": sn, "idautoPersonLocCodes": codes, **kw}


def test_heap_watch_counts_heartbeats_as_fresh_readings(db, make, monkeypatch):
    c = make.controller(door=make.door())
    c.largest_free_block_bytes = 5000
    c.last_seen = utcnow() - datetime.timedelta(minutes=15)  # between REST polls
    c.last_heartbeat_at = utcnow()
    db.commit()
    restarted, emails = [], []
    monkeypatch.setattr(mqtt_client, "restart_controller", restarted.append)
    monkeypatch.setattr(notifications, "notify", lambda *a, **kw: emails.append(a))
    monkeypatch.setattr(services, "_heap_low_since", {c.id: time.monotonic() - services.HEAP_SUSTAINED_SECONDS - 1})
    monkeypatch.setattr(services, "_heap_last_restart", {})
    services._heap_watch_tick()
    assert restarted == ["front"]
    assert "only 4 KB of" in emails[0][2][0]


def test_a_departure_is_emailed_once_and_is_not_called_handled(db, make, feed, monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "provisioning_updates", lambda *a: sent.append(a))
    monkeypatch.setattr(services, "_last_known_pending", None)
    make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="020")
    db.commit()
    feed[:] = [person()]
    services._cardholder_provisioning_check_tick()  # a "changed" item
    sent.clear()
    feed[:] = [person(idautoPersonSourceStatus="I")]
    services._cardholder_provisioning_check_tick()
    services._cardholder_provisioning_check_tick()
    assert sent == [([], [], [], ["Pat Doe"], [])]


def test_a_dismissed_change_does_not_hide_the_person_once_their_record_is_deleted(db, feed):
    db.add(models.ProvisioningDismissed(idauto_id="p1", detail="Name: A → B"))
    db.commit()
    feed[:] = [person()]
    cp.run_check(db)
    assert db.query(models.ProvisioningPending).one().kind == "new"


def test_renaming_a_location_does_not_announce_a_pending_change_again(db, make, feed):
    make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="020")
    db.commit()
    feed[:] = [person()]
    assert cp.run_check(db).changed_count == 1
    db.add(models.LocationDoorMapping(location_code="010", name="High School"))
    db.commit()
    assert cp.run_check(db).changed_count == 0
    assert "High School" in db.query(models.ProvisioningPending).one().detail


def test_reusing_an_inactive_holders_badge_is_audited(db, make):
    make.cardholder("Gone", active=False, credentials=["4821"])
    new = make.cardholder("New")
    cp._add_badge_and_pin(db, new, "4821", "t")
    db.commit()
    row = db.query(models.AuditLogEntry).one()
    assert (row.action, row.target_label) == ("delete_credential", "badge:4821") and "Gone" in row.detail


def test_cooldown_goes_by_when_events_happened(monkeypatch):
    monkeypatch.setattr(notifications, "_last_sent", {})
    first, second = (notifications._Job("lockdown_end", "s", [], "lockdown_end:X", utcnow()) for _ in range(2))
    notifications._last_sent["lockdown_end:X"] = first.queued
    assert not notifications._allowed_now(second, second.queued + 60)  # reached a minute late


def test_one_bad_recipient_does_not_stop_the_rest(db, make, monkeypatch):
    db.add(models.SmtpSettings(id=1, enabled=True, host="h", from_address="a@b.org"))
    for name in ("one", "two"):
        a = make.account(name, "admin")
        a.email, a.notify_lockdown = f"{name}@b.org", True
    db.commit()
    tried = []

    def send(settings, to, subject, body):
        tried.extend(to)
        if to == ["one@b.org"]:
            raise ValueError("bad header")

    monkeypatch.setattr(notifications, "send_email", send)
    monkeypatch.setattr(notifications, "_last_sent", {})
    notifications._process(notifications._Job("lockdown_start", "s", ["x"], "k", utcnow()))
    assert sorted(tried) == ["one@b.org", "two@b.org"]


def test_clean_line_drops_unicode_line_breaks():
    assert notifications.clean_line("a\u2028b\r\nc\x85d") == "a b c d"


def test_a_malformed_server_address_is_an_error_not_a_crash(monkeypatch):
    bad = "https://nvr:70x1"
    server = types.SimpleNamespace(server_url=bad, username="u", password="p", verify_tls=True, auth_type="local")
    for login in (wave._login_local, wave._login_cloud):
        with pytest.raises(wave.WaveError):
            login(server)
    with pytest.raises(cp.FeedError):
        cp._call_feed(types.SimpleNamespace(server_url=bad, consumer_key="k", consumer_secret="s"), "x")
    monkeypatch.setattr(mist, "MIST_API_BASE", bad)
    with pytest.raises(mist.MistError):
        mist.get_org_name("o", "k")


def test_turning_off_wave_tls_checks_needs_the_password(db):
    server = models.WaveServer(name="N", server_url="https://nvr", username="u", password="p", auth_type="local", verify_tls=True)
    db.add(server)
    db.commit()
    payload = schemas.WaveServerIn(name="N", server_url="https://nvr", username="u", password="", verify_tls=False)
    with pytest.raises(HTTPException):
        wave.update_server(server.id, payload, db=db, actor="t")


def test_cardholder_and_credential_input_is_checked(db, make):
    with pytest.raises(HTTPException):
        admin.create_cardholder(schemas.CardholderCreate(name="  "), db=db, actor="t")
    with pytest.raises(HTTPException):
        admin.add_credential(make.cardholder("A").id, schemas.CredentialCreate(type="other", value="1"), db=db, actor="t")
