"""cardholder_provisioning.run_check(): what one pass over the
RapidIdentity feed turns into."""

import datetime

import pytest
from fastapi import HTTPException

from app import models, schemas
from app.clock import utcnow
from app.routers import cardholder_provisioning as cp


@pytest.fixture()
def feed(db, monkeypatch):
    """Configures the feed and lets a test say what it returns."""
    db.add(models.CardholderProvisioningSettings(id=1, server_url="https://feed", consumer_key="k", consumer_secret="s"))
    db.flush()
    state = {"records": [], "since": None, "error": None}

    def fake_call(settings, since_time):
        state["since"] = since_time
        if state["error"]:
            raise cp.FeedError(state["error"])
        return state["records"]

    monkeypatch.setattr(cp, "_call_feed", fake_call)
    return state


def person(idauto_id="p1", given="Pat", sn="Doe", codes="0042", job_code=None):
    record = {"idautoID": idauto_id, "givenName": given, "sn": sn, "idautoPersonLocCodes": codes}
    if job_code is not None:
        record["idautoPersonJobCode"] = job_code
    return record


def pending(db):
    return {p.idauto_id: p for p in db.query(models.ProvisioningPending).all()}


def test_unconfigured_feed_is_an_error_not_a_call(db):
    result = cp.run_check(db)
    assert not result.ok and "set up" in result.error


def test_unknown_person_becomes_a_new_item(db, feed):
    feed["records"] = [person(codes=["0042", "0007", "0042"])]
    result = cp.run_check(db)
    assert (result.ok, result.new_count, result.changed_count) == (True, 1, 0)
    assert result.new_names == ["Pat Doe — location 0007, 0042"]
    row = pending(db)["p1"]
    assert (row.kind, row.cardholder_id, row.location_codes) == ("new", None, "0007,0042")
    assert row.job_code is None  # the feed record carried no idautoPersonJobCode at all


def test_job_code_is_snapshotted_on_the_pending_row(db, feed):
    feed["records"] = [person(job_code="2040")]
    cp.run_check(db)
    assert pending(db)["p1"].job_code == "2040"


def test_new_item_context_names_the_location_and_job(db, feed):
    db.add(models.LocationDoorMapping(location_code="0042", name="High School"))
    db.add(models.JobCodeTitle(job_code="7241", title="Teacher"))
    db.commit()
    feed["records"] = [person(codes="0042", job_code="7241")]
    result = cp.run_check(db)
    assert result.new_names == ["Pat Doe — location 0042 (High School); job 7241 (Teacher)"]


def test_a_job_change_waits_for_approval(db, feed):
    holder = models.Cardholder(name="Pat Doe", active=True, idauto_id="p1",
                               provisioning_location_codes="0042", provisioning_job_codes="7241")
    db.add(holder)
    db.commit()
    feed["records"] = [person(codes="0042", job_code="7902")]
    result = cp.run_check(db)
    assert result.changed_count == 1
    row = pending(db)["p1"]
    assert row.kind == "changed" and row.detail == "Jobs: 7241 → 7902"
    assert db.get(models.Cardholder, holder.id).provisioning_job_codes == "7241"  # not applied yet
    cp.approve_pending(row.id, schemas.ProvisioningApproveIn(), db=db, actor="t")
    assert db.get(models.Cardholder, holder.id).provisioning_job_codes == "7902"


def test_a_record_with_no_job_code_leaves_jobs_alone(db, feed):
    db.add(models.Cardholder(name="Pat Doe", active=True, idauto_id="p1",
                             provisioning_location_codes="0042", provisioning_job_codes="7241"))
    db.commit()
    feed["records"] = [person(codes="0042")]
    assert cp.run_check(db).changed_count == 0


