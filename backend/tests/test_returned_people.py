"""Someone turned off here who is active in the feed, approvals of something
that changed, and the overdue-backup check."""

import datetime

import pytest
from fastapi import HTTPException

from app import backup_status, models, schemas, services
from app.clock import utcnow
from app.routers import admin
from app.routers import cardholder_provisioning as cp


@pytest.fixture()
def feed(db, monkeypatch):
    db.add(models.CardholderProvisioningSettings(id=1, server_url="https://feed", consumer_key="k", consumer_secret="s"))
    records = [{"idautoID": "p1", "givenName": "Pat", "sn": "Doe", "idautoPersonLocCodes": "020",
                "idautoPersonJobCode": "20"}]
    monkeypatch.setattr(cp, "_call_feed", lambda settings, since: records)
    for code, place in (("010", "HS"), ("020", "MS")):
        db.add(models.LocationDoorMapping(location_code=code, door_location=place))
    db.commit()
    return records


@pytest.fixture()
def old(db, make, feed):
    """Was job 10 at HS with extras; the feed now says job 20 at MS."""
    tag, special = models.DoorTag(name="Staff"), models.DoorTag(name="Special")
    db.add_all([tag, special])
    db.flush()
    for code in ("10", "20"):
        db.execute(models.job_code_door_tags.insert().values(job_code=code, tag_id=tag.id))
    for slug, place, t in (("hs", "HS", tag), ("ms", "MS", tag), ("vault", "MS", special)):
        make.door(slug, location=place).tags = [t]
    c = make.cardholder(name="Pat Doe", active=False, idauto_id="p1",
                        provisioning_location_codes="010", provisioning_job_codes="10")
    c.tag_grants.append(models.CardholderTagGrant(tag=special, location=None))
    c.tags_personal_only = True
    c.schedule = "1" * 672
    c.groups = [make.group("Old")]
    make.credential(c, "12-1", expires_at=datetime.date(2020, 1, 1))
    make.credential(c, "99-1", type="pin")
    make.credential(c, "12-2")
    db.commit()
    return c


def check(db):
    result = cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    return result, db.query(models.ProvisioningPending).one_or_none()


def approve(db, item, **kw):
    return cp.approve_pending(item.id, schemas.ProvisioningApproveIn(**kw), db=db, actor="t")


def opens(db, value):
    return {d.slug for d in db.query(models.Door) if value in services.compute_allowlist(db, d)}


def test_reactivating_gives_only_the_new_access(db, old):
    result, item = check(db)
    assert item.kind == "returned" and len(result.returned_names) == 1
    shown = cp._pending_out(item, db)
    assert shown.opens_doors == ["MS: Ms"] and shown.existing_card_number == "12-1"
    assert len(shown.old_access) == 4
    approve(db, item, revision=shown.revision, card_number="12-1")
    db.refresh(old)
    assert old.active and not old.groups and not old.tag_grants and old.schedule is None
    assert {c.value: c.expires_at for c in old.credentials} == {"12-1": None, "99-1": None}
    assert opens(db, "12-1") == {"ms"}
    assert check(db)[1] is None


@pytest.mark.parametrize("card,left", [("", set()), ("12-7", {"12-7", "99-7"})])
def test_reactivating_with_another_card_or_none_drops_the_old_ones(db, old, card, left):
    approve(db, check(db)[1], card_number=card)
    db.refresh(old)
    assert {c.value for c in old.credentials} == left


def test_a_lost_badge_is_not_offered_again(db, old):
    for c in old.credentials:
        c.is_lost = c.type == "badge"
    db.commit()
    assert cp._pending_out(check(db)[1], db).existing_card_number is None


def test_no_job_in_the_feed_means_no_old_job_kept(db, old, feed):
    del feed[0]["idautoPersonJobCode"]
    item = check(db)[1]
    assert "Jobs: 10 → (none)" in item.detail and cp._pending_out(item, db).opens_doors == []
    approve(db, item, card_number="12-1")
    assert opens(db, "12-1") == set()


def test_announced_once_and_dismissal_lasts_until_they_leave_and_return(db, old, feed):
    item = check(db)[1]
    assert not check(db)[0].returned_names
    cp.dismiss_pending(item.id, db=db, actor="t")
    assert check(db)[1] is None
    feed[0]["idautoPersonSourceStatus"] = "I"
    assert check(db)[1] is None
    del feed[0]["idautoPersonSourceStatus"]
    assert check(db)[1].kind == "returned"


def test_a_dismissed_return_comes_back_with_another_building(db, old, feed):
    cp.dismiss_pending(check(db)[1].id, db=db, actor="t")
    feed[0]["idautoPersonLocCodes"] = "010"
    assert check(db)[1].kind == "returned"


def test_the_plain_activate_button_cannot_bring_old_access_back(db, old):
    item = check(db)[1]
    with pytest.raises(HTTPException) as err:
        admin.set_cardholder_active(old.id, schemas.CardholderActiveIn(active=True), db=db, actor="t")
    assert err.value.status_code == 409
    cp.dismiss_pending(item.id, db=db, actor="t")
    admin.set_cardholder_active(old.id, schemas.CardholderActiveIn(active=True), db=db, actor="t")
    assert old.active


def test_an_approval_of_something_that_changed_is_refused(db, old, feed):
    revision = cp._pending_out(check(db)[1], db).revision
    feed[0]["idautoPersonLocCodes"] = "010"
    item = check(db)[1]
    with pytest.raises(HTTPException) as err:
        approve(db, item, revision=revision)
    assert err.value.status_code == 409 and not old.active
    approve(db, item, revision=cp._pending_out(item, db).revision)
    assert old.active


@pytest.mark.parametrize("typed,saved", [("01-04821", "1-4821"), (" 04821 ", "4821"), ("0", "0"), ("12x", None), ("", None)])
def test_leading_zeros_are_dropped(typed, saved):
    assert services.clean_credential_value(typed) == saved


def test_the_same_number_with_two_facility_codes_is_two_cards(db, make):
    for name, value in (("A", "01-12345"), ("B", "02-12345")):
        person = make.cardholder(name=name, active=True)
        db.commit()
        admin.add_credential(person.id, schemas.CredentialCreate(value=value), db=db, actor="t")


def test_backup_is_overdue_a_day_after_it_was_due(tmp_path, monkeypatch):
    f = tmp_path / "last-backup"
    monkeypatch.setattr(backup_status, "STATUS_FILE", str(f))
    assert backup_status.last_backup() is None and backup_status.is_overdue(None)
    f.write_text("1797199378\n")
    last = backup_status.last_backup()
    assert last == datetime.datetime(2026, 12, 13, 22, 2, 58)
    assert not backup_status.is_overdue(utcnow() - datetime.timedelta(days=7, hours=20))
    assert backup_status.is_overdue(utcnow() - datetime.timedelta(days=8, hours=1))
