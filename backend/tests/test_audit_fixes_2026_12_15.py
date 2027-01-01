"""Regression tests for the 2026-12-15 code/security audit of 2.2."""

import datetime

from app import models, schemas, services
from app.clock import utcnow
from app.routers import admin, provision
from app.routers import cardholder_provisioning as cp


def _feed(monkeypatch, recs):
    monkeypatch.setattr(cp, "_call_feed", lambda s, t: recs)


def _settings(db):
    if not db.get(models.CardholderProvisioningSettings, 1):
        db.add(models.CardholderProvisioningSettings(
            id=1, server_url="https://feed", consumer_key="k", consumer_secret="s"))
        db.flush()


def test_a_dismissed_change_does_not_hide_a_later_transfer(db, make, monkeypatch):
    _settings(db)
    recs = [{"idautoID": "p1", "givenName": "Patrick", "sn": "Doe",
             "idautoPersonLocCodes": "010", "idautoPersonJobCode": "7"}]
    _feed(monkeypatch, recs)
    make.cardholder(name="Pat Doe", active=True, idauto_id="p1",
                    provisioning_location_codes="010", provisioning_job_codes="7")
    cp.run_check(db)
    item = db.query(models.ProvisioningPending).one()
    cp.dismiss_pending(item.id, db=db, actor="t")
    cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert db.query(models.ProvisioningPending).count() == 0  # same name change stays dismissed
    recs[0]["idautoPersonLocCodes"] = "060"
    cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    item = db.query(models.ProvisioningPending).one()
    assert item.kind == "changed" and "Locations" in item.detail


def test_lost_badge_pushes_tag_doors_straight_away(db, make, monkeypatch):
    db.add(models.AppSettings(id=1, timezone="UTC"))
    tag = models.DoorTag(name="Staff")
    db.add(tag)
    door = make.door("hs-front", location="HS")
    door.tags = [tag]
    holder = make.cardholder(name="A", active=True)
    holder.tag_grants.append(models.CardholderTagGrant(tag=tag, location=None))
    cred = make.credential(holder, "12-1")
    db.commit()
    published = []
    monkeypatch.setattr(services, "_publish_list", lambda d, cards: published.append(d.slug))
    admin.set_credential_lost(holder.id, cred.id, schemas.CredentialLostIn(is_lost=True), db=db, actor="t")
    assert published == ["hs-front"]


def test_a_device_that_keeps_echoing_never_goes_stale(db):
    mac = "AA:BB:CC:00:00:09"
    secret = provision.announce(schemas.AnnounceIn(mac_address=mac), db=db).claim_secret
    controller = db.query(models.Controller).filter_by(mac_address=mac).one()
    controller.claim_secret_issued_at = utcnow() - datetime.timedelta(minutes=1, seconds=50)
    db.commit()
    provision.announce(schemas.AnnounceIn(mac_address=mac, claim_secret=secret), db=db)  # real device echoes
    controller.claim_secret_issued_at -= datetime.timedelta(seconds=20)  # 2 min since mint, 20 s since echo
    db.commit()
    racer = provision.announce(schemas.AnnounceIn(mac_address=mac), db=db)
    assert racer.claim_secret is None  # no fresh secret for a racer


def test_tag_names_compare_exactly(db):
    db.add(models.DoorTag(name="Admin"))
    db.commit()
    assert admin._clean_tag_name(db, "A_min") == "A_min"


def test_door_location_is_trimmed_on_create():
    assert schemas.DoorCreate(name="Front", location="  HS ").location == "HS"
    assert schemas.DoorCreate(name="Front", location="  ").location is None


def test_moving_into_an_excluded_job_or_location_is_still_a_change(db, make, monkeypatch):
    _settings(db)
    settings = db.get(models.CardholderProvisioningSettings, 1)
    settings.excluded_job_codes = "9999"
    settings.excluded_location_codes = "099"
    make.cardholder(name="Pat Doe", active=True, idauto_id="p1",
                    provisioning_location_codes="010", provisioning_job_codes="7")
    make.cardholder(name="Lee Roe", active=True, idauto_id="p2",
                    provisioning_location_codes="010", provisioning_job_codes="7")
    _feed(monkeypatch, [
        {"idautoID": "p1", "givenName": "Pat", "sn": "Doe", "idautoPersonLocCodes": "010", "idautoPersonJobCode": "9999"},
        {"idautoID": "p2", "givenName": "Lee", "sn": "Roe", "idautoPersonLocCodes": "099", "idautoPersonJobCode": "7"},
    ])
    cp.run_check(db)
    items = {p.idauto_id: p for p in db.query(models.ProvisioningPending)}
    assert "Jobs" in items["p1"].detail and "Locations" in items["p2"].detail
