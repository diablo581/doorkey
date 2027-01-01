import datetime
import random

import pytest
from pydantic import ValidationError
from sqlalchemy import event

from app import history, models, schemas, services, tag_access
from app.clock import utcnow
from app.database import engine


def _random_district(db, rng):
    tags = [models.DoorTag(name=f"t{i}") for i in range(5)]
    places = ["A", "B", None]
    doors = [models.Door(name=f"d{i}", slug=f"d{i}", location=rng.choice(places), tags=rng.sample(tags, rng.randint(0, 3)))
             for i in range(8)]
    db.add_all(tags + doors)
    db.flush()
    db.add_all([
        models.LocationDoorMapping(location_code="1", door_location="A"),
        models.LocationDoorMapping(location_code="2", door_location="B"),
        models.LocationDoorMapping(location_code="9", all_locations=True),
        models.LocationDoorMapping(location_code="5"),
    ])
    for code in "xyz":
        for tag in rng.sample(tags, 2):
            db.execute(models.job_code_door_tags.insert().values(job_code=code, tag_id=tag.id))
    people = []
    for i in range(40):
        p = models.Cardholder(
            name=f"p{i}", active=rng.random() > 0.15, tags_personal_only=rng.random() < 0.2,
            provisioning_location_codes=",".join(rng.sample(["1", "2", "9", "5", "7"], rng.randint(0, 2))) or None,
            provisioning_job_codes=",".join(rng.sample("xyzw", rng.randint(0, 2))) or None,
        )
        p.tag_grants = [models.CardholderTagGrant(tag=t, location=rng.choice(places))
                        for t in rng.sample(tags, rng.choice([0, 0, 1, 2]))]
        people.append(p)
    db.add_all(people)
    db.commit()
    return doors, people


@pytest.mark.parametrize("seed", range(12))
def test_both_forms_of_the_tag_rule_agree(db, seed):
    doors, people = _random_district(db, random.Random(seed))
    by_door = tag_access.cardholder_ids_by_door(db, doors)
    by_person = {p.id: tag_access.doors_for_cardholder(db, p) for p in people}
    assert by_door == {d.id: {pid for pid, opens in by_person.items() if d.id in opens} for d in doors}


def test_every_list_takes_the_same_few_queries(db, make):
    for i in range(30):
        door = make.door(f"d{i}")
        make.cardholder(f"p{i}", doors=[door], credentials=[f"1-{i}"])
    db.commit()
    doors = db.query(models.Door).all()
    count = []
    event.listen(engine, "before_cursor_execute", lambda *a: count.append(1))
    lists = services.compute_allowlists(db, doors)
    assert len(count) < 12
    assert lists == {d.id: [f"1-{d.slug[1:]}"] for d in doors}


def _controller_event(db, door, kind, days):
    db.add(models.ControllerEvent(door_id=door.id, event_type=kind, occurred_at=utcnow() - datetime.timedelta(days=days)))
    db.flush()


def test_prune_deletes_old_rows_but_keeps_each_doors_last_state(db, make):
    door = make.door()
    for days in (400, 10):
        when = utcnow() - datetime.timedelta(days=days)
        db.add(models.AccessEvent(door_id=door.id, card_number="1-1", granted=True, device_event_id=str(days),
                                  occurred_at=when, received_at=when))
        db.add(models.AuditLogEntry(actor="a", action=str(days), created_at=when))
    _controller_event(db, door, "offline", 400)
    _controller_event(db, door, "online", 399)
    _controller_event(db, door, "online", 300)
    db.commit()
    assert history.prune(db, 0) == 0
    assert history.prune(db, 180) == 3
    assert [e.device_event_id for e in db.query(models.AccessEvent)] == ["10"]
    assert [e.action for e in db.query(models.AuditLogEntry)] == ["10"]
    assert sorted(e.event_type for e in db.query(models.ControllerEvent)) == ["offline", "online"]
    assert history.usage(db)["tables"][0]["rows"] == 1


def test_history_setting_refuses_a_very_short_time():
    assert schemas.HistoryIn(days=0).days == 0 and schemas.HistoryIn(days=30).days == 30
    for days in (-1, 1, 29, 5000):
        with pytest.raises(ValidationError):
            schemas.HistoryIn(days=days)


def test_door_details_keep_the_slug_and_refuse_a_twin(db, make, monkeypatch):
    from fastapi import HTTPException

    from app.routers import admin

    a, b = make.door("a", name="Front", location="X"), make.door("b", name="Back", location="X")
    db.commit()
    sent = []
    monkeypatch.setattr(services, "_publish_list", lambda d, cards: sent.append(d.slug))
    out = admin.set_door_details(a.id, schemas.DoorDetailsIn(name=" Main ", unlock_seconds=9), db=db, actor="t")
    assert (out.name, out.unlock_seconds, out.slug, sent) == ("Main", 9, "a", ["a"])
    admin.set_door_details(a.id, schemas.DoorDetailsIn(name="Main", unlock_seconds=9), db=db, actor="t")
    assert sent == ["a"]  # nothing changed
    with pytest.raises(HTTPException):
        admin.set_door_details(b.id, schemas.DoorDetailsIn(name="Main", unlock_seconds=7), db=db, actor="t")
    for bad in ({"name": "  ", "unlock_seconds": 7}, {"name": "x", "unlock_seconds": 0}):
        with pytest.raises(ValidationError):
            schemas.DoorDetailsIn(**bad)
