"""Test setup for the access-deciding parts of the backend.

The app reads its configuration at import time and refuses to start on
placeholder secrets, so the environment is set here before anything under
`app` is imported. Tests run against an in-memory SQLite database - enough
for the pure decision logic covered here (who is on a door's allow-list,
which role may call what, what a feed check turns into, what the broker's
ACL says). Anything Postgres-specific is out of scope for this suite.
"""

import os
import sys
from pathlib import Path

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["ADMIN_API_KEY"] = "test-admin-key"
os.environ["PROVISION_KEY"] = "test-provision-key"
os.environ["MQTT_USERNAME"] = "backend"
os.environ["MQTT_PASSWORD"] = "backend-password"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app import auth, models, mqtt_client  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402


@pytest.fixture()
def db():
    Base.metadata.create_all(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        auth._sessions.clear()


@pytest.fixture(autouse=True)
def no_mqtt(monkeypatch):
    """Nothing in these tests should reach for a broker."""
    for name in ("publish_allowlist", "set_hold_open", "set_lockdown", "trigger_momentary_unlock", "restart_controller"):
        monkeypatch.setattr(mqtt_client, name, lambda *args, **kwargs: None)


@pytest.fixture()
def make(db):
    """Small builders, so each test states only what it cares about."""

    class Make:
        def door(self, slug="front", **kw):
            door = models.Door(name=kw.pop("name", slug.title()), slug=slug, **kw)
            db.add(door)
            db.flush()
            return door

        def group(self, name="Staff", schedule=None):
            group = models.Group(name=name, schedule=schedule)
            db.add(group)
            db.flush()
            return group

        def cardholder(self, name="Pat", doors=(), groups=(), credentials=(), **kw):
            """`doors` are opened by a personal tag made for each door."""
            person = models.Cardholder(name=name, **kw)
            person.groups = list(groups)
            db.add(person)
            for door in doors:
                if not door.tags:
                    door.tags = [models.DoorTag(name=f"tag-{door.slug}")]
                person.tag_grants.append(models.CardholderTagGrant(tag=door.tags[0]))
            db.flush()
            for value in credentials:
                self.credential(person, value)
            return person

        def credential(self, person, value, **kw):
            credential = models.Credential(cardholder_id=person.id, value=value, type=kw.pop("type", "badge"), **kw)
            db.add(credential)
            db.flush()
            db.refresh(person)
            return credential

        def controller(self, mac="AA:BB:CC:00:00:01", door=None, api_key="key-1"):
            controller = models.Controller(mac_address=mac, api_key=api_key)
            controller.relays = [models.ControllerRelay(relay_index=0, door_id=door.id if door else None)]
            db.add(controller)
            db.flush()
            return controller

        def account(self, username, role, active=True):
            account = models.GuiAccount(
                username=username, role=role, active=active, password_salt="s", password_hash="h"
            )
            db.add(account)
            db.flush()
            return account

    return Make()
