"""list_events() must never hand an approver session a raw card number
(2026-10-19 security audit, MEDIUM #2) - the same policy list_people_lite
already states for a different endpoint. Admin and monitor still see it."""


from app import models
from app.clock import utcnow
from app.routers import admin as admin_router


def _make_event(db, door, card_number="12-4821"):
    event = models.AccessEvent(
        door_id=door.id,
        card_number=card_number,
        granted=True,
        device_event_id="e1",
        occurred_at=utcnow(),
        received_at=utcnow(),
    )
    db.add(event)
    db.commit()
    return event


def test_approver_sees_a_redacted_card_number(db, make):
    door = make.door()
    _make_event(db, door)
    results = admin_router.list_events(db=db, role="approver")
    assert len(results) == 1
    assert results[0].card_number == "(redacted)"


def test_admin_and_monitor_see_the_real_card_number(db, make):
    door = make.door()
    _make_event(db, door)
    for role in ("admin", "monitor"):
        results = admin_router.list_events(db=db, role=role)
        assert results[0].card_number == "12-4821"
