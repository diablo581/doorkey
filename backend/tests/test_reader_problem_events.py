"""A reader read that isn't a credential (D0/D1 swapped, bad read) arrives
as a denied event with a reason; the email spells the reason out."""

from app import notifications


def test_denial_email_explains_a_swapped_reader(monkeypatch):
    sent = {}
    monkeypatch.setattr(notifications, "notify", lambda key, subject, lines, **kw: sent.update(lines=lines))
    notifications.access_denied("ES D", "50-20552", "reader_wires_swapped")
    assert any("D0/D1 wires look swapped" in line for line in sent["lines"])


def test_unknown_reasons_are_shown_as_sent(monkeypatch):
    sent = {}
    monkeypatch.setattr(notifications, "notify", lambda key, subject, lines, **kw: sent.update(lines=lines))
    notifications.access_denied("ES D", "1-2", "something_new")
    assert "Reason: something_new" in sent["lines"]


def test_reader_noise_is_logged_but_never_emailed_or_bookmarked(db, make, monkeypatch):
    from app import models, schemas
    from app.clock import utcnow
    from app.routers import controller as controller_router

    door = make.door()
    controller = make.controller(door=door)
    emails, bookmarks = [], []
    monkeypatch.setattr(notifications, "access_denied", lambda *a, **kw: emails.append(a))
    monkeypatch.setattr(controller_router, "create_denial_bookmark", lambda *a, **kw: bookmarks.append(a))

    def post(dev_id, detail):
        controller_router.post_events(
            schemas.EventBatchIn(events=[schemas.EventIn(
                device_event_id=dev_id, card_number="unreadable 26 bits, raw=0x0",
                granted=False, occurred_at=utcnow(), detail=detail,
            )]),
            controller=controller, db=db,
        )

    post("1-1", "reader_noise_d0")
    assert db.query(models.AccessEvent).filter_by(door_id=door.id, detail="reader_noise_d0").count() == 1
    assert emails == [] and bookmarks == []

    post("1-2", "reader_bad_read")
    assert len(emails) == 1 and len(bookmarks) == 1
