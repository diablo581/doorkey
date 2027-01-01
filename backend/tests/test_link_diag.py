"""Link diagnostics (2026-11-30): the board's own log of Wi-Fi/broker drops
and AP scans on doors/<slug>/diag, Mist's client events, and the per-controller
view that shows both."""

import datetime
import json

from app import link_diag, models, mqtt_auth, mqtt_client
from app.clock import utcnow
from app.routers import admin as admin_router


def _setup(db, make, monkeypatch):
    door = make.door("annex")
    controller = make.controller(door=door)
    db.commit()
    monkeypatch.setattr(mqtt_client, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    return controller


def test_device_log_entries_are_stored_with_their_reason(db, make, monkeypatch):
    controller = _setup(db, make, monkeypatch)
    payload = {
        "log": [
            {"k": 1, "c": 15, "n": 3, "ago": 120, "b": "02AABBF21C92", "r": -71},
            {"k": 3, "c": -4, "n": 1, "ago": 60, "r": -70},
            {"k": 6, "c": 1, "n": 1, "ago": 30, "b": "02aabbf246e8", "r": -74, "ch": 11},
            {"k": 8, "c": 0, "n": 1, "ago": 20},
            {"k": 99, "c": 0},  # unknown kind - ignored
        ],
        "dropped": 2,
    }
    before = utcnow()
    mqtt_client._on_diag_message("annex", json.dumps(payload))
    rows = db.query(models.ControllerLinkLog).order_by(models.ControllerLinkLog.occurred_at).all()
    kinds = [r.kind for r in rows]
    assert kinds == ["wifi_lost", "mqtt_lost", "roam", "radio_restart", "log_overflow"]
    lost = rows[0]
    assert lost.detail == "Wi-Fi lost: 4-way handshake timeout (15)"
    assert lost.count == 3 and lost.bssid == "02aabbf21c92" and lost.rssi == -71
    assert before - datetime.timedelta(seconds=125) <= lost.occurred_at <= utcnow() - datetime.timedelta(seconds=115)
    assert "keepalive timeout" in rows[1].detail
    assert rows[2].detail == "Moved to another AP (repeated drops on the previous AP), channel 11"
    assert rows[3].detail == "Wi-Fi stayed down; restarted the radio"
    assert all(r.controller_id == controller.id and r.source == "device" for r in rows)


def test_a_scan_replaces_the_stored_one(db, make, monkeypatch):
    controller = _setup(db, make, monkeypatch)
    scan = {
        "scan": {
            "ago": 5,
            "why": "survey",
            "cur": "02aabbf21c92",
            "cur_rssi": -70,
            "aps": [
                {"b": "02aabbf21c92", "r": -70, "ch": 1},
                {"b": "02aabbf246e8", "r": -76, "ch": 11},
                {"b": "nonsense", "r": -50, "ch": 6},
            ],
        }
    }
    mqtt_client._on_diag_message("annex", json.dumps(scan))
    db.refresh(controller)
    stored = json.loads(controller.wifi_scan)
    assert [ap["b"] for ap in stored["aps"]] == ["02aabbf21c92", "02aabbf246e8"]
    assert stored["cur"] == "02aabbf21c92" and controller.wifi_scan_at is not None


def test_garbage_and_unknown_doors_are_ignored(db, make, monkeypatch):
    _setup(db, make, monkeypatch)
    mqtt_client._on_diag_message("annex", "not json")
    mqtt_client._on_diag_message("annex", "[1, 2]")
    mqtt_client._on_diag_message("nowhere", json.dumps({"log": [{"k": 1, "c": 15}]}))
    assert db.query(models.ControllerLinkLog).count() == 0


def test_heartbeat_records_the_joined_ap(db, make, monkeypatch):
    controller = _setup(db, make, monkeypatch)
    mqtt_client._on_heartbeat_message("annex", '{"rssi": -70, "bssid": "02aabbf21c92", "ch": 1}')
    db.refresh(controller)
    assert (controller.wifi_bssid, controller.wifi_channel) == ("02aabbf21c92", 1)


def test_mist_events_are_not_stored_twice(db, make):
    controller = make.controller(door=make.door("annex"))
    db.commit()
    at = datetime.datetime(2026, 11, 30, 13, 11, 6)
    events = [
        {"at": at, "type": "CLIENT_DEAUTHENTICATION", "ap": "02aabbecde65", "rssi": -93, "text": "Reason code 16"},
        {"at": at, "type": "CLIENT_DEAUTHENTICATION", "ap": "02aabbecde65", "rssi": -93, "text": "Reason code 16"},
    ]
    assert link_diag.store_mist_events(db, controller, events) == 1
    db.commit()
    assert link_diag.store_mist_events(db, controller, events) == 0
    assert db.query(models.ControllerLinkLog).filter_by(source="mist").count() == 1


def test_bssids_are_named_from_the_ap_radio_table():
    link_diag.set_radio_names({"02aabbf246e0": "Tc-annex", "02aabbf21c90": "TC-cafeteria"})
    assert link_diag.ap_name_for_bssid("02aabbf246e8") == "Tc-annex"
    assert link_diag.ap_name_for_bssid("02aabbf21c92") == "TC-cafeteria"
    assert link_diag.ap_name_for_bssid("02aabbf246f0") is None  # past the radio's block of 16
    assert link_diag.ap_name_for_bssid(None) is None


def test_old_entries_are_pruned(db, make):
    controller = make.controller(door=make.door("annex"))
    old = utcnow() - datetime.timedelta(days=link_diag.LINK_LOG_KEEP_DAYS + 1)
    db.add(models.ControllerLinkLog(controller_id=controller.id, occurred_at=old, source="device", kind="wifi_lost"))
    db.add(models.ControllerLinkLog(controller_id=controller.id, occurred_at=utcnow(), source="device", kind="wifi_lost"))
    db.commit()
    link_diag.prune(db)
    db.commit()
    assert db.query(models.ControllerLinkLog).count() == 1


def test_the_diagnostics_view_combines_scan_and_log(db, make, monkeypatch):
    controller = _setup(db, make, monkeypatch)
    link_diag.set_radio_names({"02aabbf246e0": "Tc-annex"})
    controller.wifi_scan = json.dumps(
        {"why": "survey", "cur": "02aabbf21c92", "cur_rssi": -70,
         "aps": [{"b": "02aabbf21c92", "r": -70, "ch": 1}, {"b": "02aabbf246e8", "r": -76, "ch": 11}]}
    )
    db.add(models.ControllerLinkLog(controller_id=controller.id, occurred_at=utcnow(), source="device",
                                    kind="wifi_lost", detail="Wi-Fi lost", bssid="02aabbf246e8"))
    db.commit()
    out = admin_router.controller_link_diagnostics(controller.id, db=db)
    assert out["scan"]["aps"][0]["current"] is True
    assert out["scan"]["aps"][1]["name"] == "Tc-annex"
    assert out["log"][0]["ap"] == "Tc-annex"


def test_controllers_may_publish_their_own_diag_topic(db, make):
    controller = make.controller(door=make.door("annex"))
    db.commit()
    _passwd, acl = mqtt_auth.render(db)
    assert "topic write doors/annex/diag" in acl
    assert controller.id


class _Resp:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


def test_a_crash_report_is_stored_and_symbolized(db, make, monkeypatch):
    controller = _setup(db, make, monkeypatch)
    started = []
    monkeypatch.setattr(mqtt_client._crash_pool, "submit", lambda target, *args: started.append((target, args)))
    crash = {"crash": {"task": "netTask", "pc": 0x400D1234, "cause": 28, "vaddr": 0, "sha": "ff1736a81113dbaf",
                       "bt": [0x400D1234, 0x400D5678]}}
    mqtt_client._on_diag_message("annex", json.dumps(crash))
    row = db.query(models.ControllerLinkLog).filter_by(kind="crash").one()
    assert row.controller_id == controller.id
    assert row.detail.startswith('Crashed in task "netTask" at 0x400d1234: load from a prohibited address')
    assert "Build unknown (ELF ff1736a81113dbaf)" in row.detail
    assert len(started) == 1

    sent = {}

    def fake_post(url, json, timeout):
        sent.update(json)
        return _Resp(200, {"version": "20261110160108", "lines": ["0x400d1234: loop() at main.cpp:10"]})

    monkeypatch.setattr(link_diag.httpx, "post", fake_post)
    monkeypatch.setattr(link_diag, "SessionLocal", lambda: db)
    target, args = started[0]
    target(*args)
    db.refresh(row)
    assert sent["addresses"] == [0x400D1234, 0x400D1234, 0x400D5678]
    assert "Symbols from build 20261110160108" in row.detail and "main.cpp:10" in row.detail


def test_a_crash_with_no_symbols_keeps_the_addresses(db, make, monkeypatch):
    controller = _setup(db, make, monkeypatch)
    row = models.ControllerLinkLog(controller_id=controller.id, occurred_at=utcnow(), source="device",
                                   kind="crash", detail="Crashed")
    db.add(row)
    db.commit()
    monkeypatch.setattr(link_diag.httpx, "post", lambda url, json, timeout: _Resp(404, {}))
    monkeypatch.setattr(link_diag, "SessionLocal", lambda: db)
    link_diag.symbolize_crash_row(row.id, {"pc": 0x400D0001, "bt": []})
    db.refresh(row)
    assert "No symbols for this build; addresses: 0x400d0001" in row.detail
