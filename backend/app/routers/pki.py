from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import models, pki_files, services
from ..auth import get_actor, require_admin
from ..database import get_db

router = APIRouter(prefix="/api/admin/pki", tags=["pki"])


class ExtraNamesIn(BaseModel):
    extra_names: list[str] = []


def _backend_host(db: Session):
    settings = db.get(models.FirmwareSettings, 1)
    return settings.backend_host if settings else None


@router.get("/status", dependencies=[Depends(require_admin)])
def pki_status(db: Session = Depends(get_db)):
    status = pki_files.read_status()
    status["extra_names"] = pki_files.get_extra_names()
    status["backend_host"] = _backend_host(db)
    return status


@router.get("/ca.pem", dependencies=[Depends(require_admin)])
def download_ca():
    """The public CA certificate - what Home Assistant (or any other MQTT
    client) needs to trust the broker's TLS listener. Not a secret."""
    pem = pki_files.read_ca_pem()
    if not pem:
        raise HTTPException(503, "the certificate authority isn't ready yet")
    return Response(
        pem,
        media_type="application/x-pem-file",
        headers={"Content-Disposition": 'attachment; filename="door-access-ca.pem"'},
    )


@router.put("/names", dependencies=[Depends(require_admin)])
def set_extra_names(payload: ExtraNamesIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Extra hostnames/IPs the server certificate should also cover (e.g.
    both a DNS name and a bare IP devices might be pointed at)."""
    names = pki_files.write_names(_backend_host(db), payload.extra_names)
    services.record_audit_log(db, actor, "update_pki_names", "pki", detail=", ".join(names))
    db.commit()
    return {"names": names}


@router.post("/reissue", dependencies=[Depends(require_admin)])
def reissue(db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Re-issue the server certificate now (same CA, so no device needs
    touching). Also re-syncs which names it must cover."""
    pki_files.write_names(_backend_host(db))
    pki_files.request_reissue()
    services.record_audit_log(db, actor, "reissue_server_certificate", "pki")
    db.commit()
    return {"ok": True}