def test_same_person_twice_is_one_item_updated_in_place(db, feed):
    feed["records"] = [person()]
    cp.run_check(db)
    feed["records"] = [person(sn="Smith", codes="0099")]
    result = cp.run_check(db)
    rows = pending(db)
    assert len(rows) == 1 and (rows["p1"].sn, rows["p1"].location_codes) == ("Smith", "0099")
    # Bug fixed 2026-10-21: this used to re-increment new_count/new_names
    # every single time the feed re-reported an already-pending, still
    # un-actioned "new" person - re-finding them isn't new information,
    # and the re-report was the actual source of the owner's "why do I keep
    # getting emailed about the same new hire every hour" complaint.
    assert result.new_count == 0 and result.new_names == []


def test_a_still_pending_new_person_is_not_recounted_or_re_emailed(db, feed):
    """Direct regression test for the 2026-10-21 bug: a "new" person
    nobody has approved/dismissed yet, still showing up unchanged in the
    feed's own delta (as RapidIdentity is known to do for hours after a
    real change), must not look like a fresh discovery on every check."""
    feed["records"] = [person()]
    first = cp.run_check(db)
    assert first.new_count == 1
    for _ in range(3):
        feed["records"] = [person()]  # the exact same record, unchanged
        repeat = cp.run_check(db)
        assert repeat.new_count == 0
        assert repeat.new_names == []
    assert pending(db)["p1"].kind == "new"  # still pending, just not re-announced


def test_a_still_pending_changed_item_is_not_recounted_until_the_diff_itself_changes(db, feed, make):
    """Same bug, the "changed" path: until Pat is approved, her stored
    Cardholder name/location never update, so the diff against the feed
    stays identical on every later check - re-finding that same
    unresolved diff must not re-announce it, but a genuinely different
    diff (a second field now differs too) should."""
    make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="0042")
    feed["records"] = [person(sn="Smith")]
    first = cp.run_check(db)
    assert first.changed_count == 1

    feed["records"] = [person(sn="Smith")]  # unapproved - same unresolved diff again
    repeat = cp.run_check(db)
    assert repeat.changed_count == 0 and repeat.changed_names == []
    assert pending(db)["p1"].kind == "changed"  # still pending

    feed["records"] = [person(sn="Smith", codes="0099")]  # a new, different diff
    changed_again = cp.run_check(db)
    assert changed_again.changed_count == 1
    assert "0042 → 0099" in changed_again.changed_names[0]


def test_known_person_unchanged_creates_nothing(db, feed, make):
    make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="0042")
    feed["records"] = [person()]
    result = cp.run_check(db)
    assert (result.new_count, result.changed_count) == (0, 0)
    assert pending(db) == {}


def test_known_person_changed_describes_the_difference(db, feed, make):
    pat = make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="0042")
    feed["records"] = [person(sn="Smith", codes=["0042", "0099"])]
    result = cp.run_check(db)
    assert result.changed_names == [
        "Pat Doe — Name: Pat Doe → Pat Smith; Locations: 0042 → 0042, 0099"
    ]
    row = pending(db)["p1"]
    assert (row.kind, row.cardholder_id) == ("changed", pat.id)
    assert "Pat Doe → Pat Smith" in row.detail and "0042 → 0042, 0099" in row.detail


def test_change_that_reverts_clears_its_pending_item(db, feed, make):
    make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="0042")
    feed["records"] = [person(sn="Smith")]
    cp.run_check(db)
    assert "p1" in pending(db)
    feed["records"] = [person()]
    cp.run_check(db)
    assert pending(db) == {}


def test_records_without_an_id_are_skipped(db, feed):
    feed["records"] = [{"givenName": "No", "sn": "Id"}, "not a dict", person()]
    assert cp.run_check(db).new_count == 1


def test_first_check_asks_for_everything_then_resumes_from_the_cursor(db, feed):
    cp.run_check(db)
    assert feed["since"] == cp.EPOCH_SINCE_TIME
    cursor = db.get(models.CardholderProvisioningSettings, 1).last_checked_at
    cp.run_check(db)
    assert feed["since"] == cursor.strftime("%Y%m%d%H%M%SZ")
    cp.run_check(db, since_override="20260101000000Z")
    assert feed["since"] == "20260101000000Z"


