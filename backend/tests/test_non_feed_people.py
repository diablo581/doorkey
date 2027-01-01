"""People the feed doesn't manage: contractors, emergency services and others.
Type and end date on create, "Stop managing from feed", the relink offer,
the lockdown override list, and renewals (Updates tab, emails, extend)."""

import datetime

import pytest
from fastapi import HTTPException

from app import models, notifications, schemas, services, tag_access
from app.routers import admin
from app.routers import cardholder_provisioning as cp


def today(db):
    return datetime.datetime.now(services.get_timezone(db)).date()


@pytest.fixture()
def feed(db, monkeypatch):
    db.add(models.CardholderProvisioningSettings(id=1, server_url="https://feed", consumer_key="k", consumer_secret="s"))
    db.flush()
    state = {"records": []}
    monkeypatch.setattr(cp, "_call_feed", lambda settings, since: state["records"])
    return state


def record(idauto_id, given="Pat", sn="Doe", codes="0042", job_code="7241", status=None):
    r = {"idautoID": idauto_id, "givenName": given, "sn": sn, "idautoPersonLocCodes": codes,
         "idautoPersonJobCode": job_code}
    if status:
        r["idautoPersonSourceStatus"] = status
    return r


def pending(db):
    return {p.idauto_id: p for p in db.query(models.ProvisioningPending).all()}


class TestCreate:
    def test_a_type_is_required(self, db):
        with pytest.raises(HTTPException) as e:
            admin.create_cardholder(schemas.CardholderCreate(name="Bob"), db=db, actor="t")
        assert e.value.status_code == 400

    def test_a_contractor_needs_an_end_date_that_has_not_passed(self, db):
        with pytest.raises(HTTPException):
            admin.create_cardholder(schemas.CardholderCreate(name="Bob", holder_type="contractor"), db=db, actor="t")
        with pytest.raises(HTTPException):
            admin.create_cardholder(schemas.CardholderCreate(
                name="Bob", holder_type="contractor", access_until=today(db) - datetime.timedelta(days=1)),
                db=db, actor="t")
        bob = admin.create_cardholder(schemas.CardholderCreate(
            name="Bob", holder_type="contractor", access_until=today(db), sponsor=" HVAC "), db=db, actor="t")
        assert (bob.holder_type, bob.sponsor, bob.access_until, bob.review_by) == ("contractor", "HVAC", today(db), None)

    def test_other_may_have_an_end_date_but_needs_none(self, db):
        a = admin.create_cardholder(schemas.CardholderCreate(name="Board member", holder_type="other"), db=db, actor="t")
        assert a.access_until is None
        b = admin.create_cardholder(schemas.CardholderCreate(
            name="Volunteer", holder_type="other", access_until=today(db), review_by=today(db)), db=db, actor="t")
        assert (b.access_until, b.review_by) == (today(db), None)
        with pytest.raises(HTTPException):
            admin.create_cardholder(schemas.CardholderCreate(
                name="Late", holder_type="other", access_until=today(db) - datetime.timedelta(days=1)), db=db, actor="t")

    def test_emergency_services_get_a_review_date_and_never_an_end_date(self, db):
        ems = admin.create_cardholder(schemas.CardholderCreate(
            name="EMS Knox box", holder_type="emergency", access_until=today(db)), db=db, actor="t")
        assert ems.access_until is None
        assert ems.review_by == today(db) + datetime.timedelta(days=admin.EMERGENCY_REVIEW_DAYS)


class TestAllowlist:
    def test_access_until_stops_every_credential_after_that_day(self, db, make):
        door = make.door()
        make.cardholder("Bob", doors=[door], credentials=["5000", "99-5000"], access_until=today(db))
        make.cardholder("Old", doors=[door], credentials=["6000"],
                        access_until=today(db) - datetime.timedelta(days=1))
        assert services.compute_allowlist(db, door) == ["5000", "99-5000"]

    def test_lockdown_override_is_only_active_emergency_people_on_the_list(self, db, make):
        door = make.door()
        other = make.door("back")
        make.cardholder("EMS", doors=[door], credentials=["1-100"], holder_type="emergency")
        make.cardholder("EMS off", doors=[door], credentials=["1-101"], holder_type="emergency", active=False)
        make.cardholder("EMS elsewhere", doors=[other], credentials=["1-102"], holder_type="emergency")
        make.cardholder("Bob", doors=[door], credentials=["1-103"], holder_type="contractor")
        # A feed-managed person can't carry the type into a lockdown.
        make.cardholder("Feed", doors=[door], credentials=["1-104"], holder_type="emergency", idauto_id="f1")
        card_numbers = services.compute_allowlist(db, door)
        assert services.compute_lockdown_override(db, card_numbers) == ["1-100"]


