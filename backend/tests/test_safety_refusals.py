"""Changes refused because they would silently leave a door in the wrong state."""

import datetime

import pytest
from fastapi import HTTPException

from app import auth, models, mqtt_client, schemas, services
from app.clock import utcnow
from app.routers import admin


@pytest.fixture()
def broker(monkeypatch):
    state = {"up": True, "lockdown": [], "hold": []}
    monkeypatch.setattr(mqtt_client, "is_connected", lambda: state["up"])
    monkeypatch.setattr(mqtt_client, "set_lockdown", lambda slug, on: state["lockdown"].append((slug, on)))
    monkeypatch.setattr(mqtt_client, "set_hold_open", lambda slug, on: state["hold"].append((slug, on)))
    return state


def _refused(code, fn, *args, **kw):
    with pytest.raises(HTTPException) as err:
        fn(*args, **kw)
    assert err.value.status_code == code
    return err.value.detail


def _lock(db, location, active=True):
    return admin.lockdown_location(schemas.LockdownIn(location=location, active=active, minutes=30), db=db, actor="t")


@pytest.mark.parametrize("active", [True, False])
def test_lockdown_and_hold_are_refused_and_not_recorded_while_the_broker_is_down(db, make, broker, active):
    door = make.door(location="HS")
    before = None if active else utcnow() + datetime.timedelta(minutes=9)
    door.lockdown_until = before
    db.commit()
    broker["up"] = False
    _refused(503, _lock, db, "HS", active)
    _refused(503, admin.hold_door, door.id, schemas.HoldIn(active=active, minutes=5), db=db, actor="t")
    db.refresh(door)
    assert door.lockdown_until == before and door.hold_until is None
    assert db.query(models.AuditLogEntry).count() == 0


def test_an_expired_lockdown_or_hold_is_released_once_the_broker_is_back(db, make, broker):
    door = make.door(location="HS")
    door.lockdown_until = door.hold_until = utcnow() - datetime.timedelta(minutes=1)
    db.commit()
    broker["up"] = False
    services._lockdown_expiry_tick()
    services._hold_expiry_tick()
    db.refresh(door)
    assert door.lockdown_until and door.hold_until and not broker["lockdown"]
    broker["up"] = True
    services._lockdown_expiry_tick()
    services._hold_expiry_tick()
    db.refresh(door)
    assert door.lockdown_until is None and door.hold_until is None
    assert broker["lockdown"] == [("front", False)] and broker["hold"] == [("front", False)]


def test_no_door_joins_or_leaves_a_locked_down_building(db, make, broker):
    locked, other = make.door("a", location="HS"), make.door("b", location="MS")
    db.commit()
    _lock(db, "HS")
    _refused(409, admin.create_door, schemas.DoorCreate(name="New", location="HS"), db=db, actor="t")
    _refused(409, admin.set_door_location, other.id, schemas.DoorLocationIn(location="HS"), db=db, actor="t")
    _refused(409, admin.set_door_location, locked.id, schemas.DoorLocationIn(location="MS"), db=db, actor="t")
    admin.create_door(schemas.DoorCreate(name="New", location="MS"), db=db, actor="t")
    _lock(db, "HS", active=False)
    admin.set_door_location(other.id, schemas.DoorLocationIn(location="HS"), db=db, actor="t")


def test_a_group_with_members_cannot_be_deleted(db, make):
    group = make.group("Days")
    active, gone = make.cardholder(name="A", active=True), make.cardholder(name="Gone Person", active=False)
    group.cardholders = [active, gone]
    db.commit()
    assert "Gone Person" in _refused(409, admin.delete_group, group.id, db=db, actor="t")
    group.cardholders = []
    db.commit()
    admin.delete_group(group.id, db=db, actor="t")
    assert db.get(models.Group, group.id) is None


def test_a_session_in_constant_use_still_ends_after_30_days(db, monkeypatch):
    account = models.GuiAccount(username="x", role="admin", active=True, password_hash="h", password_salt="s")
    db.add(account)
    db.commit()
    start = utcnow()
    token = auth.create_session(account)
    for day in range(1, 30):
        monkeypatch.setattr(auth, "utcnow", lambda d=day: start + datetime.timedelta(days=d))
        assert auth._get_session(token)
    monkeypatch.setattr(auth, "utcnow", lambda: start + datetime.timedelta(days=30, minutes=1))
    assert auth._get_session(token) is None
