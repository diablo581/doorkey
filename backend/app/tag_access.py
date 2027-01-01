"""Door access from tags.

A person can open a door when the door carries a tag that the person has at
the door's building:

* job tags: every tag ticked for any of their job codes
  (models.job_code_door_tags), at every building their feed location codes map
  to (models.LocationDoorMapping; all_locations = everywhere);
* personal tags: models.CardholderTagGrant (a tag at one building, or at every
  building when location is NULL).

Cardholder.tags_personal_only drops the job tags for that person, and so does
Cardholder.feed_managed being false: nothing keeps their job codes current.

Each way in to a door carries a time key: the id of the group whose hours it
is limited to, or None for no limit. A job with a time group
(models.JobCodeTimeGroup) gives its doors that group's id; personal tags and
jobs without one give None. A door is open to someone when any of their ways
in is open now, so a second job or a personal tag can't be narrowed by
another job's hours. services.compute_allowlists() applies the keys, on top
of the person's own groups and schedule.

services.compute_allowlists() uses cardholder_times_by_door(); _door_times_for()
is the per-person form for the cardholder page. The two must agree. Ignores
credentials.
"""

from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models

ALL = object()  # "every building"


def _codes(value):
    return [c for c in (value or "").split(",") if c]


def _context(db: Session):
    buildings = {}
    for m in db.query(models.LocationDoorMapping):
        if m.all_locations:
            buildings[m.location_code] = ALL
        elif m.door_location:
            buildings[m.location_code] = m.door_location
    job_tags: dict[str, set[int]] = {}
    for code, tag_id in db.execute(
        select(models.job_code_door_tags.c.job_code, models.job_code_door_tags.c.tag_id)
    ):
        job_tags.setdefault(code, set()).add(tag_id)
    job_groups = _job_groups(db)
    doors = db.query(models.Door).all()
    return buildings, job_tags, job_groups, doors


def _job_groups(db: Session) -> dict[str, int]:
    return dict(db.query(models.JobCodeTimeGroup.job_code, models.JobCodeTimeGroup.group_id).all())


def _door_times_for(cardholder, buildings, job_tags, job_groups, doors) -> dict[int, set]:
    """Door id -> this person's time keys there (see the module docstring)."""
    places = set()
    everywhere = False
    for code in _codes(cardholder.provisioning_location_codes):
        b = buildings.get(code)
        if b is ALL:
            everywhere = True
        elif b:
            places.add(b)
    tag_keys: dict[int, set] = {}  # job tag -> time keys
    if not cardholder.tags_personal_only and getattr(cardholder, "feed_managed", True):
        for code in _codes(cardholder.provisioning_job_codes):
            for tag_id in job_tags.get(code, ()):
                tag_keys.setdefault(tag_id, set()).add(job_groups.get(code))
    out: dict[int, set] = {}
    for door in doors:
        door_tags = {t.id for t in door.tags}
        if not door_tags:
            continue
        keys = set()
        if everywhere or door.location in places:
            for tag_id in door_tags & set(tag_keys):
                keys |= tag_keys[tag_id]
        for g in cardholder.tag_grants:
            if g.tag_id in door_tags and (g.location is None or g.location == door.location):
                keys.add(None)
                break
        if keys:
            out[door.id] = keys
    return out


def _door_ids_for(cardholder, buildings, job_tags, job_groups, doors) -> set[int]:
    return set(_door_times_for(cardholder, buildings, job_tags, job_groups, doors))


def cardholder_ids_by_door(db: Session, doors) -> dict[int, set[int]]:
    """Door id -> active cardholders whose tags open it, at some time."""
    return {door_id: set(people) for door_id, people in cardholder_times_by_door(db, doors).items()}


def cardholder_times_by_door(db: Session, doors) -> dict[int, dict[int, set]]:
    """Door id -> {active cardholder whose tags open it: their time keys there}:
    _door_times_for the other way round, in six queries however many doors,
    for services.compute_allowlists."""
    door_tags: dict[int, set[int]] = {}
    for door_id, tag_id in db.execute(select(models.door_tag_links.c.door_id, models.door_tag_links.c.tag_id)):
        door_tags.setdefault(door_id, set()).add(tag_id)
    buildings, everywhere = {}, set()
    for m in db.query(models.LocationDoorMapping):
        if m.all_locations:
            everywhere.add(m.location_code)
        elif m.door_location:
            buildings[m.location_code] = m.door_location
    tag_jobs: dict[str, set[int]] = {}
    for code, tag_id in db.execute(select(models.job_code_door_tags.c.job_code, models.job_code_door_tags.c.tag_id)):
        tag_jobs.setdefault(code, set()).add(tag_id)
    job_groups = _job_groups(db)

    # (tag, building) -> {person: time keys}; building None = every building
    holders: dict[tuple, dict[int, set]] = {}

    def hold(tag_id, place, cid, key):
        holders.setdefault((tag_id, place), {}).setdefault(cid, set()).add(key)

    for cid, locs, job_codes, personal_only, feed_managed in db.query(
        models.Cardholder.id, models.Cardholder.provisioning_location_codes,
        models.Cardholder.provisioning_job_codes, models.Cardholder.tags_personal_only,
        models.Cardholder.feed_managed,
    ).filter(models.Cardholder.active.is_(True)):
        if personal_only or not feed_managed:
            continue
        codes = set(_codes(locs))
        places = {None} if codes & everywhere else {buildings[c] for c in codes if c in buildings}
        for code in _codes(job_codes):
            for tag_id in tag_jobs.get(code, ()):
                for place in places:
                    hold(tag_id, place, cid, job_groups.get(code))
    for cid, tag_id, location in (
        db.query(models.CardholderTagGrant.cardholder_id, models.CardholderTagGrant.tag_id,
                 models.CardholderTagGrant.location)
        .join(models.Cardholder, models.Cardholder.id == models.CardholderTagGrant.cardholder_id)
        .filter(models.Cardholder.active.is_(True))
    ):
        hold(tag_id, location, cid, None)
    out: dict[int, dict[int, set]] = {}
    for door in doors:
        people: dict[int, set] = {}
        for tag_id in door_tags.get(door.id, ()):
            for place in {door.location, None}:
                for cid, keys in holders.get((tag_id, place), {}).items():
                    people.setdefault(cid, set()).update(keys)
        out[door.id] = people
    return out


def door_ids_for_codes(db: Session, location_codes, job_codes) -> set[int]:
    """What someone with only these feed codes, and nothing personal, opens."""
    person = SimpleNamespace(
        provisioning_location_codes=location_codes, provisioning_job_codes=job_codes,
        tags_personal_only=False, tag_grants=[],
    )
    return _door_ids_for(person, *_context(db))


def doors_for_cardholder(db: Session, cardholder) -> set[int]:
    return set(door_times_for_cardholder(db, cardholder))


def door_times_for_cardholder(db: Session, cardholder) -> dict[int, set]:
    """Door id -> time keys, for the cardholder page."""
    if not cardholder.active:
        return {}  # an inactive person opens nothing, whatever their tags
    return _door_times_for(cardholder, *_context(db))
