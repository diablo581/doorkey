"""Regression tests for the sign-in, device and broker fixes of the
2026-12-19 audit."""

import datetime
import math
import os
import subprocess
import sys

import httpx
import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app import auth, models, mqtt_client, notifications, schemas
from app.clock import utcnow
from app.routers import controller as controller_router
from app.routers import firmware, gui_auth, sso
from test_controller_health import _controller, _report
from test_sso import _fragment, _start, provider  # noqa: F401

# Taken before conftest's no_mqtt fixture replaces them.
real_unlock = mqtt_client.trigger_momentary_unlock
real_restart = mqtt_client.restart_controller


def test_unlock_and_restart_are_never_kept_for_a_later_reconnect():
    """With the broker down, paho stores a QoS 1 publish and sends it when the
    broker returns: the door would open long after the click."""
    assert not mqtt_client.is_connected()
    assert real_unlock("late-door") is False
    assert real_restart("late-door") is False
    assert not [m for m in mqtt_client._client._out_messages.values() if "late-door" in m.topic]


def _account(db, **kw):
    account = models.GuiAccount(username="pat", role="admin", active=True, password_salt="", password_hash="", **kw)
    gui_auth._set_password(account, "correct horse")
    db.add(account)
    db.commit()
    return account


def test_deactivation_during_a_sign_in_leaves_no_session(db, monkeypatch):
    account = _account(db)
    create = auth.create_session

    def deactivated_meanwhile(acct):
        token = create(acct)
        db.query(models.GuiAccount).filter_by(id=account.id).update({"active": False}, synchronize_session=False)
        return token

    monkeypatch.setattr(auth, "create_session", deactivated_meanwhile)
    with pytest.raises(HTTPException) as exc:
        gui_auth.login(schemas.GuiLoginIn(username="pat", password="correct horse"), db=db)
    assert exc.value.status_code == 401
    assert auth._sessions == {}


def test_sessions_are_dropped_after_the_change_is_committed(db, make, monkeypatch):
    _account(db)
    other = make.account("other", "approver")
    db.commit()
    dirty = []
    monkeypatch.setattr(auth, "drop_sessions_for_account", lambda *a, **k: dirty.append(db.in_transaction()))
    gui_auth.update_account(other.id, schemas.GuiAccountUpdateIn(active=False), x_gui_session="", db=db, actor="t")
    assert dirty == [False]


def test_api_key_password_reset_cancels_an_emailed_link(db):
    account = models.GuiAccount(
        username="admin", role="admin", active=True, password_salt="s", password_hash="h",
        invite_token_hash=gui_auth._token_hash("tok"), invite_expires_at=utcnow() + datetime.timedelta(hours=1),
    )
    db.add(account)
    db.commit()
    gui_auth.set_password(schemas.GuiPasswordIn(password="longenough"), db=db, actor="t")
    with pytest.raises(HTTPException):
        gui_auth.invite_info(schemas.GuiInviteTokenIn(token="tok"), db=db)


def test_personal_google_account_under_a_district_address_is_refused(db, make, provider):  # noqa: F811
    make.account("pat", "admin").email = "pat@district.org"
    db.flush()
    provider.claims = {"hd": None}
    state = _start(db, provider)
    resp = sso.callback(code="abc", state=state, dk_sso_state=state, db=db)
    assert _fragment(resp) == "sso_error=wrong_domain"


def test_unfinished_sso_sign_ins_are_bounded(db, provider, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sso, "MAX_PENDING", 3)
    for _ in range(10):
        state = _start(db, provider)
    assert len(sso._pending) == 3 and state in sso._pending


def test_non_ascii_state_cookie_is_an_ordinary_failure(db, provider):  # noqa: F811
    state = _start(db, provider)
    resp = sso.callback(code="abc", state=state, dk_sso_state="\u00e9", db=db)
    assert _fragment(resp).startswith("sso_error=")


@pytest.mark.parametrize("key, module", [("ADMIN_API_KEY", "app.auth"), ("PROVISION_KEY", "app.routers.provision")])
def test_blank_key_refuses_to_start(key, module):
    """A blank key would match a request that sends no key at all."""
    result = subprocess.run([sys.executable, "-c", f"import {module}"], env={**os.environ, key: " "},
                            capture_output=True, text=True)
    assert result.returncode != 0 and key in result.stderr


