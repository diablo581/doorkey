"""announce() is gated only by the shared PROVISION_KEY, not a per-device
secret - a race (2026-10-19 security audit, MEDIUM #3) let anyone holding
that key and a known MAC call it faster than the real device and walk
away with the controller's one-time api_key. Controller.claim_secret,
bound at the first announce() a MAC is ever seen, closes that."""

import datetime

import pytest
from fastapi import HTTPException

from app import models, schemas
from app.clock import utcnow
from app.routers import admin as admin_router
from app.routers import provision


def test_first_announce_issues_a_secret(db):
    resp = provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:10"), db=db)
    assert resp.claim_secret is not None
    controller = db.query(models.Controller).filter_by(mac_address="AA:BB:CC:DD:EE:10").first()
    assert controller.claim_secret == resp.claim_secret


def test_second_announce_never_reissues_the_secret(db):
    first = provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:11"), db=db)
    second = provision.announce(
        schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:11", claim_secret=first.claim_secret), db=db
    )
    assert second.claim_secret is None


def test_a_racer_without_the_secret_cannot_collect_the_api_key(db, make):
    door = make.door()
    provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:12"), db=db)  # the real device's first contact
    controller = db.query(models.Controller).filter_by(mac_address="AA:BB:CC:DD:EE:12").first()
    controller.relay_count = 1
    db.add(models.ControllerRelay(controller_id=controller.id, relay_index=0, door_id=door.id))
    controller.api_key = "real-key"
    db.commit()

    # The racer knows the MAC and the shared provision key, but never saw
    # the secret issued on first contact.
    racer = provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:12"), db=db)
    assert racer.claimed is True  # door assignment/claim status isn't secret
    assert racer.api_key == ""  # the credential itself is refused

    db.refresh(controller)
    assert controller.api_key_delivered_at is None  # still undelivered - the real device can still collect it


def test_the_real_device_collects_its_key_with_the_right_secret(db, make):
    door = make.door()
    first = provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:13"), db=db)
    controller = db.query(models.Controller).filter_by(mac_address="AA:BB:CC:DD:EE:13").first()
    db.add(models.ControllerRelay(controller_id=controller.id, relay_index=0, door_id=door.id))
    controller.api_key = "real-key"
    db.commit()

    resp = provision.announce(
        schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:13", claim_secret=first.claim_secret), db=db
    )
    assert resp.api_key == "real-key"


def collect(db, mac):
    """A board with no secret: it gets one, and the key when it echoes it."""
    first = provision.announce(schemas.AnnounceIn(mac_address=mac), db=db)
    assert first.claimed and first.api_key == "" and first.claim_secret
    return provision.announce(schemas.AnnounceIn(mac_address=mac, claim_secret=first.claim_secret), db=db)


def test_the_key_is_repeated_until_it_is_used(db, make):
    """The reply carrying it can be lost."""
    mac = "AA:BB:CC:DD:EE:15"
    controller = models.Controller(mac_address=mac, api_key="real-key", relay_count=1)
    controller.relays = [models.ControllerRelay(relay_index=0, door_id=make.door().id)]
    db.add(controller)
    db.commit()
    assert collect(db, mac).api_key == "real-key"
    again = schemas.AnnounceIn(mac_address=mac, claim_secret=controller.claim_secret)
    assert provision.announce(again, db=db).api_key == "real-key"
    assert provision.announce(schemas.AnnounceIn(mac_address=mac, claim_secret="guess"), db=db).api_key == ""
    controller.last_seen = utcnow()  # authenticate_controller()
    db.commit()
    assert provision.announce(again, db=db).api_key == ""


def test_new_boards_are_refused_past_the_limit(db, monkeypatch):
    monkeypatch.setattr(provision, "MAX_UNCLAIMED", 1)
    known = schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:16")
    provision.announce(known, db=db)
    with pytest.raises(HTTPException) as e:
        provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:17"), db=db)
    assert e.value.status_code == 429
    provision.announce(known, db=db)


