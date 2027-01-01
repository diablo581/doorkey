"""A command the broker never got must not be reported as done."""
import pytest
from fastapi import HTTPException

from app import mqtt_client
from app.routers import admin


def test_unlock_and_restart_report_a_dead_broker(db, make, monkeypatch):
    door = make.door()
    controller = make.controller(door=door)
    for name in ("trigger_momentary_unlock", "restart_controller"):
        monkeypatch.setattr(mqtt_client, name, lambda slug: False)
    for call in (lambda: admin.unlock_door(door.id, db=db, actor="t"),
                 lambda: admin.restart_controller(controller.id, db=db, actor="t")):
        with pytest.raises(HTTPException) as exc:
            call()
        assert exc.value.status_code == 503
    for name in ("trigger_momentary_unlock", "restart_controller"):
        monkeypatch.setattr(mqtt_client, name, lambda slug: True)
    assert admin.unlock_door(door.id, db=db, actor="t") == {"ok": True}
