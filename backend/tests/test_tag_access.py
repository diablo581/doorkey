"""Door access from tags."""

import pytest
from fastapi import HTTPException

from app import models, schemas, services, tag_access
from app.routers import admin
from app.routers import cardholder_provisioning as cp


@pytest.fixture(autouse=True)
def no_mqtt(monkeypatch):
    monkeypatch.setattr(services, "publish_door_allowlist", lambda db, door: None)


def setup(db):
    staff = admin.create_door_tag(schemas.DoorTagIn(name="Staff"), db=db, actor="t")
    kitchen = admin.create_door_tag(schemas.DoorTagIn(name="Kitchen"), db=db, actor="t")
    doors = {}
    for name, loc, tags in [("Front", "HS", [staff]), ("Kitchen", "HS", [kitchen]),
                            ("Front", "ES", [staff]), ("Closet", "HS", [])]:
        d = admin.create_door(schemas.DoorCreate(name=name, location=loc), db=db, actor="t")
        admin.set_door_tags(d.id, schemas.DoorTagsIn(tag_ids=[t.id for t in tags]), db=db, actor="t")
        doors[(name, loc)] = d.id
    cp.set_job_code_tags("100", schemas.JobCodeTagsIn(tag_ids=[staff.id]), db=db, actor="t")
    cp.set_job_code_tags("200", schemas.JobCodeTagsIn(tag_ids=[staff.id, kitchen.id]), db=db, actor="t")
    cp.set_location_building("060", schemas.LocationDoorMappingIn(door_location="HS"), db=db, actor="t")
    cp.set_location_building("000", schemas.LocationDoorMappingIn(all_locations=True), db=db, actor="t")
    return staff, kitchen, doors


def person(db, name, loc, jobs):
    p = models.Cardholder(name=name, provisioning_location_codes=loc, provisioning_job_codes=jobs)
    db.add(p)
    db.commit()
    return p


def test_job_tags_at_the_persons_building(db):
    staff, kitchen, doors = setup(db)
    teacher = person(db, "Teacher", "060", "100")
    cook = person(db, "Cook", "060", "100,200")
    office = person(db, "Office", "000", "100")
    nobody = person(db, "Unmapped", "999", "100")
    assert tag_access.doors_for_cardholder(db, teacher) == {doors[("Front", "HS")]}
    assert tag_access.doors_for_cardholder(db, cook) == {doors[("Front", "HS")], doors[("Kitchen", "HS")]}
    assert tag_access.doors_for_cardholder(db, office) == {doors[("Front", "HS")], doors[("Front", "ES")]}
    assert tag_access.doors_for_cardholder(db, nobody) == set()


def test_personal_tag_grant(db):
    staff, kitchen, doors = setup(db)
    coach = person(db, "Coach", "060", "100")
    admin.add_cardholder_tag_grant(coach.id, schemas.CardholderTagGrantIn(tag_id=staff.id, location="ES"), db=db, actor="t")
    assert doors[("Front", "ES")] in tag_access.doors_for_cardholder(db, coach)
    out = admin.get_cardholder(coach.id, db=db)
    assert {d.id for d in out.tag_doors} == {doors[("Front", "HS")], doors[("Front", "ES")]}
    admin.delete_door_tag(staff.id, db=db, actor="t")
    assert db.get(models.Cardholder, coach.id).tag_grants == []


def test_personal_only_ignores_job_tags(db):
    staff, kitchen, doors = setup(db)
    sub = person(db, "Sub", "000", "100")
    assert len(tag_access.doors_for_cardholder(db, sub)) == 2
    admin.add_cardholder_tag_grant(sub.id, schemas.CardholderTagGrantIn(tag_id=staff.id, location="HS"), db=db, actor="t")
    out = admin.set_tags_personal_only(sub.id, schemas.TagsPersonalOnlyIn(personal_only=True), db=db, actor="t")
    assert out.tags_personal_only is True
    assert {d.id for d in out.tag_doors} == {doors[("Front", "HS")]}


def test_tags_decide_the_allowlist(db):
    staff, kitchen, doors = setup(db)
    teacher = person(db, "Teacher", "060", "100")
    db.add(models.Credential(cardholder_id=teacher.id, type="badge", value="12-100"))
    sub = person(db, "Sub", "000", "100")
    db.add(models.Credential(cardholder_id=sub.id, type="badge", value="12-200"))
    db.commit()
    front = db.get(models.Door, doors[("Front", "HS")])
    see = db.get(models.Door, doors[("Front", "ES")])
    kitchen_door = db.get(models.Door, doors[("Kitchen", "HS")])
    assert services.compute_allowlist(db, front) == ["12-100", "12-200"]
    assert services.compute_allowlist(db, see) == ["12-200"]
    assert services.compute_allowlist(db, kitchen_door) == []
    # personal-only: the sub keeps just a Staff tag at ES
    admin.add_cardholder_tag_grant(sub.id, schemas.CardholderTagGrantIn(tag_id=staff.id, location="ES"), db=db, actor="t")
    admin.set_tags_personal_only(sub.id, schemas.TagsPersonalOnlyIn(personal_only=True), db=db, actor="t")
    assert services.compute_allowlist(db, front) == ["12-100"]
    assert services.compute_allowlist(db, see) == ["12-200"]
    # inactive and lost don't open
    db.get(models.Cardholder, teacher.id).active = False
    db.commit()
    assert services.compute_allowlist(db, front) == []