def test_cursor_is_when_the_check_started(db, feed, monkeypatch):
    started = utcnow()
    real_call = cp._call_feed

    def slow_call(settings, since_time):
        # Stand-in for a feed call that takes a while: anything changed
        # upstream during it must still be inside the next check's window.
        monkeypatch.setattr(cp, "utcnow", lambda: started + datetime.timedelta(minutes=5))
        return real_call(settings, since_time)

    monkeypatch.setattr(cp, "_call_feed", slow_call)
    cp.run_check(db)
    cursor = db.get(models.CardholderProvisioningSettings, 1).last_checked_at
    assert cursor - started < datetime.timedelta(minutes=1)


def test_failed_call_leaves_the_cursor_alone(db, feed):
    cp.run_check(db)
    cursor = db.get(models.CardholderProvisioningSettings, 1).last_checked_at
    feed["error"] = "feed is down"
    result = cp.run_check(db)
    assert (result.ok, result.error) == (False, "feed is down")
    assert db.get(models.CardholderProvisioningSettings, 1).last_checked_at == cursor


@pytest.mark.parametrize(
    "raw,expected",
    [(None, []), ("0042", ["0042"]), (["2", "1", "1", " "], ["1", "2"]), (42, ["42"]), ([None, "7"], ["7"])],
)
def test_location_codes_normalise_to_a_sorted_unique_list(raw, expected):
    assert cp._normalize_location_codes(raw) == expected


def test_excluded_job_code_is_skipped_entirely(db, feed):
    db.get(models.CardholderProvisioningSettings, 1).excluded_job_codes = "2099"
    feed["records"] = [person(idauto_id="sub1", job_code="2099")]
    result = cp.run_check(db)
    assert (result.ok, result.new_count, result.changed_count) == (True, 0, 0)
    assert pending(db) == {}


def test_excluded_job_code_does_not_affect_other_people(db, feed):
    db.get(models.CardholderProvisioningSettings, 1).excluded_job_codes = "2099"
    feed["records"] = [
        person(idauto_id="sub1", job_code="2099"),
        person(idauto_id="staff1", given="Sam", job_code="2040"),
    ]
    result = cp.run_check(db)
    assert (result.ok, result.new_count) == (True, 1)
    assert set(pending(db)) == {"staff1"}


def test_newly_excluded_job_code_removes_an_existing_pending_row(db, feed):
    feed["records"] = [person(idauto_id="sub1", job_code="2099")]
    cp.run_check(db)
    assert set(pending(db)) == {"sub1"}

    db.get(models.CardholderProvisioningSettings, 1).excluded_job_codes = "2099"
    result = cp.run_check(db)
    assert (result.ok, result.new_count, result.changed_count) == (True, 0, 0)
    assert pending(db) == {}


def _settings_in(excluded_job_codes):
    return schemas.CardholderProvisioningSettingsIn(
        server_url="https://feed", consumer_key="k", consumer_secret="s",
        excluded_job_codes=excluded_job_codes,
    )


def test_saving_a_new_exclusion_sweeps_out_an_already_pending_match(db, feed):
    feed["records"] = [person(idauto_id="sub1", job_code="2099")]
    cp.run_check(db)
    assert "sub1" in pending(db)

    cp.update_settings(_settings_in(["2099"]), db, "admin")
    assert pending(db) == {}


def test_saving_an_unchanged_exclusion_list_does_not_resync(db, feed, monkeypatch):
    cp.update_settings(_settings_in([]), db, "admin")
    called = []
    monkeypatch.setattr(cp, "run_check", lambda *a, **k: called.append(1))
    cp.update_settings(_settings_in([]), db, "admin")
    assert called == []