def test_out_of_range_health_headers_are_ignored(db):
    _controller(db)
    controller = _report(db, x_wifi_tx_power_dbm="15.0", x_free_heap="1000")
    for bad in ("nan", "inf", "1e9"):
        controller = _report(db, x_wifi_tx_power_dbm=bad, x_free_heap="99999999999")
        assert math.isclose(controller.wifi_tx_power_dbm, 15.0)
        assert controller.free_heap_bytes == 1000


def test_file_served_matches_the_build_offered(db, tmp_path, monkeypatch):
    released, candidate = tmp_path / "firmware-1.bin", tmp_path / "firmware-2.bin"
    released.write_bytes(b"released")
    candidate.write_bytes(b"candidate")
    monkeypatch.setattr(controller_router, "OTA_DIR", str(tmp_path))
    board = _controller(db)
    board.ota_channel = "candidate"
    settings = models.FirmwareSettings(id=1, latest_version="1", latest_sha256="r")
    db.add(settings)
    db.commit()
    assert controller_router._firmware_offer(settings, board)[1] == "r"
    assert controller_router.get_firmware_bin(controller=board, range_header="", db=db).path == str(released)
    settings.candidate_version, settings.candidate_sha256 = "2", "c"
    db.commit()
    assert controller_router.get_firmware_bin(controller=board, range_header="", db=db).path == str(candidate)


def test_event_times_are_naive_utc_and_never_far_in_the_future():
    tz = datetime.timezone(datetime.timedelta(hours=-5))
    assert controller_router._trusted_occurred_at(
        datetime.datetime(2026, 1, 1, 7, tzinfo=tz)) == datetime.datetime(2026, 1, 1, 12)
    future = controller_router._trusted_occurred_at(datetime.datetime(2090, 1, 1, tzinfo=datetime.timezone.utc))
    assert abs((future - utcnow()).total_seconds()) < 5


def test_denied_email_says_the_card_was_reported_lost(db, make, monkeypatch):
    door = make.door()
    board = make.controller(door=door)
    make.credential(make.cardholder(), "4821", is_lost=True)
    db.commit()
    details = []
    monkeypatch.setattr(notifications, "access_denied", lambda d, c, detail, **k: details.append(detail))
    event = schemas.EventIn(device_event_id="1", card_number="12-4821", granted=False, occurred_at=utcnow())
    controller_router.post_events(schemas.EventBatchIn(events=[event]), controller=board, db=db)
    assert details == ["lost_credential"]


def test_promote_stops_when_the_fleet_check_cannot_run(db, monkeypatch):
    monkeypatch.setattr(firmware.httpx, "get", lambda *a, **k: httpx.Response(500, json={"detail": "boom"}))
    monkeypatch.setattr(firmware.httpx, "post", lambda *a, **k: pytest.fail("promoted without the fleet check"))
    with pytest.raises(HTTPException) as exc:
        firmware.signing_key_promote_rotation(force=False, actor="t", db=db)
    assert exc.value.status_code == 502


PUBLIC = {
    "/health", "/api/gui/status", "/api/gui/login", "/api/gui/logout", "/api/gui/invite-info",
    "/api/gui/accept-invite", "/api/gui/sso/start", "/api/gui/sso/callback", "/api/gui/sso/exchange",
}
GATES = {
    "require_admin", "require_admin_cookie_ok", "require_reader", "require_viewer", "require_admin_or_approver",
    "require_gui_session", "require_provision_key", "authenticate_controller",
}


def test_every_route_has_a_gate_and_read_roles_never_reach_a_mutation():
    from app.main import app

    def calls(dependant):
        for sub in dependant.dependencies:
            yield getattr(sub.call, "__name__", "")
            yield from calls(sub)

    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        gates = set(calls(route.dependant)) & GATES
        assert gates or route.path in PUBLIC, route.path
        if route.methods != {"GET"}:
            assert not gates & {"require_reader", "require_viewer"}, route.path