def test_groups_set_time(db):
    staff, kitchen, doors = setup(db)
    teacher = person(db, "Teacher", "060", "100")
    db.add(models.Credential(cardholder_id=teacher.id, type="badge", value="12-100"))
    db.commit()
    front = db.get(models.Door, doors[("Front", "HS")])
    assert services.compute_allowlist(db, front) == ["12-100"]  # no group: no time limit
    closed = admin.create_group(schemas.GroupCreate(name="Never"), db=db, actor="t")
    db.get(models.Group, closed.id).schedule = "0" * 672
    db.get(models.Group, closed.id).cardholders.append(db.get(models.Cardholder, teacher.id))
    db.commit()
    assert services.compute_allowlist(db, front) == []  # only group is closed
    always = admin.create_group(schemas.GroupCreate(name="All Day Everyday"), db=db, actor="t")
    db.get(models.Group, always.id).cardholders.append(db.get(models.Cardholder, teacher.id))
    db.commit()
    assert services.compute_allowlist(db, front) == ["12-100"]  # any open group is enough


def _never(db, name="Never"):
    g = admin.create_group(schemas.GroupCreate(name=name), db=db, actor="t")
    db.get(models.Group, g.id).schedule = "0" * 672
    db.commit()
    return g


def test_a_job_time_group_limits_only_that_jobs_doors(db):
    staff, kitchen, doors = setup(db)
    cp.set_job_code_tags("300", schemas.JobCodeTagsIn(tag_ids=[kitchen.id]), db=db, actor="t")
    never = _never(db)
    cp.set_job_code_time_group("300", schemas.JobCodeTimeGroupIn(group_id=never.id), db=db, actor="t")
    # Teacher (100: Staff, no hours) who also works in the kitchen (300: Kitchen, closed hours).
    both = person(db, "Both", "060", "100,300")
    db.add(models.Credential(cardholder_id=both.id, type="badge", value="1-1"))
    db.commit()
    front = db.get(models.Door, doors[("Front", "HS")])
    kitchen_door = db.get(models.Door, doors[("Kitchen", "HS")])
    assert services.compute_allowlist(db, front) == ["1-1"]  # the teacher job has no hours
    assert services.compute_allowlist(db, kitchen_door) == []  # the kitchen job's hours are closed
    # The page lists both doors, the kitchen with its hours.
    out = admin.get_cardholder(both.id, db=db)
    assert {d.id for d in out.tag_doors} == {front.id, kitchen_door.id}
    assert out.tag_door_hours == {kitchen_door.id: ["Never"]}
    # A second way in to the same door with no hours keeps it open.
    cp.set_job_code_tags("100", schemas.JobCodeTagsIn(tag_ids=[staff.id, kitchen.id]), db=db, actor="t")
    assert services.compute_allowlist(db, kitchen_door) == ["1-1"]
    assert admin.get_cardholder(both.id, db=db).tag_door_hours == {}


def test_a_personal_tag_isnt_limited_by_job_hours(db):
    staff, kitchen, doors = setup(db)
    never = _never(db)
    cp.set_job_code_time_group("100", schemas.JobCodeTimeGroupIn(group_id=never.id), db=db, actor="t")
    sub = person(db, "Sub", "060", "100")
    db.add(models.Credential(cardholder_id=sub.id, type="badge", value="1-2"))
    db.commit()
    front = db.get(models.Door, doors[("Front", "HS")])
    assert services.compute_allowlist(db, front) == []
    admin.add_cardholder_tag_grant(sub.id, schemas.CardholderTagGrantIn(tag_id=staff.id, location="HS"), db=db, actor="t")
    assert services.compute_allowlist(db, front) == ["1-2"]


def test_job_hours_add_to_the_persons_own_groups(db):
    staff, kitchen, doors = setup(db)
    always = admin.create_group(schemas.GroupCreate(name="Always"), db=db, actor="t")
    cp.set_job_code_time_group("100", schemas.JobCodeTimeGroupIn(group_id=always.id), db=db, actor="t")
    sub = person(db, "Sub", "060", "100")
    db.add(models.Credential(cardholder_id=sub.id, type="badge", value="1-3"))
    db.commit()
    front = db.get(models.Door, doors[("Front", "HS")])
    assert services.compute_allowlist(db, front) == ["1-3"]
    never = _never(db)  # the person's own closed group still narrows
    db.get(models.Group, never.id).cardholders.append(db.get(models.Cardholder, sub.id))
    db.commit()
    assert services.compute_allowlist(db, front) == []


def test_set_list_and_clear_a_job_time_group(db):
    setup(db)
    never = _never(db)
    out = cp.set_job_code_time_group("100", schemas.JobCodeTimeGroupIn(group_id=never.id), db=db, actor="t")
    assert out.group_id == never.id and out.tag_ids
    assert {r.job_code: r.group_id for r in cp.list_job_titles(db=db)}["100"] == never.id
    with pytest.raises(HTTPException) as err:  # in use: deleting it would open those doors at any time
        admin.delete_group(never.id, db=db, actor="t")
    assert err.value.status_code == 409
    cp.set_job_code_time_group("100", schemas.JobCodeTimeGroupIn(group_id=None), db=db, actor="t")
    assert {r.job_code: r.group_id for r in cp.list_job_titles(db=db)}["100"] is None
    admin.delete_group(never.id, db=db, actor="t")
    with pytest.raises(HTTPException):
        cp.set_job_code_time_group("100", schemas.JobCodeTimeGroupIn(group_id=999), db=db, actor="t")