class TestStopFeed:
    def test_stops_job_tags_and_clears_waiting_items(self, db, make):
        door = make.door(location="HS")
        door.tags = [models.DoorTag(name="Staff")]
        db.add(models.LocationDoorMapping(location_code="0042", door_location="HS"))
        db.flush()
        db.execute(models.job_code_door_tags.insert().values(job_code="7241", tag_id=door.tags[0].id))
        cole = make.cardholder("Cole", credentials=["2214"], idauto_id="c1",
                               provisioning_location_codes="0042", provisioning_job_codes="7241")
        db.add(models.ProvisioningPending(idauto_id="c1", kind="inactive", cardholder_id=cole.id))
        db.commit()
        assert services.compute_allowlist(db, door) == ["2214"]

        admin.stop_feed_management(cole.id, schemas.HolderInfoIn(
            holder_type="contractor", access_until=today(db) + datetime.timedelta(days=30)), db=db, actor="t")
        assert not cole.feed_managed and not cole.managed_by_feed
        assert pending(db) == {}
        assert services.compute_allowlist(db, door) == []  # job tags no longer count
        assert tag_access.doors_for_cardholder(db, cole) == set()

    def test_holder_info_refused_while_the_feed_manages_them(self, db, make):
        pat = make.cardholder("Pat", idauto_id="p1")
        with pytest.raises(HTTPException) as e:
            admin.set_holder_info(pat.id, schemas.HolderInfoIn(holder_type="other"), db=db, actor="t")
        assert e.value.status_code == 400


class TestFeedCheck:
    def test_nothing_raised_for_someone_taken_over_who_is_inactive_or_gone(self, db, feed, make):
        make.cardholder("Cole", idauto_id="c1", feed_managed=False, holder_type="contractor")
        make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="0042", provisioning_job_codes="7241")
        feed["records"] = [record("c1", status="I"), record("p1")]
        cp.run_check(db)
        assert pending(db) == {}
        # A full resync where Cole is missing entirely: not flagged as gone.
        feed["records"] = [record("p1")]
        result = cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
        assert result.inactive_count == 0 and pending(db) == {}

    def test_back_in_the_feed_is_a_relink_offer_announced_once(self, db, feed, make):
        make.cardholder("Jordan Vale", idauto_id="c1", feed_managed=False, holder_type="contractor",
                        provisioning_location_codes="0042", provisioning_job_codes="7241")
        feed["records"] = [record("c1", given="Jordan", sn="Vale", codes="0007")]
        first = cp.run_check(db)
        row = pending(db)["c1"]
        assert row.kind == "relink" and "Locations" in row.detail
        assert len(first.returned_names) == 1
        assert cp.run_check(db).returned_names == []  # still waiting: not announced again

    def test_a_dismissed_relink_stays_hidden_until_they_leave_the_feed(self, db, feed, make):
        make.cardholder("Cole", idauto_id="c1", feed_managed=False, holder_type="other")
        make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="0042", provisioning_job_codes="7241")
        feed["records"] = [record("c1"), record("p1")]
        cp.run_check(db)
        cp.dismiss_pending(pending(db)["c1"].id, db=db, actor="t")
        cp.run_check(db)
        assert "c1" not in pending(db)
        feed["records"] = [record("p1")]  # gone from a full resync
        cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
        feed["records"] = [record("c1"), record("p1")]
        cp.run_check(db)
        assert pending(db)["c1"].kind == "relink"

    def test_only_an_admin_can_approve_a_relink_and_it_clears_the_status(self, db, feed, make):
        cole = make.cardholder("Cole", idauto_id="c1", feed_managed=False, holder_type="emergency",
                               review_by=today(db), sponsor="x")
        feed["records"] = [record("c1", given="Jordan", sn="Vale", codes="0007", job_code="9000")]
        cp.run_check(db)
        item = pending(db)["c1"]
        with pytest.raises(HTTPException) as e:
            cp.approve_pending(item.id, schemas.ProvisioningApproveIn(), db=db, actor="t", role="approver")
        assert e.value.status_code == 403
        cp.approve_pending(item.id, schemas.ProvisioningApproveIn(), db=db, actor="t", role="admin")
        db.refresh(cole)
        assert cole.feed_managed and cole.holder_type is None and cole.review_by is None and cole.sponsor is None
        assert (cole.name, cole.provisioning_location_codes, cole.provisioning_job_codes) == (
            "Jordan Vale", "0007", "9000")


def at(db, hour, days=0):
    """A local time today (plus days) at hour."""
    d = today(db) + datetime.timedelta(days=days)
    return datetime.datetime.combine(d, datetime.time(hour), services.get_timezone(db))


