"""services.record_observed_facility_code(): a keypad PIN entry always
reports facility code 99 (see firmware's PIN_FACILITY_CODE) - that must
never be recorded as a badge's real facility code, even though a PIN
commonly shares its trailing number with its paired badge (see CLAUDE.md,
"Keypad PIN entry" and the facility-code bug fixed 2026-10-14). Caught
live: typing a PIN right after a lenient badge scan overwrote the
correct, pending facility-code suggestion with "99"."""

from app import models, services


def _cardholder_with_lenient_badge(db, value="54321"):
    ch = models.Cardholder(name="Pat Doe", active=True)
    db.add(ch)
    db.commit()
    db.refresh(ch)
    cred = models.Credential(cardholder_id=ch.id, type="badge", value=value)
    db.add(cred)
    db.commit()
    db.refresh(cred)
    return ch, cred


def test_real_badge_swipe_records_the_facility_code(db):
    _ch, cred = _cardholder_with_lenient_badge(db)
    services.record_observed_facility_code(db, "12-54321")
    db.commit()
    db.refresh(cred)
    assert cred.observed_facility_code == "12"


def test_pin_entry_never_records_facility_99_onto_the_badge(db):
    _ch, cred = _cardholder_with_lenient_badge(db)
    services.record_observed_facility_code(db, "99-54321")
    db.commit()
    db.refresh(cred)
    assert cred.observed_facility_code is None


def test_pin_entry_does_not_clobber_an_already_observed_code(db):
    _ch, cred = _cardholder_with_lenient_badge(db)
    services.record_observed_facility_code(db, "12-54321")
    db.commit()
    services.record_observed_facility_code(db, "99-54321")
    db.commit()
    db.refresh(cred)
    assert cred.observed_facility_code == "12"
