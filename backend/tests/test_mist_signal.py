import datetime

from app import models, services
from app.routers import mist as mist_router
from app.routers.controller import AP_SIGNAL_MAX_AGE_S, ap_signal_for_poll


def test_ap_signal_sent_only_while_recent():
    now = datetime.datetime(2026, 10, 14, 12, 0, 0)
    c = models.Controller(mac_address="AA:BB:CC:DD:EE:01")
    assert ap_signal_for_poll(c, now) == (None, None)
    c.mist_rssi_dbm = -71
    c.mist_rssi_at = now - datetime.timedelta(seconds=90)
    assert ap_signal_for_poll(c, now) == (-71, 90)
    c.mist_rssi_at = now - datetime.timedelta(seconds=AP_SIGNAL_MAX_AGE_S + 1)
    assert ap_signal_for_poll(c, now) == (None, None)


def test_sync_stores_how_the_ap_hears_each_controller(db, monkeypatch):
    db.add(models.MistSettings(id=1, org_id="org", api_key="key"))
    db.add(models.Controller(mac_address="02:CC:DD:1B:27:30"))
    db.add(models.Controller(mac_address="02:CC:DD:1B:2E:24"))
    db.commit()
    seen = datetime.datetime(2026, 10, 14, 12, 0, 0)
    monkeypatch.setattr(mist_router, "fetch_client_ap_macs", lambda org, key: {
        "02ccdd1b2730": ("02aabbecf08a", seen, "site-1"),
        "02ccdd1b2e24": ("02aabbecf666", seen, "site-1"),
    })
    monkeypatch.setattr(mist_router, "fetch_ap_names", lambda org, key: {"02aabbecf08a": "gym-right"})
    calls = []

    def fake_signal(site_id, key):
        calls.append(site_id)
        return {"02ccdd1b2730": (-75, seen)}

    monkeypatch.setattr(mist_router, "fetch_site_client_signal", fake_signal)
    monkeypatch.setattr(services, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    services._mist_sync_tick()
    assert calls == ["site-1"]
    baseball = db.query(models.Controller).filter_by(mac_address="02:CC:DD:1B:27:30").one()
    gym = db.query(models.Controller).filter_by(mac_address="02:CC:DD:1B:2E:24").one()
    assert (baseball.mist_rssi_dbm, baseball.mist_rssi_at, baseball.mist_ap_name) == (-75, seen, "gym-right")
    assert gym.mist_rssi_dbm is None and gym.mist_ap_name == "02aabbecf666"
