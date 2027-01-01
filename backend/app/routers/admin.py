import datetime
import json
import secrets
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .. import backup_status, history, link_diag, link_state, models, schemas, services, mqtt_client, mqtt_auth, notifications, tag_access, update_status
from ..auth import require_admin, require_admin_or_approver, require_reader, require_viewer, get_actor
from ..database import get_db
from .wave import view_url as wave_view_url
from ..clock import utcnow

router = APIRouter(prefix="/api/admin", tags=["admin"])


# ---- App settings -----------------------------------------------------

def _get_app_settings(db: Session) -> models.AppSettings:
    settings = db.get(models.AppSettings, 1)
    if not settings:
        settings = models.AppSettings(id=1)
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


@router.get("/settings", response_model=schemas.AppSettingsOut, dependencies=[Depends(require_admin)])
def get_app_settings(db: Session = Depends(get_db)):
    return _get_app_settings(db)


@router.put("/settings", response_model=schemas.AppSettingsOut, dependencies=[Depends(require_admin)])
def update_app_settings(payload: schemas.AppSettingsIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    try:
        ZoneInfo(payload.timezone)
    except Exception:
        raise HTTPException(
            400, f"unknown timezone {payload.timezone!r} (use an IANA name, e.g. America/Chicago)"
        ) from None
    if payload.default_propped_alert_minutes < 1:
        raise HTTPException(400, "propped alert minutes must be at least 1")
    settings = _get_app_settings(db)
    settings.default_unlock_seconds = payload.default_unlock_seconds
    settings.default_propped_alert_minutes = payload.default_propped_alert_minutes
    settings.timezone = payload.timezone
    settings.updated_at = utcnow()
    services.record_audit_log(
        db, actor, "update_settings", "app_settings",
        detail=f"unlock={payload.default_unlock_seconds}s propped_alert={payload.default_propped_alert_minutes}m tz={payload.timezone}",
    )
    db.commit()
    db.refresh(settings)
    # Changing timezone shifts every group/cardholder schedule's meaning,
    # and a changed propped-alert threshold needs to reach every
    # controller's cached allowlist too — republish all doors immediately
    # rather than waiting up to a minute for the next recompute tick.
    services.publish_all_doors(db)
    return settings


def _validate_schedule(schedule: Optional[str]) -> None:
    if schedule is None:
        return
    if len(schedule) != services.SCHEDULE_LENGTH or any(c not in "01" for c in schedule):
        raise HTTPException(
            400, f"schedule must be a {services.SCHEDULE_LENGTH}-character string of only '0' and '1'"
        )


# ---- Cardholders -----------------------------------------------------

BROKER_DOWN = "nothing was sent: the server can't reach its message broker right now"


EMERGENCY_REVIEW_DAYS = 365  # default review date for an emergency services badge


def _clean_holder_info(db: Session, info: schemas.HolderInfoIn) -> dict:
    """The holder fields for someone not managed by the feed, checked:
    a type is required, a contractor needs an end date and "other" may have
    one (neither already passed), and an emergency services badge gets a
    review date a year out when none is given. End and review dates only
    mean something for their own types."""
    if info.holder_type is None:
        raise HTTPException(400, "choose a type: contractor, emergency services or other")
    today = datetime.datetime.now(services.get_timezone(db)).date()
    sponsor = (info.sponsor or "").strip() or None
    access_until, review_by = info.access_until, info.review_by
    if info.holder_type in ("contractor", "other"):
        if access_until is None and info.holder_type == "contractor":
            raise HTTPException(400, "a contractor needs an end date: the last day their badge works")
        if access_until is not None and access_until < today:
            raise HTTPException(400, "that end date has already passed")
        review_by = None
    elif info.holder_type == "emergency":
        access_until = None  # their badge must never stop by itself
        review_by = review_by or today + datetime.timedelta(days=EMERGENCY_REVIEW_DAYS)
    return {"holder_type": info.holder_type, "sponsor": sponsor, "access_until": access_until, "review_by": review_by}


def _holder_audit(fields: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in fields.items() if v is not None) or "-"


@router.post("/cardholders", response_model=schemas.CardholderOut, dependencies=[Depends(require_admin)])
def create_cardholder(payload: schemas.CardholderCreate, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Created here means not from the feed, so the type is required."""
    if not payload.name.strip():
        raise HTTPException(400, "name is required")
    fields = _clean_holder_info(db, payload)
    cardholder = models.Cardholder(name=payload.name.strip(), active=payload.active, **fields)
    db.add(cardholder)
    db.flush()  # assigns cardholder.id before the audit row references it
    services.record_audit_log(
        db, actor, "create_cardholder", "cardholder", cardholder.id, cardholder.name, detail=_holder_audit(fields)
    )
    db.commit()
    db.refresh(cardholder)
    return cardholder


@router.put(
    "/cardholders/{cardholder_id}/holder-info",
    response_model=schemas.CardholderDetailOut,
    dependencies=[Depends(require_admin)],
)
def set_holder_info(
    cardholder_id: int, payload: schemas.HolderInfoIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    """Type, sponsor, end date and review date of someone not managed by the
    feed. The type decides whether their badges work in a lockdown and the
    end date whether they work at all, so every door is republished."""
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    if cardholder.managed_by_feed:
        raise HTTPException(400, "this person is managed by the RapidIdentity feed. Stop managing them from the feed first")
    fields = _clean_holder_info(db, payload)
    for name, value in fields.items():
        setattr(cardholder, name, value)
    services.record_audit_log(
        db, actor, "set_holder_info", "cardholder", cardholder.id, cardholder.name, detail=_holder_audit(fields)
    )
    db.commit()
    services.publish_all_doors(db)
    return get_cardholder(cardholder_id, db=db)


@router.post(
    "/cardholders/{cardholder_id}/stop-feed",
    response_model=schemas.CardholderDetailOut,
    dependencies=[Depends(require_admin)],
)
def stop_feed_management(
    cardholder_id: int, payload: schemas.HolderInfoIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    """Take a feed person over by hand (a contractor the feed dropped, say).
    The feed raises nothing more for them, their job tags stop applying
    (tag_access.py: nothing keeps their job codes current), and anything of
    theirs waiting on the Updates tab is removed. Their feed id is kept, so
    a return to the feed is offered as a "relink" item."""
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    if not cardholder.managed_by_feed:
        raise HTTPException(400, "this person isn't managed by the feed")
    fields = _clean_holder_info(db, payload)
    cardholder.feed_managed = False
    for name, value in fields.items():
        setattr(cardholder, name, value)
    removed = db.query(models.ProvisioningPending).filter_by(idauto_id=cardholder.idauto_id).delete()
    services.record_audit_log(
        db, actor, "stop_feed_management", "cardholder", cardholder.id, cardholder.name,
        detail=_holder_audit(fields) + (f" removed_pending={removed}" if removed else ""),
    )
    db.commit()
    services.publish_all_doors(db)
    return get_cardholder(cardholder_id, db=db)


@router.get("/updates/renewals", response_model=list[schemas.RenewalOut], dependencies=[Depends(require_viewer)])
def list_renewals(db: Session = Depends(get_db)):
    """The Updates tab's "Access ending" list: services.renewals()."""
    return services.renewals(db, datetime.datetime.now(services.get_timezone(db)).date())


@router.post(
    "/cardholders/{cardholder_id}/extend-access",
    response_model=schemas.RenewalOut,
    dependencies=[Depends(require_admin_or_approver)],
)
def extend_access(cardholder_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """An approver (or admin) confirms someone not managed by the feed still
    needs access: their end date (contractor, other) or review date
    (emergency services) moves a year past itself, or past today if it has
    already gone. Approvers may do this and nothing else to a cardholder."""
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    due, what = services.renewal_due(cardholder)
    if not what:
        raise HTTPException(400, "only contractors, emergency services and other people added by hand can be extended")
    if due is None:
        raise HTTPException(400, "this person has no end date to extend")
    today = datetime.datetime.now(services.get_timezone(db)).date()
    new_due = max(due, today) + datetime.timedelta(days=365)
    field = "review_by" if cardholder.holder_type == "emergency" else "access_until"
    setattr(cardholder, field, new_due)
    services.record_audit_log(
        db, actor, "extend_access", "cardholder", cardholder.id, cardholder.name,
        detail=f"{field}: {due.isoformat()} -> {new_due.isoformat()}",
    )
    db.commit()
    if field == "access_until":
        services.publish_all_doors(db)  # a badge whose end date had passed works again
    return schemas.RenewalOut(
        cardholder_id=cardholder.id, name=cardholder.name, holder_type=cardholder.holder_type,
        sponsor=cardholder.sponsor, due=new_due, days_left=(new_due - today).days, what=what,
    )


@router.get("/cardholders", response_model=list[schemas.CardholderOut], dependencies=[Depends(require_reader)])
def list_cardholders(db: Session = Depends(get_db)):
    return db.query(models.Cardholder).order_by(models.Cardholder.name).all()


@router.get(
    "/cardholders/{cardholder_id}",
    response_model=schemas.CardholderDetailOut,
    dependencies=[Depends(require_reader)],
)
def get_cardholder(cardholder_id: int, db: Session = Depends(get_db)):
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    out = schemas.CardholderDetailOut.model_validate(cardholder)
    times = tag_access.door_times_for_cardholder(db, cardholder)
    out.tag_doors = sorted(
        (d for d in db.query(models.Door).filter(models.Door.id.in_(times))), key=lambda d: d.name
    ) if times else []
    names = dict(db.query(models.Group.id, models.Group.name).all())
    out.tag_door_hours = {
        door_id: sorted(names.get(gid, "?") for gid in keys) for door_id, keys in times.items() if None not in keys
    }
    return out


@router.post(
    "/cardholders/{cardholder_id}/tag-grants",
    response_model=schemas.CardholderTagGrantOut,
    dependencies=[Depends(require_admin)],
)
def add_cardholder_tag_grant(
    cardholder_id: int, payload: schemas.CardholderTagGrantIn,
    db: Session = Depends(get_db), actor: str = Depends(get_actor),
):
    """A door tag for this one person, on top of their job's tags
    (tag_access.py)."""
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    tag = db.get(models.DoorTag, payload.tag_id)
    if not tag:
        raise HTTPException(404, "tag not found")
    location = (payload.location or "").strip() or None
    if any(g.tag_id == tag.id and g.location == location for g in cardholder.tag_grants):
        raise HTTPException(400, "this person already has that tag there")
    grant = models.CardholderTagGrant(tag=tag, location=location)
    cardholder.tag_grants.append(grant)
    db.flush()
    services.record_audit_log(
        db, actor, "add_cardholder_tag", "cardholder", cardholder.id, cardholder.name,
        detail=f"{tag.name} at {location or 'every building'}",
    )
    db.commit()
    services.publish_all_doors(db)
    db.refresh(grant)
    return grant


@router.delete("/cardholders/{cardholder_id}/tag-grants/{grant_id}", dependencies=[Depends(require_admin)])
def remove_cardholder_tag_grant(
    cardholder_id: int, grant_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    grant = db.get(models.CardholderTagGrant, grant_id)
    if not grant or grant.cardholder_id != cardholder_id:
        raise HTTPException(404, "tag grant not found")
    services.record_audit_log(
        db, actor, "remove_cardholder_tag", "cardholder", cardholder_id, grant.cardholder.name,
        detail=f"{grant.tag_name} at {grant.location or 'every building'}",
    )
    db.delete(grant)
    db.commit()
    services.publish_all_doors(db)
    return {"ok": True}


@router.put(
    "/cardholders/{cardholder_id}/tags-personal-only",
    response_model=schemas.CardholderDetailOut,
    dependencies=[Depends(require_admin)],
)
def set_tags_personal_only(
    cardholder_id: int, payload: schemas.TagsPersonalOnlyIn,
    db: Session = Depends(get_db), actor: str = Depends(get_actor),
):
    """Ignore this person's job tags and use only their personal tags."""
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    cardholder.tags_personal_only = payload.personal_only
    services.record_audit_log(
        db, actor, "set_tags_personal_only", "cardholder", cardholder.id, cardholder.name,
        detail=f"personal_only={payload.personal_only}",
    )
    db.commit()
    services.publish_all_doors(db)
    return get_cardholder(cardholder_id, db=db)


@router.get(
    "/people",
    response_model=list[schemas.PersonLiteOut],
    dependencies=[Depends(require_viewer)],
)
def list_people_lite(db: Session = Depends(get_db)):
    """Id + name only, deliberately never credentials — used by the Events
    tab's person filter, which an approver session can also reach. Unlike
    list_cardholders, safe for that role: CardholderOut.credentials carries raw
    badge/PIN values an approver has no business seeing."""
    return db.query(models.Cardholder).all()


@router.delete("/cardholders/{cardholder_id}", dependencies=[Depends(require_admin)])
def delete_cardholder(cardholder_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    services.record_audit_log(db, actor, "delete_cardholder", "cardholder", cardholder.id, cardholder.name)
    db.delete(cardholder)
    db.commit()
    services.publish_all_doors(db)
    return {"ok": True}


@router.put(
    "/cardholders/{cardholder_id}/active", response_model=schemas.CardholderOut, dependencies=[Depends(require_admin)]
)
def set_cardholder_active(cardholder_id: int, payload: schemas.CardholderActiveIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """compute_allowlist() only counts active cardholders, so toggling this
    changes real door access immediately - same allowlist-republish
    obligation as every other membership-changing endpoint here."""
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    if payload.active and not cardholder.active and db.query(models.ProvisioningPending).filter_by(
        cardholder_id=cardholder.id, kind="returned"
    ).first():
        raise HTTPException(409, "reactivate this person on the Updates tab, so they get access for their current job. "
                                 "To bring back their old access instead, dismiss that item first")
    cardholder.active = payload.active
    services.record_audit_log(
        db, actor, "set_cardholder_active", "cardholder", cardholder.id, cardholder.name, detail=str(payload.active)
    )
    db.commit()
    db.refresh(cardholder)
    services.publish_all_doors(db)
    return cardholder


@router.put(
    "/cardholders/{cardholder_id}/schedule", response_model=schemas.CardholderOut, dependencies=[Depends(require_admin)]
)
def set_cardholder_schedule(cardholder_id: int, payload: schemas.ScheduleIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    _validate_schedule(payload.schedule)
    cardholder.schedule = payload.schedule
    services.record_audit_log(db, actor, "set_cardholder_schedule", "cardholder", cardholder.id, cardholder.name)
    db.commit()
    db.refresh(cardholder)
    services.publish_all_doors(db)
    return cardholder


# ---- Credentials (badges and PINs) ---------------------------------------
# A cardholder can hold several — a replacement badge issued without pulling the
# old one, a PIN for a keypad-equipped reader alongside their badge, etc.

@router.post(
    "/cardholders/{cardholder_id}/credentials",
    response_model=schemas.CredentialOut,
    dependencies=[Depends(require_admin)],
)
def add_credential(cardholder_id: int, payload: schemas.CredentialCreate, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    cardholder = db.get(models.Cardholder, cardholder_id)
    if not cardholder:
        raise HTTPException(404, "cardholder not found")
    if payload.type not in ("badge", "pin"):
        raise HTTPException(400, "type must be badge or pin")
    value = services.clean_credential_value(payload.value)
    if value is None:
        raise HTTPException(400, services.CREDENTIAL_VALUE_HELP)
    if db.query(models.Credential).filter_by(value=value).first():
        raise HTTPException(400, "that credential value is already assigned to someone")
    credential = models.Credential(
        cardholder_id=cardholder_id, type=payload.type, value=value, expires_at=payload.expires_at,
    )
    db.add(credential)
    db.flush()
    services.record_audit_log(
        db, actor, "add_credential", "credential", credential.id, f"{payload.type}:{value}",
        detail=f"cardholder={cardholder.name}",
    )
    db.commit()
    db.refresh(credential)
    services.publish_all_doors(db)
    return credential


@router.delete("/cardholders/{cardholder_id}/credentials/{credential_id}", dependencies=[Depends(require_admin)])
def delete_credential(cardholder_id: int, credential_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    cardholder = db.get(models.Cardholder, cardholder_id)
    credential = db.get(models.Credential, credential_id)
    if not cardholder or not credential or credential.cardholder_id != cardholder_id:
        raise HTTPException(404, "credential not found")
    services.record_audit_log(
        db, actor, "delete_credential", "credential", credential.id, f"{credential.type}:{credential.value}",
        detail=f"cardholder={cardholder.name}",
    )
    db.delete(credential)
    db.commit()
    services.publish_all_doors(db)
    return {"ok": True}


@router.put(
    "/cardholders/{cardholder_id}/credentials/{credential_id}/expiration",
    response_model=schemas.CredentialOut,
    dependencies=[Depends(require_admin)],
)
def set_credential_expiration(
    cardholder_id: int, credential_id: int, payload: schemas.CredentialExpirationIn,
    db: Session = Depends(get_db), actor: str = Depends(get_actor),
):
    """Set or clear a credential's expiration date (see models.Credential.
    expires_at) - a visitor/substitute/contractor badge good for a day or
    a week without an admin having to remember to come back and delete or
    deactivate it. Publishes the allowlist for every door this could
    affect, since setting a past date takes access away immediately."""
    cardholder = db.get(models.Cardholder, cardholder_id)
    credential = db.get(models.Credential, credential_id)
    if not cardholder or not credential or credential.cardholder_id != cardholder_id:
        raise HTTPException(404, "credential not found")
    credential.expires_at = payload.expires_at
    services.record_audit_log(
        db, actor, "set_credential_expiration", "credential", credential.id,
        f"{credential.type}:{credential.value}",
        detail=f"cardholder={cardholder.name} expires_at={payload.expires_at or 'never'}",
    )
    db.commit()
    db.refresh(credential)
    services.publish_all_doors(db)
    return credential


@router.put(
    "/cardholders/{cardholder_id}/credentials/{credential_id}/lost",
    response_model=schemas.CredentialOut,
    dependencies=[Depends(require_admin)],
)
def set_credential_lost(
    cardholder_id: int, credential_id: int, payload: schemas.CredentialLostIn,
    db: Session = Depends(get_db), actor: str = Depends(get_actor),
):
    """Mark (or un-mark) a credential lost (see models.Credential.is_lost's
    own comment) - same shape as set_credential_expiration right above:
    republishes every door this cardholder could affect, since this
    changes whether the credential appears in a door's allow-list at all,
    not just when it's honored, and the whole point of marking something
    lost right away is that it stops working immediately, not on the next
    poll."""
    cardholder = db.get(models.Cardholder, cardholder_id)
    credential = db.get(models.Credential, credential_id)
    if not cardholder or not credential or credential.cardholder_id != cardholder_id:
        raise HTTPException(404, "credential not found")
    credential.is_lost = payload.is_lost
    if payload.is_lost and credential.type == "badge":
        # The badge number is printed on the card, so whoever finds it knows
        # the matching PIN too.
        pin_value = f"{services.PIN_FACILITY_CODE}-{credential.value.rsplit('-', 1)[-1]}"
        for pin in [c for c in cardholder.credentials if c.type == "pin" and c.value == pin_value]:
            services.record_audit_log(
                db, actor, "delete_credential", "credential", pin.id, f"pin:{pin.value}",
                detail=f"cardholder={cardholder.name} (its badge was marked lost)",
            )
            cardholder.credentials.remove(pin)
    services.record_audit_log(
        db, actor, "set_credential_lost", "credential", credential.id,
        f"{credential.type}:{credential.value}",
        detail=f"cardholder={cardholder.name} is_lost={payload.is_lost}",
    )
    db.commit()
    db.refresh(credential)
    services.publish_all_doors(db)
    return credential


@router.post("/cardholders/{cardholder_id}/groups/{group_id}", dependencies=[Depends(require_admin)])
def add_cardholder_to_group(cardholder_id: int, group_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    cardholder = db.get(models.Cardholder, cardholder_id)
    group = db.get(models.Group, group_id)
    if not cardholder or not group:
        raise HTTPException(404, "cardholder or group not found")
    if group not in cardholder.groups:
        cardholder.groups.append(group)
        services.record_audit_log(
            db, actor, "add_cardholder_to_group", "cardholder", cardholder.id, cardholder.name, detail=f"group={group.name}"
        )
        db.commit()
        services.publish_all_doors(db)
    return {"ok": True}


@router.delete("/cardholders/{cardholder_id}/groups/{group_id}", dependencies=[Depends(require_admin)])
def remove_cardholder_from_group(cardholder_id: int, group_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    cardholder = db.get(models.Cardholder, cardholder_id)
    group = db.get(models.Group, group_id)
    if not cardholder or not group:
        raise HTTPException(404, "cardholder or group not found")
    if group in cardholder.groups:
        cardholder.groups.remove(group)
        services.record_audit_log(
            db, actor, "remove_cardholder_from_group", "cardholder", cardholder.id, cardholder.name, detail=f"group={group.name}"
        )
        db.commit()
        services.publish_all_doors(db)
    return {"ok": True}


# ---- Groups -----------------------------------------------------------

@router.put(
    "/groups/{group_id}/notifications", response_model=schemas.GroupOut, dependencies=[Depends(require_admin)]
)
def set_group_notifications(
    group_id: int,
    payload: schemas.GroupNotificationsIn,
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
):
    group = db.get(models.Group, group_id)
    if not group:
        raise HTTPException(404, "group not found")
    group.notify_activity = payload.notify_activity
    services.record_audit_log(
        db, actor, "update_group_notifications", "group", group.id, group.name,
        detail=f"notify_activity={payload.notify_activity}",
    )
    db.commit()
    db.refresh(group)
    return group


@router.post("/groups", response_model=schemas.GroupOut, dependencies=[Depends(require_admin)])
def create_group(payload: schemas.GroupCreate, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "name is required")
    if db.query(models.Group).filter_by(name=name).first():
        raise HTTPException(400, "a group with that name already exists")
    group = models.Group(name=name)
    db.add(group)
    db.flush()
    services.record_audit_log(db, actor, "create_group", "group", group.id, group.name)
    db.commit()
    db.refresh(group)
    return group


@router.get(
    "/groups", response_model=list[schemas.GroupOut], dependencies=[Depends(require_reader)]
)
def list_groups(db: Session = Depends(get_db)):
    return db.query(models.Group).order_by(models.Group.name).all()


@router.get(
    "/groups/{group_id}",
    response_model=schemas.GroupDetailOut,
    dependencies=[Depends(require_reader)],
)
def get_group(group_id: int, db: Session = Depends(get_db)):
    group = db.get(models.Group, group_id)
    if not group:
        raise HTTPException(404, "group not found")
    return group


@router.put(
    "/groups/{group_id}/schedule", response_model=schemas.GroupOut, dependencies=[Depends(require_admin)]
)
def set_group_schedule(group_id: int, payload: schemas.ScheduleIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    group = db.get(models.Group, group_id)
    if not group:
        raise HTTPException(404, "group not found")
    _validate_schedule(payload.schedule)
    group.schedule = payload.schedule
    services.record_audit_log(db, actor, "set_group_schedule", "group", group.id, group.name)
    db.commit()
    db.refresh(group)
    services.publish_all_doors(db)
    return group


@router.post(
    "/groups/{group_id}/clone",
    response_model=schemas.GroupDetailOut,
    dependencies=[Depends(require_admin)],
)
def clone_group(group_id: int, payload: schemas.GroupCloneIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Copies the schedule, not the members."""
    source = db.get(models.Group, group_id)
    if not source:
        raise HTTPException(404, "group not found")
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "name is required")
    if db.query(models.Group).filter_by(name=name).first():
        raise HTTPException(400, "a group with that name already exists")

    clone = models.Group(name=name, schedule=source.schedule)
    db.add(clone)
    db.flush()
    services.record_audit_log(db, actor, "clone_group", "group", clone.id, clone.name, detail=f"from={source.name}")
    db.commit()
    db.refresh(clone)
    return clone


@router.delete("/groups/{group_id}", dependencies=[Depends(require_admin)])
def delete_group(group_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    group = db.get(models.Group, group_id)
    if not group:
        raise HTTPException(404, "group not found")
    if group.cardholders:
        # Someone in no group has no time limit, so deleting it would widen their access.
        inactive = [c.name for c in group.cardholders if not c.active]
        detail = f"{group.member_count} member(s)"
        if inactive:
            detail += f" and {len(inactive)} deactivated ({', '.join(inactive[:5])}{', …' if len(inactive) > 5 else ''})"
        raise HTTPException(409, f"this group still has {detail} - move them to another group or remove them first")
    jobs = [j for (j,) in db.query(models.JobCodeTimeGroup.job_code).filter_by(group_id=group.id)]
    if jobs:
        # Those jobs' doors would lose their hours and open at any time.
        raise HTTPException(409, f"job code(s) {', '.join(sorted(jobs))} use this group for their hours - "
                                 "change them under Settings, Job Code Titles first")
    services.record_audit_log(db, actor, "delete_group", "group", group.id, group.name)
    db.delete(group)
    db.commit()
    services.publish_all_doors(db)
    return {"ok": True}


# ---- Doors --------------------------------------------------------------

def _require_broker() -> None:
    """Hold and lockdown are refused while the broker is away. Recorded but
    not sent, the change would be lost if this backend then restarted."""
    if not mqtt_client.is_connected():
        raise HTTPException(503, BROKER_DOWN)


def _refuse_locked_down_location(db: Session, location: Optional[str]) -> None:
    """A door joining a building mid-lockdown would stay open."""
    blank = not (location or "").strip()
    for door in db.query(models.Door).filter(models.Door.lockdown_until > utcnow()):
        if door.location == location or (blank and not (door.location or "").strip()):
            raise HTTPException(409, f"{location or 'doors with no location'}: locked down - release the lockdown first")


@router.post("/doors", response_model=schemas.DoorOut, dependencies=[Depends(require_admin)])
def create_door(payload: schemas.DoorCreate, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    # Derived from name+location via services.door_slug_for(), not
    # admin-supplied. Prevents silent collisions of same-named doors at
    # different sites.
    slug = services.door_slug_for(payload.name, payload.location)
    if not slug:
        raise HTTPException(400, "name must contain at least one letter or digit")
    if db.query(models.Door).filter_by(slug=slug).first():
        raise HTTPException(
            400,
            f"a door named \"{payload.name}\""
            + (f" at \"{payload.location}\"" if payload.location else "")
            + " already exists - rename one or add/change its location",
        )
    _refuse_locked_down_location(db, payload.location)
    door = models.Door(**payload.model_dump(), slug=slug)
    db.add(door)
    db.flush()
    services.record_audit_log(db, actor, "create_door", "door", door.id, door.name)
    # Tags marked "on every new door" (Admin, Maint, Emergency Services).
    door.tags = db.query(models.DoorTag).filter(models.DoorTag.on_new_doors.is_(True)).all()
    if door.tags:
        services.record_audit_log(
            db, actor, "set_door_tags", "door", door.id, door.name,
            detail="tags=" + ", ".join(sorted(t.name for t in door.tags)) + " (on every new door)",
        )
    db.commit()
    services.publish_door_allowlist(db, door)
    db.refresh(door)
    return door


@router.put(
    "/doors/{door_id}/camera", response_model=schemas.DoorOut, dependencies=[Depends(require_admin)]
)
def set_door_camera(door_id: int, payload: schemas.DoorCameraIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Ties a Wisenet WAVE camera (picked from routers/wave.py's live list)
    to this door, or clears it when camera_id is None. Just the pointer —
    no footage/thumbnail is ever stored here."""
    door = db.get(models.Door, door_id)
    if not door:
        raise HTTPException(404, "door not found")
    if payload.server_id is not None and not db.get(models.WaveServer, payload.server_id):
        raise HTTPException(404, "camera server not found")
    door.wave_camera_id = payload.camera_id
    door.wave_camera_name = payload.camera_name
    door.wave_server_id = payload.server_id
    services.record_audit_log(
        db, actor, "set_door_camera", "door", door.id, door.name,
        detail=payload.camera_name or "cleared",
    )
    db.commit()
    db.refresh(door)
    return door


@router.put(
    "/doors/{door_id}/location", response_model=schemas.DoorOut, dependencies=[Depends(require_admin)]
)
def set_door_location(door_id: int, payload: schemas.DoorLocationIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Move a door to another building. The slug (MQTT topics, the
    controller's identity) is kept as it was, so the controller is not
    affected. Tag access follows the new building; which
    lockdown covers the door changes with it."""
    door = db.get(models.Door, door_id)
    if not door:
        raise HTTPException(404, "door not found")
    location = (payload.location or "").strip() or None
    if location == door.location:
        return door
    clash = db.query(models.Door).filter(
        models.Door.id != door.id, models.Door.name == door.name, models.Door.location == location
    ).first()
    if clash:
        raise HTTPException(400, f"there is already a door named \"{door.name}\" at {location or 'no location'}")
    if door.lockdown_until and door.lockdown_until > utcnow():
        # Releasing its old building would no longer reach it.
        raise HTTPException(409, "this door is locked down - release the lockdown first")
    _refuse_locked_down_location(db, location)
    old = door.location
    door.location = location
    db.flush()
    services.record_audit_log(
        db, actor, "set_door_location", "door", door.id, door.name,
        detail=f"{old or 'none'} -> {location or 'none'}",
    )
    db.commit()
    services.publish_all_doors(db)
    db.refresh(door)
    return door


@router.put(
    "/doors/{door_id}/details", response_model=schemas.DoorOut, dependencies=[Depends(require_admin)]
)
def set_door_details(door_id: int, payload: schemas.DoorDetailsIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Name and unlock time. The slug stays as it was, as in set_door_location()."""
    door = db.get(models.Door, door_id)
    if not door:
        raise HTTPException(404, "door not found")
    changes = []
    if payload.name != door.name:
        if db.query(models.Door).filter(
            models.Door.id != door.id, models.Door.name == payload.name, models.Door.location == door.location
        ).first():
            raise HTTPException(400, f"there is already a door named \"{payload.name}\" at {door.location or 'no location'}")
        changes.append(f"name {door.name} -> {payload.name}")
    if payload.unlock_seconds != door.unlock_seconds:
        changes.append(f"unlock {door.unlock_seconds}s -> {payload.unlock_seconds}s")
    if not changes:
        return door
    door.name, door.unlock_seconds = payload.name, payload.unlock_seconds
    services.record_audit_log(db, actor, "set_door_details", "door", door.id, door.name, detail=", ".join(changes))
    db.commit()
    services.publish_door_allowlist(db, door)  # the unlock time travels with the list
    db.refresh(door)
    return door


@router.put(
    "/doors/{door_id}/sensor", response_model=schemas.DoorOut, dependencies=[Depends(require_admin)]
)
def set_door_sensor(door_id: int, payload: schemas.DoorSensorIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Every controller reads its DOOR_SENSOR_PIN and publishes
    position/state regardless of whether real hardware is wired to it -
    this is the admin-set gate (see models.Door.has_position_sensor) that
    decides whether mqtt_client.py's position/state subscriber actually
    turns that into a door_propped ControllerEvent/notification, so an
    unwired door's floating-high "open" reading can never look like a
    forced door."""
    door = db.get(models.Door, door_id)
    if not door:
        raise HTTPException(404, "door not found")
    door.has_position_sensor = payload.has_position_sensor
    services.record_audit_log(
        db, actor, "set_door_sensor", "door", door.id, door.name,
        detail="enabled" if payload.has_position_sensor else "disabled",
    )
    db.commit()
    db.refresh(door)
    return door


@router.get(
    "/doors", response_model=list[schemas.DoorOut], dependencies=[Depends(require_viewer)]
)
def list_doors(db: Session = Depends(get_db)):
    out = []
    link_by_door = {}
    for controller in db.query(models.Controller).filter(models.Controller.api_key.isnot(None)).all():
        door = controller.primary_door
        if door is not None:
            link_by_door[door.id] = link_state.for_controller(controller)
    for door in db.query(models.Door).order_by(models.Door.name).all():
        item = schemas.DoorOut.model_validate(door)
        item.lockdown_confirmed = mqtt_client.lockdown_confirmed(door.slug)
        item.link_state, item.link_detail = link_by_door.get(door.id, (None, None))
        out.append(item)
    return out


@router.get("/broker-status", response_model=schemas.BrokerStatusOut, dependencies=[Depends(require_viewer)])
def broker_status():
    """Whether this backend currently has a live connection to the MQTT
    broker. Every remote command (unlock, hold, lockdown, restart) is only
    a publish to it - when this is false they are accepted by the API and
    go nowhere, which the GUI has to be able to say."""
    return schemas.BrokerStatusOut(connected=mqtt_client.is_connected())


@router.get("/history", response_model=schemas.HistoryOut, dependencies=[Depends(require_admin)])
def get_history(db: Session = Depends(get_db)):
    return {"days": _get_app_settings(db).history_days, **history.usage(db)}


@router.put("/history", response_model=schemas.HistoryOut, dependencies=[Depends(require_admin)])
def set_history(payload: schemas.HistoryIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Takes effect at the next daily clean-up, so a mistake can still be put back."""
    settings = _get_app_settings(db)
    services.record_audit_log(
        db, actor, "update_history_days", "app_settings", detail=f"{settings.history_days} -> {payload.days} days"
    )
    settings.history_days = payload.days
    db.commit()
    return get_history(db)


@router.get("/update-status", response_model=schemas.UpdateStatusOut, dependencies=[Depends(require_admin)])
def get_update_status():
    return update_status.read()


@router.get("/backup-status", response_model=schemas.BackupStatusOut, dependencies=[Depends(require_admin)])
def get_backup_status():
    last = backup_status.last_backup()
    return schemas.BackupStatusOut(
        last_backup=last, overdue=backup_status.is_overdue(last), interval_days=backup_status.INTERVAL_DAYS
    )


@router.post("/doors/{door_id}/unlock", dependencies=[Depends(require_admin)])
def unlock_door(door_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """One-off remote 'buzz it open' from the web GUI."""
    door = db.get(models.Door, door_id)
    if not door:
        raise HTTPException(404, "door not found")
    services.record_audit_log(db, actor, "unlock_door", "door", door.id, door.name)
    db.commit()
    if not mqtt_client.trigger_momentary_unlock(door.slug):
        raise HTTPException(503, BROKER_DOWN)
    return {"ok": True}


MAX_HOLD_MINUTES = 120


@router.post("/doors/{door_id}/hold", response_model=schemas.DoorOut, dependencies=[Depends(require_admin)])
def hold_door(door_id: int, payload: schemas.HoldIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Start or release a held-open window (e.g. practice access) from the web
    GUI.
    Must not exceed MAX_HOLD_MINUTES.
    Rejected if the door is currently locked down.
    Syncs with Home Assistant's switch entity.
    """
    _require_broker()
    door = db.get(models.Door, door_id)
    if not door:
        raise HTTPException(404, "door not found")
    if payload.active:
        if door.lockdown_until and door.lockdown_until > utcnow():
            # The controller ignores hold/set while locked down; accepting it
            # here would leave the Doors tab claiming a hold that isn't real.
            raise HTTPException(409, "this door is locked down - release the lockdown first")
        if not payload.minutes or not (1 <= payload.minutes <= MAX_HOLD_MINUTES):
            raise HTTPException(400, f"minutes must be between 1 and {MAX_HOLD_MINUTES}")
        door.hold_until = utcnow() + datetime.timedelta(minutes=payload.minutes)
    else:
        door.hold_until = None
    services.record_audit_log(
        db, actor, "hold_open" if payload.active else "release_hold", "door", door.id, door.name,
        detail=f"minutes={payload.minutes}" if payload.active else None,
    )
    db.commit()
    db.refresh(door)
    mqtt_client.set_hold_open(door.slug, payload.active)
    return door


MAX_LOCKDOWN_MINUTES = 240


@router.post("/doors/lockdown", response_model=list[schemas.DoorOut], dependencies=[Depends(require_admin)])
def lockdown_location(payload: schemas.LockdownIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Deny badges AND remote unlock at every door of payload.location, for a
    bounded window; lockdown_expiry_loop() ends it, also after a restart. It
    clears any hold-open on those doors. Accepted even if every controller is
    offline: the broker keeps the message for them.
    """
    _require_broker()
    # A named location is matched exactly as stored (no trimming - a stored
    # value with stray spaces must still be reachable). A blank one means
    # every door whose location is unset or only whitespace.
    location = payload.location or ""
    if location.strip():
        doors = db.query(models.Door).filter(models.Door.location == location).all()
    else:
        location = ""
        doors = [d for d in db.query(models.Door).all() if not (d.location or "").strip()]
    if not doors:
        raise HTTPException(404, f"no doors found at location {location!r}")
    # What the audit log and emails call this set of doors.
    location_label = location or "doors with no location set"
    if payload.active:
        if not payload.minutes or not (1 <= payload.minutes <= MAX_LOCKDOWN_MINUTES):
            raise HTTPException(400, f"minutes must be between 1 and {MAX_LOCKDOWN_MINUTES}")
        until = utcnow() + datetime.timedelta(minutes=payload.minutes)
        for door in doors:
            door.lockdown_until = until
            door.hold_until = None
        services.record_audit_log(
            db, actor, "lockdown_start", "location", location or None, location_label,
            detail=f"{payload.minutes} min, {len(doors)} door(s)",
        )
    else:
        for door in doors:
            door.lockdown_until = None
        services.record_audit_log(
            db, actor, "lockdown_end", "location", location or None, location_label,
            detail=f"{len(doors)} door(s)",
        )
    db.commit()
    if payload.active:
        notifications.lockdown_started(location_label, payload.minutes, len(doors), actor)
    else:
        notifications.lockdown_ended(location_label, actor)
    for door in doors:
        db.refresh(door)
        mqtt_client.set_lockdown(door.slug, payload.active)
        if payload.active:
            # Explicit, in case a controller has a stale retained hold/set
            # ON cached from before this lockdown - setLockdown() in
            # main.cpp already forces this locally too, but a controller
            # that's currently offline needs the retained message waiting
            # for it either way.
            mqtt_client.set_hold_open(door.slug, False)
    return doors


@router.get(
    "/doors/{door_id}/events/latest",
    response_model=Optional[schemas.AccessEventOut],
    dependencies=[Depends(require_admin)],
)
def get_latest_door_event(door_id: int, db: Session = Depends(get_db)):
    """Lets the GUI confirm a remote unlock/hold command actually
    reached the controller: the firmware reports an event back over
    REST the moment it acts on one (see main.cpp's mqttCallback), same
    path a card swipe uses. The GUI reads this before sending a command and
    then polls it for a higher id; times would depend on the PC's clock."""
    door = db.get(models.Door, door_id)
    if not door:
        raise HTTPException(404, "door not found")
    return (
        db.query(models.AccessEvent)
        .filter(models.AccessEvent.door_id == door_id)
        .order_by(models.AccessEvent.id.desc())
        .first()
    )


@router.get(
    "/events",
    response_model=list[schemas.AccessEventDetailOut],
)
def list_events(
    door_id: Optional[int] = None,
    cardholder_id: Optional[int] = None,
    card_number: Optional[str] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
    role: str = Depends(require_viewer),
):
    """Newest first. Includes swipes, remote unlocks, hold-open/release, door
    online/offline transitions, and firmware outcomes. Offline/OTA rows are
    excluded when card_number or cardholder_id is specified, as those searches
    target access events. Approver role: card_number is redacted. Admin and
    monitor roles see raw card numbers.
    """
    redact_card_number = role == "approver"
    if redact_card_number and card_number:
        # Filtering by what is redacted would let them guess it digit by digit.
        raise HTTPException(403, "your role can't search by card number")
    limit = max(1, min(limit, 500))
    doors_by_id = {d.id: d for d in db.query(models.Door).all()}
    door_names = {d.id: d.name for d in doors_by_id.values()}
    wave_servers_by_id = {s.id: s for s in db.query(models.WaveServer).all()}

    def wave_link(door_id: int, occurred_at: datetime.datetime) -> Optional[str]:
        door = doors_by_id.get(door_id)
        if not door or not door.wave_camera_id or not door.wave_server_id:
            return None
        server = wave_servers_by_id.get(door.wave_server_id)
        if not server:
            return None
        return wave_view_url(server, door.wave_camera_id, occurred_at)

    query = db.query(models.AccessEvent).order_by(models.AccessEvent.received_at.desc())
    if door_id is not None:
        query = query.filter(models.AccessEvent.door_id == door_id)
    if card_number:
        query = query.filter(models.AccessEvent.card_number.ilike(f"%{card_number}%"))
    if cardholder_id is not None:
        owned_values = [
            c.value for c in db.query(models.Credential).filter(models.Credential.cardholder_id == cardholder_id)
        ]
        if not owned_values:
            query = None  # this person owns no credentials — nothing can match
        else:
            # A swipe is always stored as the full "facility-number" the reader
            # reported, but a lenient credential is just the bare number - match
            # both shapes, or a lenient-credential holder has no events at all.
            conditions = [models.AccessEvent.card_number.in_(owned_values)]
            conditions += [
                models.AccessEvent.card_number.like(f"%-{value}") for value in owned_values if "-" not in value
            ]
            query = query.filter(or_(*conditions))
    access_events = query.limit(limit).all() if query is not None else []

    value_to_person = {
        value: (uid, name)
        for value, uid, name in db.query(models.Credential.value, models.Cardholder.id, models.Cardholder.name).join(
            models.Cardholder, models.Credential.cardholder_id == models.Cardholder.id
        )
    }

    def person_for(card_number: str) -> tuple:
        """Same rule as services.cardholder_for_card(): the exact value, else
        the bare-number credential."""
        m = services.CARD_EVENT_PATTERN.match(card_number or "")
        candidates = [card_number] + ([m.group(2)] if m else [])
        return next((value_to_person[c] for c in candidates if c in value_to_person), (None, None))

    results = []
    for e in access_events:
        person_id, person_name = person_for(e.card_number)
        results.append(
            schemas.AccessEventDetailOut(
                id=e.id,
                kind="access",
                door_id=e.door_id,
                door_name=door_names.get(e.door_id, "?"),
                card_number="(redacted)" if redact_card_number else e.card_number,
                person_id=person_id,
                person_name=person_name,
                granted=e.granted,
                detail=e.detail,
                occurred_at=e.occurred_at,
                received_at=e.received_at,
                wave_view_url=wave_link(e.door_id, e.occurred_at),
            )
        )

    if not card_number and cardholder_id is None:
        ctrl_query = db.query(models.ControllerEvent).order_by(models.ControllerEvent.occurred_at.desc())
        if door_id is not None:
            ctrl_query = ctrl_query.filter(models.ControllerEvent.door_id == door_id)
        results.extend(
            schemas.AccessEventDetailOut(
                id=ev.id,
                kind=ev.event_type,
                door_id=ev.door_id,
                door_name=door_names.get(ev.door_id, "?"),
                detail=ev.detail,
                occurred_at=ev.occurred_at,
                received_at=ev.occurred_at,
                wave_view_url=wave_link(ev.door_id, ev.occurred_at),
            )
            for ev in ctrl_query.limit(limit).all()
        )

    results.sort(key=lambda r: r.received_at, reverse=True)
    return results[:limit]


@router.delete("/doors/{door_id}", dependencies=[Depends(require_admin)])
def delete_door(door_id: int, force: bool = False, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """CASCADE on door_id deletes AccessEvent and ControllerEvent, permanently
    destroying audit history.
    Requires explicit ?force=true to delete a door with logged events.
    AuditLogEntry has no FK to Door so it survives the cascade, preserving the
    record that the door existed and was removed.
    """
    door = db.get(models.Door, door_id)
    if not door:
        raise HTTPException(404, "door not found")
    if not force:
        event_count = (
            db.query(models.AccessEvent).filter_by(door_id=door_id).count()
            + db.query(models.ControllerEvent).filter_by(door_id=door_id).count()
        )
        if event_count:
            raise HTTPException(
                409,
                f"this door has {event_count} logged event(s) that will be permanently "
                "deleted along with it - resend with ?force=true to confirm",
            )
    services.record_audit_log(db, actor, "delete_door", "door", door.id, door.name)
    slug = door.slug
    db.delete(door)
    db.commit()
    if mqtt_auth.is_safe_slug(slug):
        mqtt_client.clear_door_topics(slug, mqtt_auth.discovery_topics(slug))
    services._last_published.pop(slug, None)
    mqtt_auth.sync_best_effort(db)  # its controller's ACL no longer includes this door
    return {"ok": True}


# ---- Door tags ------------------------------------------------------------

def _tag_out(tag: models.DoorTag) -> schemas.DoorTagOut:
    return schemas.DoorTagOut(id=tag.id, name=tag.name, door_count=len(tag.doors), on_new_doors=tag.on_new_doors)


@router.put("/door-tags/{tag_id}/new-doors", response_model=schemas.DoorTagOut, dependencies=[Depends(require_admin)])
def set_door_tag_on_new_doors(
    tag_id: int, payload: schemas.DoorTagNewDoorsIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    """Whether create_door puts this tag on every new door."""
    tag = db.get(models.DoorTag, tag_id)
    if not tag:
        raise HTTPException(404, "tag not found")
    tag.on_new_doors = payload.on_new_doors
    services.record_audit_log(
        db, actor, "set_door_tag_on_new_doors", "door_tag", tag.id, tag.name, detail=f"on_new_doors={payload.on_new_doors}"
    )
    db.commit()
    return _tag_out(tag)


@router.get("/door-tags", response_model=list[schemas.DoorTagOut], dependencies=[Depends(require_viewer)])
def list_door_tags(db: Session = Depends(get_db)):
    return [_tag_out(t) for t in db.query(models.DoorTag).order_by(models.DoorTag.name)]


def _clean_tag_name(db: Session, name: str, tag_id: Optional[int] = None) -> str:
    name = name.strip()
    if not name:
        raise HTTPException(400, "name is required")
    clash = db.query(models.DoorTag).filter(func.lower(models.DoorTag.name) == name.lower()).first()
    if clash and clash.id != tag_id:
        raise HTTPException(400, f"a tag named \"{clash.name}\" already exists")
    return name


@router.post("/door-tags", response_model=schemas.DoorTagOut, dependencies=[Depends(require_admin)])
def create_door_tag(payload: schemas.DoorTagIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    tag = models.DoorTag(name=_clean_tag_name(db, payload.name))
    db.add(tag)
    db.flush()
    services.record_audit_log(db, actor, "create_door_tag", "door_tag", tag.id, tag.name)
    db.commit()
    return _tag_out(tag)


@router.put("/door-tags/{tag_id}", response_model=schemas.DoorTagOut, dependencies=[Depends(require_admin)])
def rename_door_tag(tag_id: int, payload: schemas.DoorTagIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    tag = db.get(models.DoorTag, tag_id)
    if not tag:
        raise HTTPException(404, "tag not found")
    old = tag.name
    tag.name = _clean_tag_name(db, payload.name, tag.id)
    services.record_audit_log(db, actor, "rename_door_tag", "door_tag", tag.id, tag.name, detail=f"was {old}")
    db.commit()
    return _tag_out(tag)


@router.delete("/door-tags/{tag_id}", dependencies=[Depends(require_admin)])
def delete_door_tag(tag_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Takes it off every door, job and person too."""
    tag = db.get(models.DoorTag, tag_id)
    if not tag:
        raise HTTPException(404, "tag not found")
    tag.doors = []
    db.execute(models.job_code_door_tags.delete().where(models.job_code_door_tags.c.tag_id == tag.id))
    for grant in db.query(models.CardholderTagGrant).filter_by(tag_id=tag.id):
        grant.cardholder.tag_grants.remove(grant)
    services.record_audit_log(db, actor, "delete_door_tag", "door_tag", tag.id, tag.name)
    db.delete(tag)
    db.flush()
    db.commit()
    services.publish_all_doors(db)
    return {"ok": True}


@router.put("/doors/{door_id}/tags", response_model=schemas.DoorOut, dependencies=[Depends(require_admin)])
def set_door_tags(door_id: int, payload: schemas.DoorTagsIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    door = db.get(models.Door, door_id)
    if not door:
        raise HTTPException(404, "door not found")
    tags = db.query(models.DoorTag).filter(models.DoorTag.id.in_(payload.tag_ids)).all() if payload.tag_ids else []
    if len(tags) != len(set(payload.tag_ids)):
        raise HTTPException(404, "tag not found")
    door.tags = tags
    db.flush()
    services.record_audit_log(
        db, actor, "set_door_tags", "door", door.id, door.name,
        detail=", ".join(sorted(t.name for t in tags)) or "none",
    )
    db.commit()
    services.publish_all_doors(db)
    db.refresh(door)
    return door


# ---- Controllers (ESP32 devices) ----------------------------------------

def _require_door_free_for_relay_0(db: Session, door_id: Optional[int], controller_id: int) -> None:
    """Relay 0 is the one channel firmware drives, and the door on it is
    the controller's identity on the broker (client id and topics both come
    from the door slug). Two controllers sharing one would knock each other
    offline in a loop and share one event-id space."""
    if door_id is None:
        return
    clash = (
        db.query(models.ControllerRelay)
        .filter(
            models.ControllerRelay.relay_index == 0,
            models.ControllerRelay.door_id == door_id,
            models.ControllerRelay.controller_id != controller_id,
        )
        .first()
    )
    if clash:
        raise HTTPException(409, "another controller is already assigned to that door - unassign or delete it first")


def _controllers_for_role(controllers, role: str):
    """A controller's api_key is a live credential (it also derives that
    controller's MQTT password), so no browser session ever sees it. claimed is set from api_key's presence
    before it's nulled out, so the GUI's claimed-vs-unclaimed split still
    works for a role that never sees the key itself (see
    schemas.ControllerOut.claimed)."""
    out = [schemas.ControllerOut.model_validate(c) for c in controllers]
    for c, row in zip(out, controllers, strict=True):
        c.claimed = bool(c.api_key)
        c.link_state, c.link_detail = link_state.for_controller(row)
    # Nulled for every role, admin included: nothing in the GUI reads it, so
    # sending it only exposed it to any future page bug.
    for c in out:
        c.api_key = None
    return out


@router.get(
    "/controllers",
    response_model=list[schemas.ControllerOut],
)
def list_controllers(db: Session = Depends(get_db), role: str = Depends(require_reader)):
    return _controllers_for_role(db.query(models.Controller).order_by(models.Controller.id).all(), role)


@router.get(
    "/controllers/unclaimed",
    response_model=list[schemas.ControllerOut],
)
def list_unclaimed_controllers(db: Session = Depends(get_db), role: str = Depends(require_reader)):
    return _controllers_for_role(
        db.query(models.Controller).filter(models.Controller.api_key.is_(None)).order_by(models.Controller.id).all(), role
    )


@router.get("/controllers/{controller_id}/link-diagnostics", dependencies=[Depends(require_reader)])
def controller_link_diagnostics(controller_id: int, hours: int = 48, db: Session = Depends(get_db)):
    """Why a controller's link drops: the board's own log of Wi-Fi/broker
    drops and roams, Mist's events for it, and the APs it last heard
    (link_diag.py). Newest first."""
    controller = db.get(models.Controller, controller_id)
    if controller is None:
        raise HTTPException(status_code=404, detail="Controller not found")
    hours = max(1, min(hours, 24 * link_diag.LINK_LOG_KEEP_DAYS))
    since = utcnow() - datetime.timedelta(hours=hours)
    rows = (
        db.query(models.ControllerLinkLog)
        .filter(models.ControllerLinkLog.controller_id == controller_id, models.ControllerLinkLog.occurred_at >= since)
        .order_by(models.ControllerLinkLog.occurred_at.desc(), models.ControllerLinkLog.id.desc())
        .limit(500)
        .all()
    )
    scan = None
    if controller.wifi_scan:
        try:
            raw = json.loads(controller.wifi_scan)
        except ValueError:
            raw = None
        if isinstance(raw, dict):
            scan = {
                "at": controller.wifi_scan_at,
                "why": raw.get("why"),
                "current_rssi": raw.get("cur_rssi"),
                "aps": [
                    {
                        "bssid": ap.get("b"),
                        "name": link_diag.ap_name_for_bssid(ap.get("b")),
                        "rssi": ap.get("r"),
                        "channel": ap.get("ch"),
                        "current": ap.get("b") == raw.get("cur"),
                    }
                    for ap in raw.get("aps") or []
                ],
            }

    def ap_label(source: str, bssid: Optional[str]) -> Optional[str]:
        if not bssid:
            return None
        if source == "mist":
            return controller_ap_names.get(bssid) or bssid
        return link_diag.ap_name_for_bssid(bssid) or bssid

    controller_ap_names = services.mist_ap_names_cache()
    return {
        "current": {
            "bssid": controller.wifi_bssid,
            "name": link_diag.ap_name_for_bssid(controller.wifi_bssid),
            "channel": controller.wifi_channel,
            "rssi": controller.wifi_rssi_dbm,
            "mist_ap_name": controller.mist_ap_name,
            "mist_rssi": controller.mist_rssi_dbm,
            "mist_rssi_at": controller.mist_rssi_at,
        },
        "scan": scan,
        "log": [
            {
                "occurred_at": r.occurred_at,
                "source": r.source,
                "kind": r.kind,
                "detail": r.detail,
                "count": r.count,
                "ap": ap_label(r.source, r.bssid),
                "rssi": r.rssi,
            }
            for r in rows
        ],
    }


@router.post(
    "/controllers/{controller_id}/claim",
    response_model=schemas.ControllerOut,
    dependencies=[Depends(require_admin)],
)
def claim_controller(
    controller_id: int, payload: schemas.ClaimIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    controller = db.get(models.Controller, controller_id)
    if not controller:
        raise HTTPException(404, "controller not found")
    if payload.relay_count not in (1, 2, 4):
        raise HTTPException(400, "relay_count must be 1, 2, or 4")
    door_ids = list(payload.door_ids) + [None] * (payload.relay_count - len(payload.door_ids))
    for door_id in door_ids[: payload.relay_count]:
        if door_id is not None and not db.get(models.Door, door_id):
            raise HTTPException(404, f"door {door_id} not found")
    _require_door_free_for_relay_0(db, door_ids[0], controller.id)

    controller.relay_count = payload.relay_count
    controller.reader_type = payload.reader_type
    controller.api_key = secrets.token_hex(16)
    controller.api_key_delivered_at = None  # fresh key — allow one more /announce delivery
    # Re-claiming an already-claimed controller replaces its relay rows.
    # SQLAlchemy's cascade="all, delete-orphan" doesn't guarantee the old
    # rows' DELETEs flush before the new ones' INSERTs within one commit -
    # in practice it emits inserts first, which trips
    # uq_controller_relay_index (same controller_id/relay_index still
    # present). Clearing and flushing first removes that race.
    controller.relays = []
    db.flush()
    controller.relays = [
        models.ControllerRelay(relay_index=i, door_id=door_ids[i])
        for i in range(payload.relay_count)
    ]
    services.record_audit_log(
        db, actor, "claim_controller", "controller", controller.id, controller.mac_address,
        detail=f"{payload.relay_count} relay(s), reader={payload.reader_type}",
    )
    db.commit()
    db.refresh(controller)
    mqtt_auth.sync_best_effort(db)  # the new controller's broker login + ACL
    return _controllers_for_role([controller], "admin")[0]


@router.post(
    "/controllers/{controller_id}/reset-claim-secret",
    response_model=schemas.ControllerOut,
    dependencies=[Depends(require_admin)],
)
def reset_claim_secret(controller_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Clear claim_secret and claim_secret_issued_at to force a fresh first
    contact on the next announce call.
    This re-mints a secret and delivers the api_key if the door and api_key
    are already assigned.
    Harmless to call on a controller that was never stuck.
    """
    controller = db.get(models.Controller, controller_id)
    if not controller:
        raise HTTPException(404, "controller not found")
    controller.claim_secret = None
    controller.claim_secret_issued_at = None
    services.record_audit_log(
        db, actor, "reset_claim_secret", "controller", controller.id, controller.mac_address,
    )
    db.commit()
    db.refresh(controller)
    return _controllers_for_role([controller], "admin")[0]


@router.put(
    "/controllers/{controller_id}/relays/{relay_index}",
    response_model=schemas.ControllerOut,
    dependencies=[Depends(require_admin)],
)
def assign_controller_relay(
    controller_id: int, relay_index: int, payload: schemas.RelayAssignIn, db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
):
    controller = db.get(models.Controller, controller_id)
    if not controller:
        raise HTTPException(404, "controller not found")
    relay = next((r for r in controller.relays if r.relay_index == relay_index), None)
    if not relay:
        raise HTTPException(404, "relay not found on this controller")
    door = db.get(models.Door, payload.door_id) if payload.door_id is not None else None
    if payload.door_id is not None and not door:
        raise HTTPException(404, "door not found")
    if relay_index == 0:
        _require_door_free_for_relay_0(db, payload.door_id, controller.id)

    relay.door_id = payload.door_id
    services.record_audit_log(
        db, actor, "assign_controller_relay", "controller", controller.id, controller.mac_address,
        detail=f"relay {relay_index} -> {door.name if door else 'unassigned'}",
    )
    db.commit()
    db.refresh(controller)
    mqtt_auth.sync_best_effort(db)  # its ACL follows the door it's now assigned to
    return _controllers_for_role([controller], "admin")[0]


@router.delete("/controllers/{controller_id}", dependencies=[Depends(require_admin)])
def delete_controller(controller_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    controller = db.get(models.Controller, controller_id)
    if not controller:
        raise HTTPException(404, "controller not found")
    services.record_audit_log(db, actor, "delete_controller", "controller", controller.id, controller.mac_address)
    db.delete(controller)
    db.commit()
    mqtt_auth.sync_best_effort(db)  # revoke its broker login + ACL immediately
    return {"ok": True}


@router.post("/controllers/{controller_id}/restart", dependencies=[Depends(require_admin)])
def restart_controller(controller_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Manual counterpart to services.py's heap_watch_loop automation -
    same MQTT command, just admin-triggered instead of threshold-triggered.
    Door access itself is unaffected either way (card matching is local),
    but reporting/OTA/remote-commands go dark for the ~10-30s reboot."""
    controller = db.get(models.Controller, controller_id)
    if not controller:
        raise HTTPException(404, "controller not found")
    door = controller.primary_door
    if not door:
        raise HTTPException(409, "controller has no door assigned on relay 0 - nothing to address it by")
    services.record_audit_log(db, actor, "restart_controller", "controller", controller.id, controller.mac_address)
    db.commit()
    if not mqtt_client.restart_controller(door.slug):
        raise HTTPException(503, BROKER_DOWN)
    return {"ok": True}


@router.put("/controllers/{controller_id}/ota-channel", dependencies=[Depends(require_admin)])
def set_controller_ota_channel(
    controller_id: int,
    payload: schemas.OtaChannelIn,
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
):
    """Puts one controller on the "candidate" (test) firmware channel, or back
    on "release". Takes effect on its next allow-list poll (about 20 minutes)
    or right away with a restart. Does not touch any other controller."""
    controller = db.get(models.Controller, controller_id)
    if not controller:
        raise HTTPException(404, "controller not found")
    if controller.api_key is None:
        raise HTTPException(409, "claim this controller before offering it firmware")
    previous = controller.ota_channel
    controller.ota_channel = payload.channel
    services.record_audit_log(
        db, actor, "set_ota_channel", "controller", controller.id, controller.mac_address,
        detail=f"{previous} -> {payload.channel}",
    )
    db.commit()
    return {"ok": True, "ota_channel": controller.ota_channel}


@router.put("/controllers/{controller_id}/wifi-tx-power", dependencies=[Depends(require_admin)])
def set_controller_wifi_tx_power(
    controller_id: int,
    payload: schemas.WifiTxPowerIn,
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
):
    """Sets one controller's Wi-Fi transmit power: "max", "auto", or a fixed
    level in dBm. The board picks it up on its next allow-list poll (about 20
    minutes) or at its next restart, and remembers it across reboots."""
    controller = db.get(models.Controller, controller_id)
    if not controller:
        raise HTTPException(404, "controller not found")
    previous = controller.wifi_tx_power_setting
    controller.wifi_tx_power_setting = payload.setting
    services.record_audit_log(
        db, actor, "set_wifi_tx_power", "controller", controller.id, controller.mac_address,
        detail=f"{previous} -> {payload.setting}",
    )
    db.commit()
    return {"ok": True, "wifi_tx_power_setting": controller.wifi_tx_power_setting}


# ---- Updates (facility-code approvals) -----------------------------------
# A "pending" item is derived from Credential data; it has no table.
# services.record_observed_facility_code() fills observed_facility_code.

def _pending_facility_code_credentials(db: Session):
    return (
        db.query(models.Credential)
        .filter(
            models.Credential.type == "badge",
            ~models.Credential.value.contains("-"),
            models.Credential.observed_facility_code.isnot(None),
        )
        .all()
    )


@router.get(
    "/updates/facility-codes",
    response_model=list[schemas.FacilityCodeUpdateOut],
    dependencies=[Depends(require_admin)],
)
def list_facility_code_updates(db: Session = Depends(get_db)):
    return [
        schemas.FacilityCodeUpdateOut(
            credential_id=c.id,
            cardholder_id=c.cardholder_id,
            cardholder_name=c.cardholder.name,
            current_value=c.value,
            observed_facility_code=c.observed_facility_code,
            proposed_value=f"{c.observed_facility_code}-{c.value}",
        )
        for c in _pending_facility_code_credentials(db)
    ]


@router.post(
    "/updates/facility-codes/{credential_id}/approve",
    dependencies=[Depends(require_admin)],
)
def approve_facility_code_update(credential_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    credential = db.get(models.Credential, credential_id)
    if not credential:
        raise HTTPException(404, "credential not found")
    if not credential.observed_facility_code:
        raise HTTPException(400, "no pending facility-code observation for this credential")
    if "-" in credential.value:
        raise HTTPException(400, "this credential already includes a facility code")
    new_value = f"{credential.observed_facility_code}-{credential.value}"
    existing = db.query(models.Credential).filter_by(value=new_value).first()
    if existing and existing.id != credential.id:
        raise HTTPException(400, "that composed value is already assigned to someone — check for a duplicate card")

    old_value = credential.value
    credential.value = new_value
    credential.observed_facility_code = None
    services.record_audit_log(
        db, actor, "approve_facility_code", "credential", credential.id, new_value, detail=f"was {old_value}"
    )
    db.commit()
    services.publish_all_doors(db)
    return {"ok": True, "value": new_value}


@router.post(
    "/updates/facility-codes/{credential_id}/dismiss",
    dependencies=[Depends(require_admin)],
)
def dismiss_facility_code_update(credential_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    credential = db.get(models.Credential, credential_id)
    if not credential:
        raise HTTPException(404, "credential not found")
    credential.observed_facility_code = None
    services.record_audit_log(db, actor, "dismiss_facility_code", "credential", credential.id, credential.value)
    db.commit()
    return {"ok": True}


# ---- Audit log -------------------------------------------------------------
# Read-only audit log for cardholder, credential, group, door, controller
# mutations and lockdowns.
# Requires require_reader (admin + monitor); approvers lack access as their
# role is limited to the provisioning review queue.
# This endpoint is in the top-level nav, not Settings, so monitor sessions can
# reach it.
# Limit defaults to 200, clamped to [1, 1000].
@router.get(
    "/audit-log",
    response_model=list[schemas.AuditLogEntryOut],
    dependencies=[Depends(require_reader)],
)
def list_audit_log(limit: int = 200, db: Session = Depends(get_db)):
    return (
        db.query(models.AuditLogEntry)
        .order_by(models.AuditLogEntry.created_at.desc())
        .limit(max(1, min(limit, 1000)))
        .all()
    )