def test_removing_an_exclusion_brings_the_person_back(db, feed):
    feed["records"] = [person(idauto_id="sub1", job_code="2099")]
    cp.update_settings(_settings_in(["2099"]), db, "admin")
    cp.run_check(db)
    assert pending(db) == {}

    cp.update_settings(_settings_in([]), db, "admin")
    assert "sub1" in pending(db)


def test_inactive_status_flags_an_active_cardholder(db, feed, make):
    cardholder = make.cardholder("Pat Doe", idauto_id="p1", active=True)
    feed["records"] = [person(job_code=None) | {"idautoPersonSourceStatus": "I"}]
    result = cp.run_check(db)
    assert (result.ok, result.inactive_count) == (True, 1)
    assert result.inactive_names == ["Pat Doe"]
    row = pending(db)["p1"]
    assert (row.kind, row.cardholder_id) == ("inactive", cardholder.id)


def test_inactive_status_skips_an_already_inactive_cardholder(db, feed, make):
    make.cardholder("Pat Doe", idauto_id="p1", active=False, provisioning_location_codes="0042")
    feed["records"] = [person() | {"idautoPersonSourceStatus": "I"}]
    result = cp.run_check(db)
    assert (result.ok, result.inactive_count) == (True, 0)
    assert pending(db) == {}


def test_a_brand_new_active_person_still_becomes_a_new_item(db, feed):
    feed["records"] = [person() | {"idautoPersonSourceStatus": "A"}]
    result = cp.run_check(db)
    assert (result.ok, result.new_count, result.inactive_count) == (True, 1, 0)
    assert pending(db)["p1"].kind == "new"


def test_a_never_provisioned_person_already_inactive_is_never_flagged(db, feed):
    # the owner's ask 2026-10-19: no real access was ever granted, so there's
    # nothing security-sensitive to review here - unlike an existing
    # Cardholder going inactive (above), this is safe to just drop.
    feed["records"] = [person() | {"idautoPersonSourceStatus": "I"}]
    result = cp.run_check(db)
    assert (result.ok, result.new_count, result.inactive_count) == (True, 0, 0)
    assert pending(db) == {}


def test_a_never_provisioned_pending_person_going_inactive_is_cleared(db, feed):
    feed["records"] = [person() | {"idautoPersonSourceStatus": "A"}]
    cp.run_check(db)
    assert "p1" in pending(db)

    feed["records"] = [person() | {"idautoPersonSourceStatus": "I"}]
    result = cp.run_check(db)
    assert (result.ok, result.new_count) == (True, 0)
    assert pending(db) == {}


def test_inactive_status_overrides_a_pending_name_change(db, feed, make):
    make.cardholder("Pat Doe", idauto_id="p1", active=True, provisioning_location_codes="0042")
    feed["records"] = [person(sn="Smith")]
    cp.run_check(db)
    assert pending(db)["p1"].kind == "changed"

    feed["records"] = [person(sn="Smith") | {"idautoPersonSourceStatus": "I"}]
    result = cp.run_check(db)
    assert (result.ok, result.changed_count, result.inactive_count) == (True, 0, 1)
    assert pending(db)["p1"].kind == "inactive"


def test_inactive_status_is_flagged_even_with_an_excluded_job_code(db, feed, make):
    # Regression: a departed person can keep whatever job code they last
    # had - caught live where several leavers still carried the subs code
    # (2099) and were silently swallowed by the exclusion check before it
    # was reordered to run after the inactive check.
    db.get(models.CardholderProvisioningSettings, 1).excluded_job_codes = "2099"
    cardholder = make.cardholder("Pat Doe", idauto_id="p1", active=True)
    feed["records"] = [person(job_code="2099") | {"idautoPersonSourceStatus": "I"}]
    result = cp.run_check(db)
    assert (result.ok, result.inactive_count) == (True, 1)
    assert pending(db)["p1"].kind == "inactive"
    assert pending(db)["p1"].cardholder_id == cardholder.id


