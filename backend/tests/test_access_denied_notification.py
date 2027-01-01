"""notifications.access_denied(): a denied swipe's email should say who
the card belongs to when it resolves to a known cardholder, even an
inactive one - the owner's ask 2026-10-19, so a denial by someone already
deactivated (see cardholder_provisioning.py's "inactive" pending kind)
doesn't just look like an unrecognized card."""

import pytest

from app import notifications


@pytest.fixture()
def captured(monkeypatch):
    calls = []
    monkeypatch.setattr(
        notifications, "notify",
        lambda key, subject, lines, cooldown_key=None, camera_url=None: calls.append(lines),
    )
    return calls


def test_unknown_card_has_no_cardholder_line(captured):
    notifications.access_denied("Front Door", "12-4821", "not on allow-list")
    assert not any(line.startswith("Cardholder:") for line in captured[0])


def test_known_active_cardholder_is_named(captured):
    notifications.access_denied("Front Door", "12-4821", "not on allow-list", cardholder_name="Pat Doe")
    assert "Cardholder: Pat Doe" in captured[0]


def test_known_inactive_cardholder_is_flagged_as_such(captured):
    notifications.access_denied(
        "Front Door", "12-4821", "not on allow-list",
        cardholder_name="Pat Doe", cardholder_inactive=True,
    )
    assert "Cardholder: Pat Doe (marked inactive)" in captured[0]
