"""services.compute_allowlist() is the single source of truth for who a
door lets in. These pin down each rule it applies."""

import datetime
from zoneinfo import ZoneInfo

import pytest

from app import models, services

ALWAYS = "1" * services.SCHEDULE_LENGTH
NEVER = "0" * services.SCHEDULE_LENGTH
MONDAY_9AM = datetime.datetime(2026, 10, 5, 9, 0, tzinfo=ZoneInfo("UTC"))


def only_slot(when: datetime.datetime) -> str:
    slot = when.weekday() * services.SLOTS_PER_DAY + when.hour * 4 + when.minute // 15
    return "0" * slot + "1" + "0" * (services.SCHEDULE_LENGTH - slot - 1)


class TestScheduleAllows:
    def test_no_schedule_means_no_restriction(self):
        assert services.schedule_allows(None, MONDAY_9AM)
        assert services.schedule_allows("", MONDAY_9AM)

    def test_slot_is_15_minutes_monday_first(self):
        schedule = only_slot(MONDAY_9AM)
        assert services.schedule_allows(schedule, MONDAY_9AM)
        assert services.schedule_allows(schedule, MONDAY_9AM.replace(minute=14))
        assert not services.schedule_allows(schedule, MONDAY_9AM.replace(minute=15))
        assert not services.schedule_allows(schedule, MONDAY_9AM.replace(hour=8, minute=59))
        assert not services.schedule_allows(schedule, MONDAY_9AM + datetime.timedelta(days=1))

    def test_last_slot_of_the_week(self):
        sunday_late = datetime.datetime(2026, 10, 11, 23, 59, tzinfo=ZoneInfo("UTC"))
        assert services.schedule_allows(NEVER[:-1] + "1", sunday_late)

    @pytest.mark.parametrize("bad", ["1", "1" * 671, "1" * 673])
    def test_wrong_length_fails_closed(self, bad):
        assert not services.schedule_allows(bad, MONDAY_9AM)


class TestComputeAllowlist:
    def test_every_credential_of_everyone_with_the_doors_tag(self, db, make):
        door = make.door()
        make.cardholder("Pat", doors=[door], credentials=["12-4821", "99-4821"])
        make.cardholder("Sam", doors=[door], credentials=["7000"])
        assert services.compute_allowlist(db, door) == ["12-4821", "7000", "99-4821"]

    def test_only_doors_with_the_tag(self, db, make):
        front, back = make.door("front"), make.door("back")
        make.cardholder("Pat", doors=[front], credentials=["1"])
        assert services.compute_allowlist(db, front) == ["1"]
        assert services.compute_allowlist(db, back) == []

    def test_inactive_cardholder_is_left_out(self, db, make):
        door = make.door()
        make.cardholder("Gone", doors=[door], credentials=["1"], active=False)
        assert services.compute_allowlist(db, door) == []

    def test_a_group_never_grants_a_door(self, db, make):
        door = make.door()
        make.cardholder("Loose", groups=[make.group()], credentials=["1"])
        assert services.compute_allowlist(db, door) == []

    def test_group_schedule_blocks_everyone_in_it(self, db, make):
        door = make.door()
        make.cardholder("Pat", doors=[door], groups=[make.group(schedule=NEVER)], credentials=["1"])
        assert services.compute_allowlist(db, door) == []

    def test_own_schedule_narrows_group_time(self, db, make):
        door = make.door()
        group = make.group(schedule=ALWAYS)
        make.cardholder("Blocked", doors=[door], groups=[group], credentials=["1"], schedule=NEVER)
        make.cardholder("Open", doors=[door], groups=[group], credentials=["2"])
        assert services.compute_allowlist(db, door) == ["2"]

    def test_any_one_group_allowing_is_enough(self, db, make):
        door = make.door()
        groups = [make.group("Closed", schedule=NEVER), make.group("Open")]
        make.cardholder("Pat", doors=[door], groups=groups, credentials=["1"])
        assert services.compute_allowlist(db, door) == ["1"]

    def test_expiry_is_through_the_end_of_that_local_day(self, db, make):
        door = make.door()
        person = make.cardholder("Visitor", doors=[door])
        today = datetime.datetime.now(services.get_timezone(db)).date()
        make.credential(person, "1", expires_at=today - datetime.timedelta(days=1))
        make.credential(person, "2", expires_at=today)
        make.credential(person, "3", expires_at=today + datetime.timedelta(days=1))
        make.credential(person, "4")
        assert services.compute_allowlist(db, door) == ["2", "3", "4"]

    def test_schedule_is_evaluated_in_the_configured_timezone(self, db, make, monkeypatch):
        # 02:00 UTC Tuesday is still 21:00 Monday in Chicago.
        now_utc = datetime.datetime(2026, 10, 6, 2, 0, tzinfo=datetime.timezone.utc)

        class FixedClock(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc.astimezone(tz)

        monkeypatch.setattr(services.datetime, "datetime", FixedClock)
        db.add(models.AppSettings(id=1, timezone="America/Chicago"))
        door = make.door()
        monday_9pm_local = only_slot(datetime.datetime(2026, 10, 5, 21, 0))
        make.cardholder("Pat", doors=[door], groups=[make.group(schedule=monday_9pm_local)], credentials=["1"])
        assert services.compute_allowlist(db, door) == ["1"]


class TestCardholderForCard:
    def test_exact_then_lenient_then_nobody(self, db, make):
        pat = make.cardholder("Pat", credentials=["4821"])
        sam = make.cardholder("Sam", credentials=["12-9000"])
        assert services.cardholder_for_card(db, "12-4821").id == pat.id
        assert services.cardholder_for_card(db, "12-9000").id == sam.id
        assert services.cardholder_for_card(db, "13-9000") is None
        assert services.cardholder_for_card(db, "remote-unlock") is None

    def test_the_exact_card_wins_over_a_bare_number(self, db, make):
        make.cardholder("Pat", credentials=["4821"])
        sam = make.cardholder("Sam", credentials=["12-4821"])
        assert services.cardholder_for_card(db, "12-4821") is sam

    @pytest.mark.parametrize(
        "value,ok",
        [("4821", True), ("12-4821", True), ("", False), ("12-", False), ("a-1", False), ("1-2-3", False), ("visitor", False)],
    )
    def test_credential_value_shape(self, value, ok):
        assert services.is_valid_credential_value(value) is ok
