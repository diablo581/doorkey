"""Lost-badge handling (2026-10-27): Credential.is_lost keeps the
credential attached to its cardholder but pulls it out of every door's
allow-list, and any scan of it - granted or denied - always emails
whoever opted into notify_lost_credential, regardless of the generic
notify_blocked setting. See models.Credential.is_lost's own comment."""


from app import models, notifications, schemas, services
from app.clock import utcnow
from app.routers import admin
from app.routers import controller as controller_router


class TestComputeAllowlistLost:
    def test_lost_credential_is_excluded(self, db, make):
        door = make.door()
        person = make.cardholder("Pat", doors=[door])
        make.credential(person, "4821", is_lost=True)
        assert services.compute_allowlist(db, door) == []

    def test_other_credentials_are_unaffected(self, db, make):
        door = make.door()
        person = make.cardholder("Pat", doors=[door])
        make.credential(person, "4821", is_lost=True)
        make.credential(person, "9000")
        assert services.compute_allowlist(db, door) == ["9000"]


def test_marking_a_badge_lost_deletes_only_its_matching_pin(db, make):
    door = make.door()
    person = make.cardholder("Pat", doors=[door])
    badge = make.credential(person, "12-4821")
    make.credential(person, "99-4821", type="pin")
    make.credential(person, "99-7000", type="pin")
    db.commit()
    admin.set_credential_lost(person.id, badge.id, schemas.CredentialLostIn(is_lost=True), db=db, actor="t")
    assert services.compute_allowlist(db, door) == ["99-7000"]
    assert {c.value for c in person.credentials} == {"12-4821", "99-7000"}
    # finding the badge again brings back the badge, not the PIN
    admin.set_credential_lost(person.id, badge.id, schemas.CredentialLostIn(is_lost=False), db=db, actor="t")
    assert services.compute_allowlist(db, door) == ["12-4821", "99-7000"]


class TestLostCredentialForCard:
    def test_finds_exact_match(self, db, make):
        person = make.cardholder("Pat")
        make.credential(person, "12-4821", is_lost=True)
        found = services.lost_credential_for_card(db, "12-4821")
        assert found is not None and found.cardholder_id == person.id

    def test_finds_lenient_bare_number_match(self, db, make):
        person = make.cardholder("Pat")
        make.credential(person, "4821", is_lost=True)
        found = services.lost_credential_for_card(db, "12-4821")
        assert found is not None and found.cardholder_id == person.id

    def test_none_for_an_ordinary_credential(self, db, make):
        person = make.cardholder("Pat")
        make.credential(person, "12-4821")
        assert services.lost_credential_for_card(db, "12-4821") is None

    def test_none_when_nothing_matches(self, db, make):
        assert services.lost_credential_for_card(db, "12-0000") is None


class TestLostCredentialUsedNotification:
    def _captured(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            notifications, "notify",
            lambda key, subject, lines, cooldown_key=None, camera_url=None: calls.append((key, subject, lines)),
        )
        return calls

    def test_denied_use_says_denied(self, monkeypatch):
        calls = self._captured(monkeypatch)
        notifications.lost_credential_used("Front Door", "12-4821", granted=False, cardholder_name="Pat Doe")
        key, subject, lines = calls[0]
        assert key == "lost_credential_used"
        assert "belongs to Pat Doe" in lines[0]
        assert "denied" in lines[-1]

    def test_granted_use_says_granted(self, monkeypatch):
        calls = self._captured(monkeypatch)
        notifications.lost_credential_used("Front Door", "12-4821", granted=True)
        assert "granted" in calls[0][2][-1]
        assert "belongs to" not in calls[0][2][0]  # no cardholder name given


class TestPostEventsLostCredential:
    def _event(self, card_number, granted, detail=None):
        return schemas.EventIn(
            device_event_id="1-1", card_number=card_number, granted=granted,
            occurred_at=utcnow(), detail=detail,
        )

    def _captured(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            notifications, "lost_credential_used",
            lambda *a, **kw: calls.append((a, kw)),
        )
        return calls

    def test_denied_lost_swipe_is_labeled_and_notifies(self, db, make, monkeypatch):
        door = make.door()
        person = make.cardholder("Pat Doe")
        make.credential(person, "12-4821", is_lost=True)
        controller = make.controller(door=door)
        calls = self._captured(monkeypatch)

        controller_router.post_events(
            schemas.EventBatchIn(events=[self._event("12-4821", granted=False)]), controller=controller, db=db,
        )
        record = db.query(models.AccessEvent).filter_by(door_id=door.id).first()
        assert record.detail == "lost_credential"
        assert len(calls) == 1
        args, kwargs = calls[0]
        assert args[:2] == (door.name, "12-4821")
        assert kwargs["cardholder_name"] == "Pat Doe"

    def test_lockdown_detail_is_not_overwritten(self, db, make, monkeypatch):
        door = make.door()
        person = make.cardholder("Pat Doe")
        make.credential(person, "12-4821", is_lost=True)
        controller = make.controller(door=door)
        self._captured(monkeypatch)

        controller_router.post_events(
            schemas.EventBatchIn(events=[self._event("12-4821", granted=False, detail="lockdown")]),
            controller=controller, db=db,
        )
        record = db.query(models.AccessEvent).filter_by(door_id=door.id).first()
        assert record.detail == "lockdown"

    def test_granted_lost_swipe_still_notifies(self, db, make, monkeypatch):
        """Shouldn't normally happen (compute_allowlist excludes a lost
        credential) but a controller running on a stale cached allow-list
        could still grant one - the notification must fire regardless."""
        door = make.door()
        person = make.cardholder("Pat Doe")
        make.credential(person, "12-4821", is_lost=True)
        controller = make.controller(door=door)
        calls = self._captured(monkeypatch)

        controller_router.post_events(
            schemas.EventBatchIn(events=[self._event("12-4821", granted=True)]), controller=controller, db=db,
        )
        assert len(calls) == 1
        assert calls[0][0][2] is True  # granted positional arg

    def test_ordinary_swipe_never_notifies(self, db, make, monkeypatch):
        door = make.door()
        make.cardholder("Pat Doe", credentials=["12-4821"])
        controller = make.controller(door=door)
        calls = self._captured(monkeypatch)

        controller_router.post_events(
            schemas.EventBatchIn(events=[self._event("12-4821", granted=False)]), controller=controller, db=db,
        )
        assert calls == []
