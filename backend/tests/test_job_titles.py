"""Job code titles: set, change, clear, and shown on Updates-tab items."""

from app import models, schemas
from app.routers import cardholder_provisioning as cp


def titles(db):
    return {t.job_code: t.title for t in cp.list_job_titles(db=db) if t.title}


def test_set_change_and_clear_a_title(db):
    cp.set_job_title(" 7241 ", schemas.JobCodeTitleIn(title=" Food Service "), db=db, actor="t")
    assert titles(db) == {"7241": "Food Service"}
    cp.set_job_title("7241", schemas.JobCodeTitleIn(title="Cafeteria"), db=db, actor="t")
    assert titles(db) == {"7241": "Cafeteria"}
    assert cp.set_job_title("7241", schemas.JobCodeTitleIn(title=""), db=db, actor="t") is None
    assert titles(db) == {}
    actions = [e.action for e in db.query(models.AuditLogEntry).all()]
    assert actions == ["set_job_title", "set_job_title", "delete_job_title"]


def test_clearing_an_unknown_code_is_a_no_op(db):
    assert cp.set_job_title("9999", schemas.JobCodeTitleIn(title=""), db=db, actor="t") is None
    assert db.query(models.AuditLogEntry).count() == 0


def test_pending_items_carry_the_title(db):
    cp.set_job_title("7998", schemas.JobCodeTitleIn(title="Board Member"), db=db, actor="t")
    db.add_all([
        models.ProvisioningPending(idauto_id="a", kind="new", given_name="A", sn="One", job_code="7998"),
        models.ProvisioningPending(idauto_id="b", kind="new", given_name="B", sn="Two", job_code="1234"),
        models.ProvisioningPending(idauto_id="c", kind="new", given_name="C", sn="Three"),
    ])
    db.flush()
    out = {p.idauto_id: p for p in cp.list_pending(db=db)}
    assert out["a"].job_title == "Board Member"
    assert out["b"].job_title is None
    assert out["c"].job_title is None


def test_pending_items_carry_location_names(db):
    db.add(models.LocationDoorMapping(location_code="0042", name="HS"))
    holder = models.Cardholder(name="Pat Doe", active=True, idauto_id="p", provisioning_location_codes="0099")
    db.add(holder)
    db.flush()
    db.add(models.ProvisioningPending(idauto_id="p", kind="changed", cardholder_id=holder.id,
                                      given_name="Pat", sn="Doe", location_codes="0042,0050",
                                      detail="Locations: 0099 → 0042, 0050"))
    db.flush()
    (item,) = cp.list_pending(db=db)
    assert item.location_labels == {"0042": "HS"}


def test_in_use_comes_from_cardholders_and_pending_items(db):
    for code in ("7241", "7998", "9998"):
        cp.set_job_title(code, schemas.JobCodeTitleIn(title=f"T{code}"), db=db, actor="t")
    db.add_all([
        models.Cardholder(name="A", active=True, provisioning_job_codes="7241,1111"),
        models.Cardholder(name="B", active=False, provisioning_job_codes="9998"),
        models.ProvisioningPending(idauto_id="p", kind="new", given_name="P", sn="Q", job_code="2222"),
    ])
    db.flush()
    out = {t.job_code: (t.title, t.in_use) for t in cp.list_job_titles(db=db)}
    assert out == {
        "1111": ("", True),        # in use, no title yet
        "2222": ("", True),        # only on a pending item
        "7241": ("T7241", True),
        "7998": ("T7998", False),  # titled, nobody has it
        "9998": ("T9998", False),  # only an inactive cardholder has it
    }


def test_job_code_tags_are_stored_and_listed(db):
    from app import schemas as s
    from app.routers import admin
    kitchen = admin.create_door_tag(s.DoorTagIn(name="Kitchen"), db=db, actor="t")
    staff = admin.create_door_tag(s.DoorTagIn(name="Staff"), db=db, actor="t")
    out = cp.set_job_code_tags("7241", s.JobCodeTagsIn(tag_ids=[kitchen.id, staff.id]), db=db, actor="t")
    assert out.tag_ids == sorted([kitchen.id, staff.id])
    row = next(r for r in cp.list_job_titles(db=db) if r.job_code == "7241")  # listed with no title
    assert row.tag_ids == sorted([kitchen.id, staff.id])
    cp.set_job_code_tags("7241", s.JobCodeTagsIn(tag_ids=[staff.id]), db=db, actor="t")
    admin.delete_door_tag(staff.id, db=db, actor="t")
    assert all(r.job_code != "7241" for r in cp.list_job_titles(db=db))
