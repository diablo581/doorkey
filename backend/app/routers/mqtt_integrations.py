import secrets

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import models, mqtt_auth, schemas, services
from ..auth import get_actor, require_admin
from ..database import get_db
from ..clock import utcnow

# Named, admin-issued MQTT logins for external integrations (Home Assistant
# first, but this is generic - see models.MqttIntegration's own docstring
# for the permission-tier design and why lockdown/restart/allow-list are
# never exposed regardless of tier). require_admin only, no approver/
# monitor access - same reasoning as routers/wave.py: this is Settings-tab
# configuration that hands out a live credential, not a review-loop
# endpoint. mqtt_auth.sync_best_effort() is called after every mutation so
# the broker's passwd/acl files reflect the change immediately rather than
# waiting for the periodic sync loop.
router = APIRouter(prefix="/api/admin/mqtt-integrations", tags=["mqtt-integrations"])


def _out(integ: models.MqttIntegration) -> schemas.MqttIntegrationOut:
    return schemas.MqttIntegrationOut(
        id=integ.id,
        name=integ.name,
        username=mqtt_auth.integration_username(integ),
        permission=integ.permission,
        created_at=integ.created_at,
        rotated_at=integ.rotated_at,
    )


def _credential_out(integ: models.MqttIntegration) -> schemas.MqttIntegrationCredentialOut:
    password = mqtt_auth.integration_password(integ)
    if not password:
        # Only possible if MQTT_DEVICE_SECRET/ADMIN_API_KEY is somehow
        # unset at this point - both are required at backend startup, so
        # this is defensive, not an expected runtime path.
        raise HTTPException(500, "could not derive an MQTT password - server misconfigured")
    return schemas.MqttIntegrationCredentialOut(**_out(integ).model_dump(), password=password)


def _get_or_404(db: Session, integration_id: int) -> models.MqttIntegration:
    integ = db.get(models.MqttIntegration, integration_id)
    if not integ:
        raise HTTPException(404, "integration not found")
    return integ


@router.get("", response_model=list[schemas.MqttIntegrationOut], dependencies=[Depends(require_admin)])
def list_integrations(db: Session = Depends(get_db)):
    rows = db.query(models.MqttIntegration).order_by(models.MqttIntegration.id).all()
    return [_out(r) for r in rows]


@router.post("", response_model=schemas.MqttIntegrationCredentialOut, dependencies=[Depends(require_admin)])
def create_integration(
    payload: schemas.MqttIntegrationCreate, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    integ = models.MqttIntegration(
        name=payload.name, permission=payload.permission, secret_key=secrets.token_hex(16)
    )
    db.add(integ)
    db.flush()  # need integ.id for the audit log / username before commit
    services.record_audit_log(db, actor, "create_mqtt_integration", "mqtt_integration", integ.id, integ.name,
                              detail=f"permission={integ.permission}")
    db.commit()
    db.refresh(integ)
    mqtt_auth.sync_best_effort(db)
    return _credential_out(integ)


@router.post(
    "/{integration_id}/rotate",
    response_model=schemas.MqttIntegrationCredentialOut,
    dependencies=[Depends(require_admin)],
)
def rotate_integration(integration_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    integ = _get_or_404(db, integration_id)
    integ.secret_key = secrets.token_hex(16)
    integ.rotated_at = utcnow()
    services.record_audit_log(db, actor, "rotate_mqtt_integration", "mqtt_integration", integ.id, integ.name)
    db.commit()
    db.refresh(integ)
    mqtt_auth.sync_best_effort(db)
    return _credential_out(integ)


@router.put("/{integration_id}", response_model=schemas.MqttIntegrationOut, dependencies=[Depends(require_admin)])
def update_integration(
    integration_id: int,
    payload: schemas.MqttIntegrationUpdate,
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
):
    integ = _get_or_404(db, integration_id)
    if payload.name is not None:
        integ.name = payload.name
    if payload.permission is not None:
        integ.permission = payload.permission
    services.record_audit_log(db, actor, "update_mqtt_integration", "mqtt_integration", integ.id, integ.name,
                              detail=f"permission={integ.permission}")
    db.commit()
    db.refresh(integ)
    mqtt_auth.sync_best_effort(db)  # permission may have changed, re-render the ACL
    return _out(integ)


@router.delete("/{integration_id}", dependencies=[Depends(require_admin)])
def delete_integration(integration_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    integ = _get_or_404(db, integration_id)
    name = integ.name
    db.delete(integ)
    services.record_audit_log(db, actor, "delete_mqtt_integration", "mqtt_integration", integration_id, name)
    db.commit()
    mqtt_auth.sync_best_effort(db)
    return {"ok": True}