def test_a_legacy_row_with_no_secret_on_file_can_still_collect(db, make):
    """A controller claimed before this field existed (claim_secret NULL)
    is treated as first contact on its next announce."""
    door = make.door()
    controller = models.Controller(mac_address="AA:BB:CC:DD:EE:14", api_key="real-key", relay_count=1)
    db.add(controller)
    db.flush()
    db.add(models.ControllerRelay(controller_id=controller.id, relay_index=0, door_id=door.id))
    db.commit()
    assert controller.claim_secret is None

    resp = collect(db, "AA:BB:CC:DD:EE:14")
    assert resp.api_key == "real-key"


class TestStaleSecretSelfHeals:
    """Found live 2026-11-10: a controller's very first announce response -
    the one carrying its one and only claim_secret - can be lost (a dropped
    connection, a reset mid-request). The row is then stuck forever: its
    claim_secret is set, the device never learned it, and nothing ever
    re-mints it. announce() now treats an old, still-undelivered secret as
    abandoned and starts over."""

    def test_a_stale_never_delivered_secret_is_reissued_and_delivers(self, db, make):
        door = make.door()
        provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:20"), db=db)
        controller = db.query(models.Controller).filter_by(mac_address="AA:BB:CC:DD:EE:20").first()
        db.add(models.ControllerRelay(controller_id=controller.id, relay_index=0, door_id=door.id))
        controller.api_key = "real-key"
        controller.claim_secret_issued_at = utcnow() - datetime.timedelta(minutes=5)
        db.commit()

        # The device never learned the original secret, so it sends none -
        # same shape as a racer's request, but this one should now succeed.
        assert collect(db, "AA:BB:CC:DD:EE:20").api_key == "real-key"

    def test_a_fresh_undelivered_secret_still_refuses_a_mismatch(self, db, make):
        """Same setup, but the secret is recent - staleness must not apply
        to the ordinary pre-claim window the original MEDIUM #3 fix covers."""
        door = make.door()
        provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:21"), db=db)
        controller = db.query(models.Controller).filter_by(mac_address="AA:BB:CC:DD:EE:21").first()
        db.add(models.ControllerRelay(controller_id=controller.id, relay_index=0, door_id=door.id))
        controller.api_key = "real-key"
        db.commit()

        resp = provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:21"), db=db)
        assert resp.claimed is True
        assert resp.api_key == ""

    def test_staleness_never_reopens_an_already_delivered_key(self, db, make):
        door = make.door()
        provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:22"), db=db)
        controller = db.query(models.Controller).filter_by(mac_address="AA:BB:CC:DD:EE:22").first()
        db.add(models.ControllerRelay(controller_id=controller.id, relay_index=0, door_id=door.id))
        controller.api_key = "real-key"
        controller.api_key_delivered_at = utcnow() - datetime.timedelta(days=1)
        controller.claim_secret_issued_at = utcnow() - datetime.timedelta(days=1)
        db.commit()

        resp = provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:22"), db=db)
        assert resp.api_key == ""  # already delivered once - never handed out again


class TestResetClaimSecret:
    def test_clears_the_secret_so_the_next_announce_self_heals(self, db, make):
        door = make.door()
        provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:23"), db=db)
        controller = db.query(models.Controller).filter_by(mac_address="AA:BB:CC:DD:EE:23").first()
        db.add(models.ControllerRelay(controller_id=controller.id, relay_index=0, door_id=door.id))
        controller.api_key = "real-key"
        db.commit()
        assert controller.claim_secret is not None

        admin_router.reset_claim_secret(controller.id, db=db, actor="tester")
        db.refresh(controller)
        assert controller.claim_secret is None
        assert controller.claim_secret_issued_at is None

        assert collect(db, "AA:BB:CC:DD:EE:23").api_key == "real-key"