def test_dismissing_an_inactive_item_does_not_stop_it_reappearing(db, feed, make):
    # the owner's call: a dismiss only defers the review, it never silently
    # suppresses a real departure for good - so the next check must flag
    # them again as long as they're still active here and inactive there.
    make.cardholder("Pat Doe", idauto_id="p1", active=True)
    feed["records"] = [person() | {"idautoPersonSourceStatus": "I"}]
    cp.run_check(db)
    row = pending(db)["p1"]
    db.delete(row)  # what dismiss_pending() itself does
    db.commit()
    assert pending(db) == {}

    result = cp.run_check(db)
    assert (result.ok, result.inactive_count) == (True, 1)
    assert pending(db)["p1"].kind == "inactive"


def test_an_inactive_item_always_sorts_first(db, feed, make):
    # the owner's ask: a departure outranks everything else regardless of age,
    # since it's the review action with real security weight.
    make.cardholder("Old Hire", idauto_id="p1", active=True)
    feed["records"] = [person(idauto_id="p2", given="New", sn="Hire")]
    cp.run_check(db)  # "new" row, created first
    feed["records"] = [person(idauto_id="p1", given="Old", sn="Hire") | {"idautoPersonSourceStatus": "I"}]
    cp.run_check(db)  # "inactive" row, created second (newer)

    items = cp.list_pending(db)
    assert [i.kind for i in items] == ["inactive", "new"]


def test_approving_an_inactive_item_deactivates_the_cardholder(db, feed, make):
    cardholder = make.cardholder("Pat Doe", idauto_id="p1", active=True)
    feed["records"] = [person() | {"idautoPersonSourceStatus": "I"}]
    cp.run_check(db)
    pending_row = pending(db)["p1"]

    cp.approve_pending(pending_row.id, schemas.ProvisioningApproveIn(), db, "admin")
    db.refresh(cardholder)
    assert cardholder.active is False
    assert pending(db) == {}


def test_full_resync_sweeps_a_person_vanished_entirely_from_the_feed(db, feed):
    # The per-record loop can't see someone with no record; only a full
    # resync can.
    feed["records"] = [person()]
    cp.run_check(db)
    assert "p1" in pending(db)

    feed["records"] = [person(idauto_id="other1", given="Someone", sn="Else")]
    result = cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert result.ok
    assert set(pending(db)) == {"other1"}  # p1 swept, other1 unaffected


def test_full_resync_sweep_never_touches_an_inactive_item(db, feed, make):
    make.cardholder("Pat Doe", idauto_id="p1", active=True)
    feed["records"] = [person() | {"idautoPersonSourceStatus": "I"}]
    cp.run_check(db)
    assert pending(db)["p1"].kind == "inactive"

    feed["records"] = [person(idauto_id="other1", given="Someone", sn="Else")]
    cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert pending(db)["p1"].kind == "inactive"  # still there - never swept


def test_full_resync_sweep_skips_a_suspiciously_empty_pull(db, feed):
    # An empty full pull is far more likely a feed glitch than an
    # actually-empty org - must never be read as "everyone left".
    feed["records"] = [person()]
    cp.run_check(db)
    assert "p1" in pending(db)

    feed["records"] = []
    cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert "p1" in pending(db)  # not swept - the empty pull itself is the suspicious part


def test_a_normal_incremental_check_never_sweeps_untouched_pending_rows(db, feed):
    # The vast majority of a real incremental delta's absentees just
    # haven't changed again - this must never be mistaken for "gone".
    feed["records"] = [person()]
    cp.run_check(db)
    assert "p1" in pending(db)

    feed["records"] = [person(idauto_id="p2", given="Other", sn="Guy")]
    cp.run_check(db)  # incremental - p1 simply isn't in this delta
    assert {"p1", "p2"} == set(pending(db))


