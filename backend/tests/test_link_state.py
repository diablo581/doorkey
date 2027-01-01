"""When a controller counts as online, unstable or offline."""

import datetime

from app import link_state, models, mqtt_client
from app.clock import utcnow

NOW = datetime.datetime(2026, 10, 9, 12, 0, 0)


def ago(seconds):
    return NOW - datetime.timedelta(seconds=seconds)


def state(status="online", since=None, connects=0, last_seen=None, last_heartbeat=None):
    return link_state.compute(status, since, connects, last_seen, last_heartbeat, NOW)[0]


def test_broker_offline_is_offline_whatever_else_is_known():
    assert state(status="offline", last_seen=ago(5), last_heartbeat=ago(5)) == "offline"
    assert state(status=None) == "offline"


def test_a_login_alone_is_not_online():
    assert state(since=ago(30)) == "pending"
    assert state(since=ago(600)) == "unstable"


def test_a_request_from_before_the_connect_is_not_proof():
    assert state(since=ago(600), last_seen=ago(900)) == "unstable"


def test_a_request_after_the_connect_makes_it_online():
    assert state(since=ago(600), last_seen=ago(590)) == "online"


def test_old_firmware_stays_online_between_twenty_minute_polls():
    assert state(since=ago(7200), last_seen=ago(1300)) == "online"
    assert state(since=ago(7200), last_seen=ago(1600)) == "unstable"


def test_heartbeat_firmware_is_held_to_the_short_window():
    assert state(since=ago(7200), last_seen=ago(600), last_heartbeat=ago(60)) == "online"
    assert state(since=ago(7200), last_seen=ago(600), last_heartbeat=ago(200)) == "unstable"


def test_a_recent_request_covers_a_missed_heartbeat():
    assert state(since=ago(7200), last_seen=ago(20), last_heartbeat=ago(200)) == "online"


def test_repeated_reconnects_are_unstable_even_with_proof():
    assert state(since=ago(60), connects=4, last_seen=ago(10)) == "unstable"
    assert state(since=ago(60), connects=3, last_seen=ago(10)) == "online"


def test_unknown_connect_time_goes_by_freshness_alone():
    assert state(since=None, last_seen=ago(600)) == "online"
    assert state(since=None, last_seen=ago(3000)) == "unstable"
    assert state(since=None, last_seen=ago(600), last_heartbeat=ago(3000)) == "online"


def _claimed_controller(db, make):
    door = make.door(slug="gym")
    controller = models.Controller(mac_address="AA:BB:CC:00:00:01", api_key="k")
    controller.relays = [models.ControllerRelay(relay_index=0, door_id=door.id)]
    db.add(controller)
    db.commit()
    return controller, door


