"""services._cardholder_provisioning_check_tick(): the automatic hourly
check's email must reflect the whole interval, not just this one pass over
the feed - someone approving/dismissing a pending item between ticks has to
show up as "no longer pending" rather than silently vanishing from the next
email with no explanation (see CLAUDE.md, "Automatic cardholder-
provisioning checks", 2026-10-05 follow-up)."""

import pytest

from app import models, services
from app.clock import utcnow
from app.routers import cardholder_provisioning as cp


@pytest.fixture(autouse=True)
def reset_last_known(monkeypatch):
    # Module-level state in services.py, persisted across ticks on
    # purpose (see its own comment) - but that means tests must not leak
    # it into each other.
    monkeypatch.setattr(services, "_last_known_pending", None)


@pytest.fixture()
def feed(db, monkeypatch):

    # last_full_resync_at pinned to "now" so every tick in this file is a
    # normal incremental check, not the once-a-day full resync (which
    # sweeps "new"/"changed" rows missing from that call's own records -
    # see run_check()'s own comment) - that behavior has its own test
    # file. Persisted on the settings row itself (not a services.py
    # module global any more - see that field's own comment: a restart
    # resetting an in-memory timer used to make every restart look like
    # "it's been a full day").
    db.add(models.CardholderProvisioningSettings(
        id=1, server_url="https://feed", consumer_key="k", consumer_secret="s",
        last_full_resync_at=utcnow(),
    ))
    db.flush()
    state = {"records": []}

    def fake_call(settings, since_time):
        return state["records"]

    monkeypatch.setattr(cp, "_call_feed", fake_call)
    return state


@pytest.fixture()
def captured_emails(monkeypatch):
    calls = []
    monkeypatch.setattr(
        services.notifications, "provisioning_updates",
        lambda new, changed, removed=None, left=None, returned=None: calls.append((new, changed, removed or [])),
    )
    return calls


def person(idauto_id="p1", given="Robin", sn="Ash", codes="0042"):
    return {"idautoID": idauto_id, "givenName": given, "sn": sn, "idautoPersonLocCodes": codes}


def test_first_ever_tick_sends_no_removed_names(db, feed, captured_emails):
    # Nothing to diff against yet - a fresh backend shouldn't claim
    # anyone was "removed" on its very first check.
    feed["records"] = [person()]
    services._cardholder_provisioning_check_tick()
    assert captured_emails == [(["Robin Ash — location 0042"], [], [])]


def test_dismissed_between_ticks_is_reported_removed(db, feed, captured_emails):
    feed["records"] = [person()]
    services._cardholder_provisioning_check_tick()
    captured_emails.clear()

    # A human dismisses the pending row sometime in the hour before the
    # next tick runs - not something run_check() itself does.
    pending = db.query(models.ProvisioningPending).filter_by(idauto_id="p1").first()
    db.delete(pending)
    db.commit()

    feed["records"] = []
    services._cardholder_provisioning_check_tick()
    assert captured_emails == [([], [], ["Robin Ash"])]


def test_still_pending_next_tick_sends_nothing(db, feed, captured_emails):
    feed["records"] = [person()]
    services._cardholder_provisioning_check_tick()
    captured_emails.clear()

    feed["records"] = []  # untouched, nobody acted on it
    services._cardholder_provisioning_check_tick()
    assert captured_emails == []


def test_unconfigured_feed_sends_nothing(db, captured_emails):
    services._cardholder_provisioning_check_tick()
    assert captured_emails == []