def test_approving_a_new_person_reclaims_an_inactive_holders_card(db, feed, make):
    old_holder = make.cardholder(
        "Old Hire", idauto_id="old1", active=False, credentials=["12-4821"],
    )
    feed["records"] = [person(idauto_id="p1")]
    cp.run_check(db)
    pending_row = pending(db)["p1"]

    cp.approve_pending(pending_row.id, schemas.ProvisioningApproveIn(card_number="12-4821"), db, "admin")
    db.refresh(old_holder)
    assert [c.value for c in old_holder.credentials] == []  # reclaimed away
    new_cardholder = db.query(models.Cardholder).filter_by(idauto_id="p1").first()
    assert {c.value for c in new_cardholder.credentials} == {"12-4821", "99-4821"}


def test_approving_a_new_person_cannot_steal_an_active_holders_card(db, feed, make):
    make.cardholder("Active Person", idauto_id="active1", active=True, credentials=["12-4821"])
    feed["records"] = [person(idauto_id="p1")]
    cp.run_check(db)
    pending_row = pending(db)["p1"]

    with pytest.raises(HTTPException):
        cp.approve_pending(pending_row.id, schemas.ProvisioningApproveIn(card_number="12-4821"), db, "admin")


def test_dismissing_a_new_person_sticks_through_a_full_resync(db, feed):
    # Regression: a remote contractor dismissed as "new" who
    # reappeared after the daily full resync started running, because a
    # plain dismiss had no persistent memory of the decision.
    feed["records"] = [person()]
    cp.run_check(db)
    pending_row = pending(db)["p1"]
    cp.dismiss_pending(pending_row.id, db, "admin")
    assert pending(db) == {}

    result = cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert result.ok
    assert pending(db) == {}  # did not come back


def test_dismissing_a_changed_person_sticks_through_a_full_resync(db, feed, make):
    make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="0042")
    feed["records"] = [person(sn="Smith")]
    cp.run_check(db)
    pending_row = pending(db)["p1"]
    cp.dismiss_pending(pending_row.id, db, "admin")
    assert pending(db) == {}

    result = cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert result.ok
    assert pending(db) == {}


def test_dismissing_an_inactive_item_does_not_persist(db, feed, make):
    # "inactive" must keep reappearing - a dismiss only ever defers it,
    # never permanently suppresses a real departure (see that feature's
    # own design).
    make.cardholder("Pat Doe", idauto_id="p1", active=True)
    feed["records"] = [person() | {"idautoPersonSourceStatus": "I"}]
    cp.run_check(db)
    pending_row = pending(db)["p1"]
    cp.dismiss_pending(pending_row.id, db, "admin")
    assert db.query(models.ProvisioningDismissed).count() == 0

    result = cp.run_check(db)
    assert result.ok and result.inactive_count == 1
    assert pending(db)["p1"].kind == "inactive"


def test_restoring_a_dismissal_lets_the_person_reappear(db, feed):
    feed["records"] = [person()]
    cp.run_check(db)
    pending_row = pending(db)["p1"]
    cp.dismiss_pending(pending_row.id, db, "admin")
    dismissed_row = db.query(models.ProvisioningDismissed).filter_by(idauto_id="p1").first()

    cp.undismiss_pending(dismissed_row.id, db, "admin")
    assert db.query(models.ProvisioningDismissed).count() == 0

    result = cp.run_check(db)
    assert result.ok and result.new_count == 1
    assert "p1" in pending(db)


def test_same_person_twice_in_one_pull_is_one_item(db, feed):
    """idauto_id is unique on ProvisioningPending. A feed pull that lists
    one person twice used to queue two rows and fail the whole check at
    commit - on every later check too, since the cursor never moved."""
    feed["records"] = [person(), person(sn="Smith")]
    result = cp.run_check(db)
    assert (result.ok, result.new_count) == (True, 1)
    rows = pending(db)
    assert len(rows) == 1 and rows["p1"].sn == "Smith"


