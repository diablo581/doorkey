"""Health headers a controller sends with every authenticated request."""

from app import models
from app.routers.controller import authenticate_controller


def _controller(db):
    controller = models.Controller(mac_address="AA:BB:CC:DD:EE:FF", api_key="k1")
    db.add(controller)
    db.commit()
    return controller


def _report(db, **headers):
    defaults = dict(
        x_api_key="k1", x_firmware_version="", x_last_failed_ota_version="", x_free_heap="",
        x_largest_free_block="", x_uptime_seconds="", x_wifi_hostname="", x_wifi_rssi="", x_reset_reason="",
        x_wifi_tx_power_dbm="", x_wifi_country="",
    )
    defaults.update(headers)
    return authenticate_controller(db=db, **defaults)


def test_signal_and_reset_reason_are_stored(db):
    _controller(db)
    controller = _report(db, x_wifi_rssi="-71", x_reset_reason="brownout", x_uptime_seconds="12")
    assert controller.wifi_rssi_dbm == -71
    assert controller.reset_reason == "brownout"


def test_missing_or_bad_signal_keeps_the_last_reading(db):
    _controller(db)
    _report(db, x_wifi_rssi="-60", x_reset_reason="power-on")
    for bad in ("", "0", "abc", "-500", "20"):
        controller = _report(db, x_wifi_rssi=bad)
        assert controller.wifi_rssi_dbm == -60
    assert controller.reset_reason == "power-on"


def test_reset_reason_is_length_capped(db):
    _controller(db)
    controller = _report(db, x_reset_reason="x" * 500)
    assert len(controller.reset_reason) == 32


def test_firmware_download_can_resume(db, tmp_path, monkeypatch):
    from app.routers import controller as controller_router

    image = tmp_path / "firmware-20260101000000.bin"
    image.write_bytes(bytes(range(200)))
    monkeypatch.setattr(controller_router, "OTA_DIR", str(tmp_path))
    db.add(models.FirmwareSettings(id=1, latest_version="20260101000000", latest_sha256="r"))
    board = _controller(db)

    whole = controller_router.get_firmware_bin(controller=board, db=db, range_header="")
    assert whole.status_code == 200

    rest = controller_router.get_firmware_bin(controller=board, db=db, range_header="bytes=150-")
    assert rest.status_code == 206
    assert rest.body == bytes(range(150, 200))
    assert rest.headers["content-range"] == "bytes 150-199/200"

    # Forms this endpoint doesn't support fall back to the whole file.
    assert controller_router.get_firmware_bin(controller=board, db=db, range_header="bytes=0-9").status_code == 200

    import pytest
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as past_end:
        controller_router.get_firmware_bin(controller=board, db=db, range_header="bytes=200-")
    assert past_end.value.status_code == 416


def test_wifi_country_setting_is_validated():
    import pytest
    from pydantic import ValidationError

    from app import schemas

    base = {"wifi_ssid": "s", "wifi_password": "p", "backend_host": "h"}
    assert schemas.FirmwareSettingsIn(**base, wifi_country=" us ").wifi_country == "US"
    assert schemas.FirmwareSettingsIn(**base, wifi_country="").wifi_country is None
    with pytest.raises(ValidationError):
        schemas.FirmwareSettingsIn(**base, wifi_country="ZZ")


def test_reported_wifi_country_is_stored_and_junk_ignored(db):
    _controller(db)
    assert _report(db, x_wifi_country="us").wifi_country == "US"
    assert _report(db, x_wifi_country="<script>").wifi_country == "US"
    assert _report(db, x_wifi_country="").wifi_country == "US"


def test_wifi_tx_power_setting_is_validated():
    import pytest
    from pydantic import ValidationError

    from app import schemas

    assert schemas.WifiTxPowerIn(setting="auto").setting == "auto"
    assert schemas.WifiTxPowerIn(setting="8.5").setting == "8.5"
    with pytest.raises(ValidationError):
        schemas.WifiTxPowerIn(setting="30")


def test_new_controllers_default_to_the_firmwares_tx_mode(db):
    import pathlib
    import re

    import pytest

    from app import schemas

    controller = _controller(db)
    main_cpp = pathlib.Path(__file__).parent.parent.parent / "firmware/src/main.cpp"
    if not main_cpp.exists():
        pytest.skip("not in the image build")
    firmware_default = re.search(r'TX_DEFAULT_MODE = "([^"]+)"', main_cpp.read_text()).group(1)
    assert controller.wifi_tx_power_setting == firmware_default == "auto"
    assert firmware_default in schemas.WIFI_TX_POWER_SETTINGS
