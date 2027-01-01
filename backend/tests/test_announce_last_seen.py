"""announce() is gated only by the shared PROVISION_KEY, not a per-device
secret, so anyone holding that key could call it with an already-claimed
controller's MAC. last_seen must only move for a genuinely unclaimed
device - otherwise that's a way to make the Controllers tab say a door
is reachable when it isn't (2026-10-19 security audit, LOW #12)."""

import datetime

from app import models, schemas
from app.routers import provision


def test_announce_updates_last_seen_for_an_unclaimed_device(db):
    provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:01"), db=db)
    controller = db.query(models.Controller).filter_by(mac_address="AA:BB:CC:DD:EE:01").first()
    assert controller.last_seen is not None


def test_announce_never_touches_last_seen_for_an_already_claimed_device(db):
    stale = datetime.datetime(2020, 1, 1)
    controller = models.Controller(
        mac_address="AA:BB:CC:DD:EE:02", api_key="real-key", relay_count=1, last_seen=stale,
    )
    db.add(controller)
    db.commit()

    provision.announce(schemas.AnnounceIn(mac_address="AA:BB:CC:DD:EE:02"), db=db)

    db.refresh(controller)
    assert controller.last_seen == stale
