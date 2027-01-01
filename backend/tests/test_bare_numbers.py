"""A bare card number admits any facility code except cards on file on their own."""

import datetime

from app import models, schemas, services
from app.routers import controller


def _list(db, door):
    c = db.query(models.Controller).filter_by(api_key=f"key-{door.slug}").one()
    out = controller.get_allowlist(controller=c, db=db)
    return out.card_numbers, out.blocked_numbers


def _door(make, slug):
    door = make.door(slug)
    make.controller(mac=f"AA:BB:CC:00:00:{len(slug):02d}", door=door, api_key=f"key-{slug}")
    return door


def test_the_other_persons_card_is_blocked_only_where_they_have_no_access(db, make):
    a, b = _door(make, "a"), _door(make, "bb")
    make.credential(make.cardholder("Bare", doors=[a, b]), "12345")
    make.credential(make.cardholder("Coded", doors=[b]), "2-12345")
    make.credential(make.cardholder("Unrelated", doors=[b]), "2-112345")
    db.commit()
    assert _list(db, a) == (["12345"], ["2-12345"])
    assert _list(db, b) == (["12345", "2-112345", "2-12345"], [])


def test_lost_expired_and_inactive_cards_stay_blocked(db, make):
    door = _door(make, "a")
    make.credential(make.cardholder("Bare", doors=[door]), "12345")
    make.credential(make.cardholder("Lost", doors=[door]), "1-12345", is_lost=True)
    make.credential(make.cardholder("Expired", doors=[door]), "2-12345", expires_at=datetime.date(2020, 1, 1))
    make.credential(make.cardholder("Gone", doors=[door], active=False), "3-12345")
    db.commit()
    assert _list(db, door) == (["12345"], ["1-12345", "2-12345", "3-12345"])


def test_a_list_without_bare_numbers_has_no_exceptions(db, make):
    door = _door(make, "a")
    make.credential(make.cardholder("Coded", doors=[door]), "1-12345")
    make.credential(make.cardholder("Other"), "2-12345")
    db.commit()
    assert _list(db, door) == (["1-12345"], [])


def test_swipes_are_attributed_to_the_exact_card_first(db, make):
    bare, coded = make.cardholder("Bare"), make.cardholder("Coded")
    lost = make.credential(bare, "12345", is_lost=True)
    make.credential(coded, "2-12345")
    db.commit()
    assert services.cardholder_for_card(db, "2-12345") is coded
    assert services.cardholder_for_card(db, "7-12345") is bare
    assert services.lost_credential_for_card(db, "2-12345") is None
    assert services.lost_credential_for_card(db, "7-12345") is lost
    services.record_observed_facility_code(db, "2-12345")
    assert lost.observed_facility_code is None
    services.record_observed_facility_code(db, "7-12345")
    assert lost.observed_facility_code == "7"


def test_schema_default_keeps_old_callers_working():
    assert schemas.AllowlistOut.model_fields["blocked_numbers"].default == []
