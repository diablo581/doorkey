import datetime
import re

import pytest
from fastapi import HTTPException

from app import models, mqtt_client, notifications, schemas
from app.clock import utcnow
from app.routers import admin, cardholder_provisioning as cp, gui_auth


# ---- holds started outside the GUI ----

@pytest.fixture()
def holds(monkeypatch):
    """Commands sent, as (slug, active)."""
    sent = []
    monkeypatch.setattr(mqtt_client, "set_hold_open", lambda slug, on: sent.append((slug, on)))
    monkeypatch.setattr(mqtt_client, "_own_holds", {})
    return sent


def test_a_hold_from_home_assistant_is_kept_and_released(db, make, holds):
    door = make.door()
    db.commit()
    mqtt_client._on_hold_command("front", "ON")
    db.refresh(door)
    assert holds == [("front", True)] and door.hold_until > utcnow() + datetime.timedelta(hours=7)
    mqtt_client._on_hold_command("front", "OFF")
    db.refresh(door)
    assert holds[-1] == ("front", False) and door.hold_until is None


def test_a_timed_hold_keeps_its_end(db, make, holds):
    until = utcnow() + datetime.timedelta(minutes=5)
    door = make.door(hold_until=until)
    db.commit()
    mqtt_client._on_hold_command("front", "ON")
    db.refresh(door)
    assert door.hold_until == until and not holds


def test_a_locked_down_door_is_not_held(db, make, holds):
    door = make.door(lockdown_until=utcnow() + datetime.timedelta(minutes=5))
    db.commit()
    mqtt_client._on_hold_command("front", "ON")
    db.refresh(door)
    assert door.hold_until is None and not holds


def test_our_own_command_coming_back_is_not_a_new_hold(db, make, holds):
    """Held and released in the GUI before the broker returned the first."""
    door = make.door()
    db.commit()
    mqtt_client._own_holds["front"] = [("ON", mqtt_client.time.monotonic()), ("OFF", mqtt_client.time.monotonic())]
    mqtt_client._on_hold_command("front", "ON")
    mqtt_client._on_hold_command("front", "OFF")
    db.refresh(door)
    assert door.hold_until is None and not holds


# ---- accounts ----

def _flags(email):
    return schemas.NotificationFlagsIn(**{
        name: False for name in schemas.NotificationFlagsIn.model_fields if name != "email"}, email=email)


def test_changing_the_email_kills_the_old_link(db, make):
    account = make.account("sam", "approver")
    account.email, account.invite_token_hash = "old@test.org", gui_auth._token_hash("tok")
    account.invite_expires_at = utcnow() + datetime.timedelta(hours=1)
    db.commit()
    gui_auth.set_account_notifications(account.id, _flags("OLD@test.org"), db=db, actor="t")
    assert gui_auth._account_for_invite(db, "tok") is account
    gui_auth.set_account_notifications(account.id, _flags("new@test.org"), db=db, actor="t")
    with pytest.raises(HTTPException):
        gui_auth._account_for_invite(db, "tok")


def test_an_admin_who_never_set_a_password_is_not_a_spare_admin(db, make):
    admin_account, invited = make.account("a", "admin"), make.account("b", "admin")
    gui_auth._set_unusable_password(invited)
    db.commit()
    with pytest.raises(HTTPException):
        gui_auth._require_another_active_admin(db, admin_account)
    gui_auth._set_password(invited, "correct horse")
    db.commit()
    gui_auth.login(schemas.GuiLoginIn(username="b", password="correct horse"), db=db)
    gui_auth._require_another_active_admin(db, admin_account)


def test_password_and_username_have_a_maximum(db):
    with pytest.raises(HTTPException):
        gui_auth._check_password_length("x" * 201)
    with pytest.raises(HTTPException) as e:
        gui_auth.create_account(
            schemas.GuiAccountCreateIn(username="x" * 65, role="monitor", password="long enough"), db=db, actor="t")
    assert "username" in e.value.detail


def test_approver_cannot_probe_card_numbers(db):
    with pytest.raises(HTTPException) as e:
        admin.list_events(card_number="48", db=db, role="approver")
    assert e.value.status_code == 403
    assert admin.list_events(card_number="48", db=db, role="monitor") == []


# ---- people feed ----

def test_feed_secret_is_never_sent_back_and_blank_keeps_it(db):
    def save(secret):
        return cp.update_settings(schemas.CardholderProvisioningSettingsIn(
            server_url="https://x", consumer_key="k", consumer_secret=secret), db=db, actor="t")
    assert "hush" not in save("hush").model_dump_json()
    out = save("")
    assert out.consumer_secret_set and cp._get_settings(db).consumer_secret == "hush"


def test_a_dismissed_change_survives_a_renamed_location(db, make, monkeypatch):
    cp.update_settings(schemas.CardholderProvisioningSettingsIn(
        server_url="https://x", consumer_key="k", consumer_secret="s"), db=db, actor="t")
    make.cardholder("Pat Doe", idauto_id="p1", provisioning_location_codes="0001")
    title = models.JobCodeTitle(job_code="10", title="Cook")
    db.add(title)
    db.commit()
    record = {"idautoID": "p1", "givenName": "Pat", "sn": "Doe", "idautoPersonJobCode": "10"}
    monkeypatch.setattr(cp, "_call_feed", lambda settings, since: [record])
    pending = db.query(models.ProvisioningPending)
    assert cp.run_check(db).ok and "Cook" in pending.one().detail
    cp.dismiss_pending(pending.one().id, db=db, actor="t")
    title.title = "Kitchen"
    db.commit()
    cp.run_check(db)
    assert pending.count() == 0
    record["idautoPersonJobCode"] = "11"
    cp.run_check(db)
    assert pending.count() == 1


# ---- email ----

def test_lockdown_email_goes_first_even_when_full(monkeypatch):
    monkeypatch.setattr(notifications, "_queue", notifications.queue.PriorityQueue())
    monkeypatch.setattr(notifications, "MAX_QUEUED", 2)
    for n in range(3):
        notifications.door_propped(f"Door {n}")
    notifications.lockdown_started("HS", 5, 3, "t")
    order = [notifications._queue.get()[2].subject for _ in range(notifications._queue.qsize())]
    assert len(order) == 3 and "LOCKDOWN" in order[0]
    assert re.findall(r"Door \d", "".join(order)) == ["Door 0", "Door 1"]


def test_door_label_has_the_building():
    assert models.Door(name="Main Entrance", location="HS").label == "HS Main Entrance"
    assert models.Door(name="Main Entrance", location=" ").label == "Main Entrance"
