"""Door tags."""

import pytest
from fastapi import HTTPException

from app import models, schemas, services
from app.routers import admin


@pytest.fixture(autouse=True)
def no_mqtt(monkeypatch):
    published = []
    monkeypatch.setattr(services, "publish_door_allowlist", lambda db, door: published.append(door.id))
    return published


def door(db, name, location=None):
    return admin.create_door(schemas.DoorCreate(name=name, location=location), db=db, actor="t")


def tag(db, name):
    return admin.create_door_tag(schemas.DoorTagIn(name=name), db=db, actor="t")


def tag_door(db, d, *tags):
    admin.set_door_tags(d.id, schemas.DoorTagsIn(tag_ids=[t.id for t in tags]), db=db, actor="t")


def test_tags_marked_on_new_doors_are_put_on_new_doors(db):
    maint = tag(db, "Maint")
    tag(db, "Staff")
    out = admin.set_door_tag_on_new_doors(maint.id, schemas.DoorTagNewDoorsIn(on_new_doors=True), db=db, actor="t")
    assert out.on_new_doors is True
    d = door(db, "New Door", "HS")
    assert [t.name for t in db.get(models.Door, d.id).tags] == ["Maint"]


def test_tag_names_are_unique_whatever_the_case(db):
    tag(db, "Staff")
    with pytest.raises(HTTPException):
        tag(db, "staff")


def test_moving_a_door_keeps_its_slug(db):
    d = door(db, "Annex", "TC")
    slug = d.slug
    moved = admin.set_door_location(d.id, schemas.DoorLocationIn(location="HS"), db=db, actor="t")
    assert moved.slug == slug and moved.location == "HS"
    with pytest.raises(HTTPException):  # same name at the same place: refused
        admin.set_door_location(door(db, "Annex", "HS2").id, schemas.DoorLocationIn(location="HS"), db=db, actor="t")


def test_deleting_a_tag_takes_it_off_doors_and_people(db, make):
    d = make.door()
    pat = make.cardholder("Pat", doors=[d], credentials=["1"])
    assert services.compute_allowlist(db, d) == ["1"]
    admin.delete_door_tag(d.tags[0].id, db=db, actor="t")
    assert services.compute_allowlist(db, d) == []
    assert db.get(models.Cardholder, pat.id).tag_grants == []