def test_heartbeat_updates_the_controller(db, make, monkeypatch):
    controller, door = _claimed_controller(db, make)
    monkeypatch.setattr(mqtt_client, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    mqtt_client._on_heartbeat_message("gym", '{"rssi": -61, "up": 120, "heap": 150000, "blk": 90000, "q": 0}')
    db.refresh(controller)
    assert controller.last_heartbeat_at is not None
    assert (controller.wifi_rssi_dbm, controller.uptime_seconds, controller.queued_event_bytes) == (-61, 120, 0)


def test_heartbeat_ignores_bad_values_and_unknown_doors(db, make, monkeypatch):
    controller, door = _claimed_controller(db, make)
    monkeypatch.setattr(mqtt_client, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    mqtt_client._on_heartbeat_message("gym", '{"rssi": 0, "up": "x", "heap": true}')
    mqtt_client._on_heartbeat_message("gym", "not json")
    mqtt_client._on_heartbeat_message("nowhere", '{"rssi": -50}')
    db.refresh(controller)
    assert controller.wifi_rssi_dbm is None and controller.uptime_seconds is None


def _track(recorded="online"):
    return link_state._Track(recorded, None, False, NOW)


def run(track, timeline, grace_s=600):
    """timeline: (seconds from NOW, reachable, broker connect time or None)."""
    out = []
    for t, reachable, since in timeline:
        for event in link_state.step(track, reachable, None, since, NOW + datetime.timedelta(seconds=t), grace_s):
            out.append((t, event[0], event[1]))
    return out


def test_a_short_drop_records_nothing():
    track = _track()
    assert run(track, [(0, True, None), (15, False, None), (300, False, None), (315, True, None)]) == []
    assert len(track.drops) == 1


def test_offline_only_after_the_grace_period_then_back_with_its_length():
    events = run(_track(), [(0, True, None), (15, False, None), (600, False, None),
                            (615, False, None), (1515, True, None)])
    assert [(t, kind) for t, kind, _ in events] == [(615, "offline"), (1515, "online")]
    assert events[0][2] == "unreachable for 10 min"
    assert events[1][2] == "back after 25 min"


def test_three_short_drops_in_an_hour_are_one_unstable_row_then_stable_after_a_quiet_hour():
    timeline = []
    for start in (0, 600, 1200, 1800):
        timeline += [(start, True, None), (start + 15, False, None), (start + 60, True, None)]
    timeline += [(1860 + 3500, True, None), (1860 + 3700, True, None)]
    events = run(_track(), timeline)
    assert [kind for _, kind, _ in events] == ["unstable", "stable"]
    assert events[0][0] == 1260 and events[0][2].startswith("dropped 3 times")
    assert events[1][0] == 1860 + 3700


def test_a_reconnect_between_two_checks_still_counts_as_a_drop():
    t0 = NOW
    track = _track()
    timeline = [(0, True, t0)]
    for i in range(1, 4):
        timeline.append((i * 60, True, t0 + datetime.timedelta(seconds=i * 60 - 5)))
    assert [kind for _, kind, _ in run(track, timeline)] == ["unstable"]


def test_drops_spread_over_more_than_an_hour_are_not_unstable():
    timeline = []
    for start in (0, 2000, 4000, 6000):
        timeline += [(start, True, None), (start + 15, False, None), (start + 60, True, None)]
    assert run(_track(), timeline) == []


def test_restart_during_an_outage_picks_up_from_the_events_tab(db, make, monkeypatch):
    controller, door = _claimed_controller(db, make)
    db.add(models.ControllerEvent(door_id=door.id, event_type="offline",
                                  occurred_at=utcnow() - datetime.timedelta(minutes=30)))
    db.commit()
    track = link_state._new_track(db, door.id, reachable=False, now=utcnow())
    assert track.recorded == "offline" and track.down_since is not None
    events = link_state.step(track, True, None, None, utcnow(), 600)
    assert [e[0] for e in events] == ["online"] and events[0][1].startswith("back after 3")


def test_tick_records_offline_after_grace_and_emails_it(db, make, monkeypatch):
    controller, door = _claimed_controller(db, make)
    monkeypatch.setattr(link_state, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    monkeypatch.setattr(mqtt_client, "is_connected", lambda: True)
    link_state._tracks.clear()
    clock = {"now": utcnow()}
    monkeypatch.setattr(link_state, "utcnow", lambda: clock["now"])
    current = {"status": ("online", None, 0)}
    monkeypatch.setattr(mqtt_client, "link_status", lambda slug: current["status"])
    notified = []
    monkeypatch.setattr(link_state.notifications, "door_status_changed", lambda *a: notified.append(a[2]))

    controller.last_seen = clock["now"]
    db.commit()
    link_state._tick()
    current["status"] = ("offline", None, 0)
    for minutes in (1, 5, 9):
        clock["now"] += datetime.timedelta(minutes=minutes if minutes == 1 else 4)
        link_state._tick()
    assert db.query(models.ControllerEvent).count() == 0
    clock["now"] += datetime.timedelta(minutes=2)
    link_state._tick()
    link_state._tick()
    assert [e.event_type for e in db.query(models.ControllerEvent).all()] == ["offline"]
    assert notified == ["offline"]

    current["status"] = ("online", None, 0)
    controller.last_seen = clock["now"]
    db.commit()
    link_state._tick()
    assert [e.event_type for e in db.query(models.ControllerEvent).order_by(models.ControllerEvent.id)] == ["offline", "online"]
    assert notified == ["offline", "online"]
