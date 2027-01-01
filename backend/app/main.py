import asyncio
import logging

from fastapi import FastAPI

from . import history, link_state, mqtt_auth, mqtt_client, notifications, pki_files, services
from .database import Base, engine
from .routers import admin, controller, firmware, gui_auth, mist, mqtt_integrations, pki, provision, cardholder_provisioning, sso, wave
from .routers import notifications as notifications_router

# Python's default root level (WARNING) would hide every logger.info() from
# `docker compose logs`.
logging.basicConfig(level=logging.INFO)

Base.metadata.create_all(bind=engine)

app = FastAPI(title="School Door Access")

app.include_router(admin.router)
app.include_router(controller.router)
app.include_router(provision.router)
app.include_router(firmware.router)
app.include_router(firmware.download_router)
app.include_router(gui_auth.router)
app.include_router(sso.router)
app.include_router(sso.admin_router)
app.include_router(cardholder_provisioning.router)
app.include_router(wave.router)
app.include_router(mist.router)
app.include_router(mqtt_integrations.router)
app.include_router(pki.router)
app.include_router(notifications_router.router)


_background_tasks: set = set()


@app.on_event("startup")
def on_startup():
    _sync_pki_names()
    _sync_mqtt_auth()  # before connecting: our own broker login has to exist first
    mqtt_client.connect()
    notifications.start_worker()
    for loop in (
        services.hold_expiry_loop,
        services.lockdown_expiry_loop,
        services.schedule_recompute_loop,
        services.mqtt_auth_sync_loop,
        services.heap_watch_loop,
        services.mist_sync_loop,
        services.cardholder_provisioning_check_loop,
        services.renewal_loop,
        link_state.watch_loop,
        history.prune_loop,
        notifications.pki_watch_loop,
        notifications.backup_watch_loop,
    ):
        # Held in a set: asyncio keeps only a weak reference to a task, so
        # one nothing else refers to can be garbage-collected mid-run.
        _background_tasks.add(asyncio.create_task(loop()))


def _sync_mqtt_auth():
    """Regenerate the broker's per-controller credential files right at
    startup so a fresh install (or a wiped auth directory) works without
    waiting for the periodic loop. Best-effort: never blocks startup."""
    from .database import SessionLocal

    db = SessionLocal()
    try:
        mqtt_auth.sync_best_effort(db)
    finally:
        db.close()


def _sync_pki_names():
    """Make sure the pki service knows which hostname the server cert
    must cover, even on an install that predates it or after its control
    directory was wiped. Best-effort: never blocks startup."""
    from . import models
    from .database import SessionLocal

    db = SessionLocal()
    try:
        settings = db.get(models.FirmwareSettings, 1)
        if settings and settings.backend_host:
            pki_files.sync_names_best_effort(settings.backend_host)
    except Exception:
        logging.getLogger("pki").exception("could not sync certificate names at startup")
    finally:
        db.close()


@app.get("/health")
def health():
    return {"ok": True}
