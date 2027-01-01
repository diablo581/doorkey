"""How long events and audit entries are kept, and the space they take."""

import asyncio
import datetime
import logging

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from . import link_diag, models
from .clock import utcnow
from .database import SessionLocal

logger = logging.getLogger("history")

# (table, its time column, name in the GUI)
PRUNED = (
    (models.AccessEvent, models.AccessEvent.received_at, "Door events"),
    (models.ControllerEvent, models.ControllerEvent.occurred_at, "Controller events"),
    (models.AuditLogEntry, models.AuditLogEntry.created_at, "Audit log"),
)
LINK_LOG = (models.ControllerLinkLog, models.ControllerLinkLog.occurred_at, "Controller connection log")


def prune(db: Session, days: int) -> int:
    """Deletes what is older than `days` and returns how many rows went."""
    if days <= 0:
        return 0
    cutoff = utcnow() - datetime.timedelta(days=days)
    deleted = 0
    for model, when, _ in PRUNED:
        query = db.query(model).filter(when < cutoff)
        if model is models.ControllerEvent:
            # link_state.py reads a door's last online/offline from here, however old.
            latest = db.query(func.max(model.id)).group_by(model.door_id, model.event_type)
            query = query.filter(model.id.notin_(latest.scalar_subquery()))
        deleted += query.delete(synchronize_session=False)
    db.commit()
    return deleted


def usage(db: Session) -> dict:
    postgres = db.get_bind().dialect.name == "postgresql"
    tables = []
    for model, when, label in (*PRUNED, LINK_LOG):
        rows, oldest = db.query(func.count(model.id), func.min(when)).one()
        size = None
        if postgres:
            size = db.execute(text("select pg_total_relation_size(to_regclass(:t))"), {"t": model.__tablename__}).scalar()
        tables.append({
            "label": label, "rows": rows, "oldest": oldest, "bytes": size,
            "fixed_days": link_diag.LINK_LOG_KEEP_DAYS if model is models.ControllerLinkLog else None,
        })
    total = db.execute(text("select pg_database_size(current_database())")).scalar() if postgres else None
    return {"tables": tables, "database_bytes": total}


def _tick() -> None:
    db = SessionLocal()
    try:
        settings = db.get(models.AppSettings, 1)
        deleted = prune(db, settings.history_days if settings else 180)
        if deleted:
            logger.info("Deleted %d old event and audit rows", deleted)
    except Exception:
        logger.exception("history prune failed")
    finally:
        db.close()


async def prune_loop() -> None:
    await asyncio.sleep(600)
    while True:
        await asyncio.to_thread(_tick)
        await asyncio.sleep(86400)
