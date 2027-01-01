"""mqtt_auth.render(): the broker's login and ACL files. A mistake here
is a controller (or an integration) able to touch a door it shouldn't."""

import pytest

from app import models, mqtt_auth


def acl_block(acl: str, user: str) -> list[str]:
    """The `topic ...` lines that apply to one login."""
    lines, inside = [], False
    for line in acl.splitlines():
        if line.startswith("user "):
            inside = line == f"user {user}"
        elif inside and line.startswith("topic "):
            lines.append(line)
    return lines


def test_shared_backend_login_has_everything(db):
    passwd, acl = mqtt_auth.render(db)
    assert passwd.startswith("backend:$7$101$")
    assert acl_block(acl, "backend") == ["topic readwrite #"]


def test_controller_is_confined_to_its_own_door(db, make):
    front, back = make.door("front"), make.door("back")
    c1 = make.controller("AA:BB:CC:00:00:01", door=front, api_key="k1")
    c2 = make.controller("AA:BB:CC:00:00:02", door=back, api_key="k2")
    passwd, acl = mqtt_auth.render(db)

    mine = acl_block(acl, f"ctl-{c1.id}")
    assert mine and all("front" in line for line in mine)
    assert not any("back" in line for line in mine)
    assert all("back" in line for line in acl_block(acl, f"ctl-{c2.id}"))

    assert "topic read doors/front/allowlist" in mine
    assert "topic read doors/front/lockdown/set" in mine
    assert "topic readwrite doors/front/status" in mine
    # Commands are read-only to the device; state is write-only from it.
    assert not any(line.startswith("topic write") and line.endswith("/set") for line in mine)
    assert not any("#" in line or "+" in line for line in mine)
    assert f"ctl-{c1.id}:" in passwd and f"ctl-{c2.id}:" in passwd


def test_unclaimed_controller_gets_no_login(db, make):
    controller = make.controller(door=make.door(), api_key=None)
    passwd, acl = mqtt_auth.render(db)
    assert f"ctl-{controller.id}" not in passwd + acl


def test_controller_with_no_door_can_log_in_but_touch_nothing(db, make):
    controller = make.controller(door=None)
    passwd, acl = mqtt_auth.render(db)
    assert f"ctl-{controller.id}:" in passwd
    assert acl_block(acl, f"ctl-{controller.id}") == []


@pytest.mark.parametrize("slug", ["a/b", "a+b", "#", "a b", "+", ""])
def test_unsafe_slug_is_left_out_of_the_acl(db, make, slug):
    controller = make.controller(door=make.door(slug or "placeholder"))
    controller.relays[0].door.slug = slug
    _, acl = mqtt_auth.render(db)
    assert acl_block(acl, f"ctl-{controller.id}") == []


def test_password_follows_the_api_key_and_is_stable(db, make):
    controller = make.controller(door=make.door())
    first = mqtt_auth.device_password(controller)
    assert mqtt_auth.render(db) == mqtt_auth.render(db)  # unchanged input, identical files
    controller.api_key = "re-claimed"
    assert mqtt_auth.device_password(controller) != first


@pytest.mark.parametrize("permission", ["read", "control"])
def test_integration_never_gets_lockdown_restart_or_allowlist(db, permission):
    integration = models.MqttIntegration(name="Home Assistant", secret_key="s", permission=permission)
    db.add(integration)
    db.flush()
    _, acl = mqtt_auth.render(db)
    lines = acl_block(acl, f"integ-{integration.id}")
    writes = [line for line in lines if line.startswith("topic write")]
    assert writes == ([] if permission == "read" else ["topic write doors/+/unlock/set", "topic write doors/+/hold/set"])
    assert not any("allowlist" in line or "restart" in line for line in lines)
    assert not any("lockdown/set" in line for line in lines)
    assert not any(line.startswith("topic readwrite") for line in lines)


def test_line_break_in_a_name_cannot_add_acl_lines(db):
    db.add(models.MqttIntegration(name="x\nuser backend\ntopic readwrite #", secret_key="s", permission="read"))
    db.flush()
    _, acl = mqtt_auth.render(db)
    # The name survives only as text inside one comment line.
    assert [line for line in acl.splitlines() if line.startswith("topic readwrite")] == ["topic readwrite #"]
    assert [line for line in acl.splitlines() if line.startswith("user ")] == ["user backend", "user integ-1"]


def test_slug_rule():
    assert mqtt_auth.is_safe_slug("front-office_2")
    for bad in ["", "-leading", "a/b", "a#", "a+", "a b", "x" * 64]:
        assert not mqtt_auth.is_safe_slug(bad)