def test_excluded_location_code_is_skipped_only_when_every_code_is_excluded(db, feed):
    db.get(models.CardholderProvisioningSettings, 1).excluded_location_codes = "062"
    feed["records"] = [
        person(idauto_id="adulted1", codes=["062"]),
        person(idauto_id="split1", given="Sam", codes=["062", "060"]),
        person(idauto_id="other1", given="Lee", codes=["060"]),
    ]
    result = cp.run_check(db)
    assert (result.ok, result.new_count) == (True, 2)
    assert set(pending(db)) == {"split1", "other1"}


def test_saving_a_new_location_exclusion_sweeps_out_an_already_pending_match(db, feed):
    feed["records"] = [person(idauto_id="adulted1", codes=["062"])]
    cp.run_check(db)
    assert "adulted1" in pending(db)

    settings = _settings_in([])
    settings.excluded_location_codes = ["062"]
    cp.update_settings(settings, db, "admin")
    assert pending(db) == {}
    assert cp.get_settings(db).excluded_location_codes == ["062"]


def test_excluded_location_never_hides_a_departure(db, feed, make):
    db.get(models.CardholderProvisioningSettings, 1).excluded_location_codes = "062"
    holder = make.cardholder("Pat Doe")
    holder.idauto_id = "left1"
    db.commit()
    rec = person(idauto_id="left1", codes=["062"])
    rec["idautoPersonSourceStatus"] = "I"
    feed["records"] = [rec]
    cp.run_check(db)
    assert pending(db)["left1"].kind == "inactive"


def test_a_job_change_for_a_provisioned_person_is_a_changed_item(db, feed):
    holder = models.Cardholder(name="Pat Doe", active=True, idauto_id="p1", provisioning_location_codes="0042")
    db.add(holder)
    db.flush()
    feed["records"] = [person(job_code="7241")]
    result = cp.run_check(db)
    assert result.changed_count == 1 and pending(db)["p1"].detail == "Jobs: (none) → 7241"
    assert holder.job_codes == []  # waits for approval: jobs decide door tags


def test_approving_a_new_person_records_their_job_code(db, feed):
    feed["records"] = [person(job_code="7998")]
    cp.run_check(db)
    item = pending(db)["p1"]
    cp.approve_pending(item.id, schemas.ProvisioningApproveIn(), db=db, actor="t")
    holder = db.query(models.Cardholder).filter_by(idauto_id="p1").one()
    assert holder.job_codes == ["7998"]
    assert schemas.CardholderOut.model_validate(holder).job_codes == ["7998"]


def plural(idauto_id="p1", codes=("2060", "5105"), single="2060"):
    """A record the way the feed sends it once idautoPersonJobCodes is added."""
    record = person(idauto_id=idauto_id, job_code=single)
    record["idautoPersonJobCodes"] = list(codes)
    return record


def test_both_job_code_fields_are_read_and_the_list_wins(db, feed):
    feed["records"] = [plural()]
    cp.run_check(db)
    assert pending(db)["p1"].job_code == "2060,5105"


def test_an_empty_plural_field_falls_back_to_the_single_one(db, feed):
    record = person(job_code="7241")
    record["idautoPersonJobCodes"] = None
    feed["records"] = [record]
    cp.run_check(db)
    assert pending(db)["p1"].job_code == "7241"


def test_field_names_are_matched_ignoring_case(db, feed):
    record = person()
    record["idautoPersonjobcode"] = "7241"
    feed["records"] = [record]
    cp.run_check(db)
    assert pending(db)["p1"].job_code == "7241"


def test_excluded_only_when_every_job_is_excluded(db, feed):
    db.get(models.CardholderProvisioningSettings, 1).excluded_job_codes = "2099"
    db.flush()
    feed["records"] = [plural("sub", codes=["2099"], single="2099"),
                       plural("subcoach", codes=["2099", "5105"], single="2099")]
    cp.run_check(db)
    assert set(pending(db)) == {"subcoach"}


