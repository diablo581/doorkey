"""Door.slug is derived from name+location, not admin-typed (2026-11-10) -
avoids two same-named doors at different sites silently colliding, or
being indistinguishable in the claim screen's door picker."""

import pytest
from fastapi import HTTPException

from app import schemas, services
from app.routers import admin as admin_router


class TestDoorSlugFor:
    def test_name_only(self):
        assert services.door_slug_for("Front Door", None) == "front-door"

    def test_name_and_location(self):
        assert services.door_slug_for("Front Door", "Elementary") == "elementary-front-door"

    def test_blank_location_is_ignored(self):
        assert services.door_slug_for("Front Door", "") == "front-door"
        assert services.door_slug_for("Front Door", "   ") == "front-door"

    def test_punctuation_collapses_to_single_hyphens(self):
        assert services.door_slug_for("Front  Door!!", "Elem. School") == "elem-school-front-door"

    def test_punctuation_only_name_is_none(self):
        assert services.door_slug_for("!!!", None) is None

    def test_truncated_to_63_chars(self):
        slug = services.door_slug_for("A" * 100, None)
        assert len(slug) == 63


class TestCreateDoor:
    def test_two_same_named_doors_get_different_slugs(self, db):
        a = admin_router.create_door(
            schemas.DoorCreate(name="Front Door", location="Elementary"), db=db, actor="tester",
        )
        b = admin_router.create_door(
            schemas.DoorCreate(name="Front Door", location="High School"), db=db, actor="tester",
        )
        assert a.slug == "elementary-front-door"
        assert b.slug == "high-school-front-door"

    def test_exact_duplicate_name_and_location_is_rejected(self, db):
        admin_router.create_door(
            schemas.DoorCreate(name="Front Door", location="Elementary"), db=db, actor="tester",
        )
        with pytest.raises(HTTPException) as exc:
            admin_router.create_door(
                schemas.DoorCreate(name="Front Door", location="Elementary"), db=db, actor="tester",
            )
        assert exc.value.status_code == 400
        assert "Front Door" in exc.value.detail

    def test_punctuation_only_name_is_rejected(self, db):
        with pytest.raises(HTTPException) as exc:
            admin_router.create_door(schemas.DoorCreate(name="!!!"), db=db, actor="tester")
        assert exc.value.status_code == 400