class TestRenewals:
    def test_lists_who_is_within_a_month(self, db, make):
        t = today(db)
        d = datetime.timedelta
        make.cardholder("Ending", holder_type="contractor", access_until=t + d(days=3), sponsor="HVAC")
        make.cardholder("Month", holder_type="contractor", access_until=t + d(days=30))
        make.cardholder("Later", holder_type="contractor", access_until=t + d(days=31))
        make.cardholder("Ended", holder_type="contractor", access_until=t - d(days=5))
        make.cardholder("Long gone", holder_type="contractor", access_until=t - d(days=31))
        make.cardholder("EMS due", holder_type="emergency", review_by=t + d(days=10))
        make.cardholder("EMS fine", holder_type="emergency", review_by=t + d(days=200))
        make.cardholder("Volunteer", holder_type="other", access_until=t + d(days=2))
        make.cardholder("Board", holder_type="other")
        make.cardholder("Unknown")
        make.cardholder("Feed person", idauto_id="p1", access_until=t)
        make.cardholder("Gone", holder_type="contractor", access_until=t + d(days=1), active=False)
        db.commit()
        got = [(r.name, r.days_left, r.what) for r in services.renewals(db, t)]
        assert got == [("Ended", -5, "access ends"), ("Volunteer", 2, "access ends"), ("Ending", 3, "access ends"),
                       ("EMS due", 10, "review due"), ("Month", 30, "access ends"), ("Unknown", None, "no type")]

    def test_one_notice_then_one_urgent_email_per_date(self, db, make):
        c = make.cardholder("Pat", holder_type="contractor", access_until=today(db) + datetime.timedelta(days=20))
        db.commit()
        assert services.renewal_tick(db, at(db, 6)) == ([], [])  # too early in the day
        notice, urgent = services.renewal_tick(db, at(db, 8))
        assert len(notice) == 1 and "Pat" in notice[0] and urgent == []
        assert services.renewal_tick(db, at(db, 9)) == ([], [])  # once only
        assert services.renewal_tick(db, at(db, 9, days=12)) == ([], [])  # 8 days left: not urgent yet
        notice, urgent = services.renewal_tick(db, at(db, 9, days=13))
        assert notice == [] and len(urgent) == 1
        assert services.renewal_tick(db, at(db, 10, days=14)) == ([], [])
        # Extended: the new date gets its own emails when it comes round.
        c.access_until = today(db) + datetime.timedelta(days=400)
        db.commit()
        assert services.renewal_tick(db, at(db, 9, days=14)) == ([], [])
        notice, _ = services.renewal_tick(db, at(db, 9, days=380))
        assert len(notice) == 1

    def test_inside_the_week_already_gets_only_the_urgent_one(self, db, make):
        make.cardholder("Pat", holder_type="emergency", review_by=today(db) + datetime.timedelta(days=4))
        db.commit()
        notice, urgent = services.renewal_tick(db, at(db, 8))
        assert notice == [] and len(urgent) == 1
        assert services.renewal_tick(db, at(db, 8, days=1)) == ([], [])

    def test_loop_sends_urgent_with_urgent_subject(self, db, make, monkeypatch):
        make.cardholder("Pat", holder_type="contractor", access_until=today(db) + datetime.timedelta(days=2))
        db.commit()
        queued = []
        monkeypatch.setattr(notifications, "notify", lambda key, subject, lines, **kw: queued.append((key, subject)))
        monkeypatch.setattr(services, "SessionLocal", lambda: db)
        monkeypatch.setattr(db, "close", lambda: None)
        monkeypatch.setattr(services, "RENEWAL_EMAIL_FROM_HOUR", 0)
        monkeypatch.setattr(services, "RENEWAL_EMAIL_UNTIL_HOUR", 24)
        services._renewal_loop_tick()
        services._renewal_loop_tick()
        assert len(queued) == 1 and queued[0][0] == "access_review_urgent" and "URGENT" in queued[0][1]

    def test_extend_moves_the_date_a_year_and_off_the_list(self, db, make):
        t = today(db)
        c = make.cardholder("Pat", holder_type="contractor", access_until=t + datetime.timedelta(days=10))
        e = make.cardholder("EMS", holder_type="emergency", review_by=t - datetime.timedelta(days=3))
        db.commit()
        out = admin.extend_access(c.id, db=db, actor="approver")
        assert c.access_until == t + datetime.timedelta(days=375) and out.days_left == 375
        admin.extend_access(e.id, db=db, actor="approver")
        assert e.review_by == t + datetime.timedelta(days=365)  # from today, since it had passed
        assert services.renewals(db, t) == []

    def test_an_ended_badge_works_again_after_extending(self, db, make):
        door = make.door()
        c = make.cardholder("Pat", doors=[door], credentials=["12345"], holder_type="contractor",
                            access_until=today(db) - datetime.timedelta(days=1))
        db.commit()
        assert "12345" not in services.compute_allowlist(db, door)
        admin.extend_access(c.id, db=db, actor="approver")
        assert "12345" in services.compute_allowlist(db, door)

    def test_only_people_with_a_date_can_be_extended(self, db, make):
        feed = make.cardholder("Feed", idauto_id="p1")
        board = make.cardholder("Board", holder_type="other")
        db.commit()
        for c in (feed, board):
            with pytest.raises(HTTPException) as err:
                admin.extend_access(c.id, db=db, actor="t")
            assert err.value.status_code == 400