def test_a_provisioned_persons_extra_job_waits_for_approval(db, feed):
    holder = models.Cardholder(name="Pat Doe", active=True, idauto_id="p1",
                               provisioning_location_codes="0042", provisioning_job_codes="2060")
    db.add(holder)
    db.flush()
    feed["records"] = [plural()]
    result = cp.run_check(db)
    assert result.changed_count == 1 and pending(db)["p1"].detail == "Jobs: 2060 → 2060, 5105"
    assert holder.job_codes == ["2060"]


def test_approve_puts_a_new_person_in_the_picked_time_group(db, feed):
    work = models.Group(name="Work Hours", schedule="1" * 672)
    db.add(work)
    db.add(models.AppSettings(id=1, timezone="UTC"))
    db.commit()
    feed["records"] = [person(idauto_id="a"), person(idauto_id="b", given="Bo")]
    cp.run_check(db)
    rows = pending(db)
    cp.approve_pending(rows["a"].id, schemas.ProvisioningApproveIn(time_group_id=work.id), db=db, actor="t")
    cp.approve_pending(rows["b"].id, schemas.ProvisioningApproveIn(), db=db, actor="t")
    a = db.query(models.Cardholder).filter_by(idauto_id="a").one()
    b = db.query(models.Cardholder).filter_by(idauto_id="b").one()
    assert [g.name for g in a.groups] == ["Work Hours"] and b.groups == []
    assert [g.name for g in cp.list_time_groups(db=db)] == ["Work Hours"]


def test_approving_a_change_keeps_or_replaces_time_groups(db, feed):
    work = models.Group(name="Work Hours")
    db.add(work)
    holder = models.Cardholder(name="Pat Doe", active=True, idauto_id="p1",
                               provisioning_location_codes="0042", groups=[work])
    db.add(holder)
    db.commit()
    feed["records"] = [person(codes="0050")]
    cp.run_check(db)
    item = cp.list_pending(db=db)[0]
    assert item.current_time_groups == ["Work Hours"]
    cp.approve_pending(item.id, schemas.ProvisioningApproveIn(), db=db, actor="t")
    assert [g.name for g in db.get(models.Cardholder, holder.id).groups] == ["Work Hours"]  # kept
    feed["records"] = [person(codes="0060")]
    cp.run_check(db)
    item = cp.list_pending(db=db)[0]
    cp.approve_pending(item.id, schemas.ProvisioningApproveIn(change_time=True), db=db, actor="t")
    assert db.get(models.Cardholder, holder.id).groups == []  # changed to 24/7


def test_full_resync_flags_a_cardholder_who_is_gone_from_the_feed(db, feed, make):
    gone = make.cardholder("Pat Doe", idauto_id="p1")
    make.cardholder("Already Off", idauto_id="p2", active=False)
    make.cardholder("By Hand")  # never came from the feed
    feed["records"] = [person(idauto_id="other1", given="Someone", sn="Else")]
    assert cp.run_check(db, since_override="20260101000000Z").inactive_count == 0  # an incremental pull proves nothing
    result = cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert result.inactive_names == ["Pat Doe"]
    item = pending(db)["p1"]
    assert (item.kind, item.cardholder_id) == ("inactive", gone.id)
    assert gone.active is True  # a person decides

    # a second check doesn't add another, and coming back clears it
    cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert set(pending(db)) == {"p1", "other1"}
    gone.provisioning_location_codes = "0042"
    feed["records"].append(person())
    cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert set(pending(db)) == {"other1"}


def test_a_short_full_pull_flags_nobody(db, feed, make):
    for i in range(20):
        make.cardholder(f"Person {i}", idauto_id=f"p{i}", provisioning_location_codes="0042")
    feed["records"] = [person(idauto_id=f"p{i}", given="Person", sn=str(i)) for i in range(10)]
    result = cp.run_check(db, since_override=cp.EPOCH_SINCE_TIME)
    assert result.ok and result.inactive_count == 0
    assert pending(db) == {}
