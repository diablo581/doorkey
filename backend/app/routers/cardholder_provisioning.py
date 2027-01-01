import base64
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
import urllib.parse
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import case, delete, insert, select
from sqlalchemy.orm import Session

from .. import models, schemas, services, tag_access
from ..auth import get_actor, require_admin, require_admin_or_approver, require_viewer
from ..database import get_db
from ..clock import utcnow

# Not named provisioning.py - routers/provision.py already exists for the
# unrelated ESP32 device-claim flow (a controller announcing/being claimed
# onto a door), which has nothing to do with this (people data from
# RapidIdentity Connect).
logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin/cardholder-provisioning", tags=["cardholder-provisioning"])

REQUEST_TIMEOUT_S = 30.0
MAX_ERROR_BODY_CHARS = 2000


def _get_settings(db: Session) -> models.CardholderProvisioningSettings:
    settings = db.get(models.CardholderProvisioningSettings, 1)
    if not settings:
        settings = models.CardholderProvisioningSettings(id=1)
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


def _settings_out(settings: models.CardholderProvisioningSettings) -> schemas.CardholderProvisioningSettingsOut:
    return schemas.CardholderProvisioningSettingsOut(
        server_url=settings.server_url,
        consumer_key=settings.consumer_key,
        consumer_secret_set=bool(settings.consumer_secret),
        excluded_job_codes=_decode_codes(settings.excluded_job_codes),
        excluded_location_codes=_decode_codes(settings.excluded_location_codes),
        last_checked_at=settings.last_checked_at,
        updated_at=settings.updated_at,
    )


@router.get(
    "/settings",
    response_model=schemas.CardholderProvisioningSettingsOut,
    dependencies=[Depends(require_admin)],
)
def get_settings(db: Session = Depends(get_db)):
    return _settings_out(_get_settings(db))


@router.get(
    "/last-checked",
    response_model=schemas.ProvisioningLastCheckedOut,
    dependencies=[Depends(require_viewer)],
)
def get_last_checked(db: Session = Depends(get_db)):
    """Separate from GET /settings (admin-only) so
    the Updates tab can show "last checked at" to an approver or monitor
    too, without handing them anything sensitive."""
    settings = _get_settings(db)
    return schemas.ProvisioningLastCheckedOut(last_checked_at=settings.last_checked_at)


@router.put(
    "/settings",
    response_model=schemas.CardholderProvisioningSettingsOut,
    dependencies=[Depends(require_admin)],
)
def update_settings(
    payload: schemas.CardholderProvisioningSettingsIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    settings = _get_settings(db)
    old_excluded = (
        set(_decode_codes(settings.excluded_job_codes)),
        set(_decode_codes(settings.excluded_location_codes)),
    )
    data = payload.model_dump()
    if not data["consumer_secret"]:
        del data["consumer_secret"]
    excluded_job_codes = data.pop("excluded_job_codes")
    excluded_location_codes = data.pop("excluded_location_codes")
    for field, value in data.items():
        setattr(settings, field, value)
    new_job = sorted({c.strip() for c in excluded_job_codes if c and c.strip()})
    new_loc = sorted({c.strip() for c in excluded_location_codes if c and c.strip()})
    settings.excluded_job_codes = _encode_codes(new_job)
    settings.excluded_location_codes = _encode_codes(new_loc)
    settings.updated_at = utcnow()
    services.record_audit_log(
        db, actor, "update_provisioning_settings", "provisioning_settings", detail=f"server={payload.server_url}"
    )
    db.commit()
    db.refresh(settings)

    # A changed exclude list only reaches pending rows when run_check() sees
    # those people again, and an incremental check returns only people who
    # changed. So do a full resync here; it is quick and sends no email.
    if (set(new_job), set(new_loc)) != old_excluded and settings.server_url and settings.consumer_key and settings.consumer_secret:
        run_check(db, since_override=EPOCH_SINCE_TIME)

    return _settings_out(settings)


def _percent_encode(value: str) -> str:
    # RFC 5849 3.6: everything except the RFC 3986 unreserved characters
    # (letters, digits, - . _ ~) is percent-encoded - including / + and *,
    # which quote()'s default safe set would leave alone.
    return urllib.parse.quote(str(value), safe="~")


def _oauth1_authorization_header(
    method: str, url: str, consumer_key: str, consumer_secret: str
) -> str:
    """Two-legged OAuth 1.0a (consumer-only, no access token) per this
    feed's securitySchemes doc: HMAC-SHA1 over method+url+params, signing
    key = percentEncode(consumer_secret) + "&" (empty token secret)."""
    base_url, _, query = url.partition("?")
    oauth_params = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_version": "1.0",
    }
    all_params = dict(oauth_params)
    if query:
        for kv in query.split("&"):
            if not kv:
                continue
            k, _, v = kv.partition("=")
            all_params[urllib.parse.unquote(k)] = urllib.parse.unquote(v)

    param_str = "&".join(
        f"{_percent_encode(k)}={_percent_encode(v)}" for k, v in sorted(all_params.items())
    )
    base_string = "&".join(
        [method.upper(), _percent_encode(base_url), _percent_encode(param_str)]
    )
    signing_key = _percent_encode(consumer_secret) + "&"
    signature = base64.b64encode(
        hmac.new(signing_key.encode(), base_string.encode(), hashlib.sha1).digest()
    ).decode()
    oauth_params["oauth_signature"] = signature

    return "OAuth " + ", ".join(
        f'{_percent_encode(k)}="{_percent_encode(v)}"' for k, v in sorted(oauth_params.items())
    )


# yyyyMMddHHmmssZ before the feed could possibly have any real data -
# "give me every record that's ever changed" in resync mode, same as
# test_connection's sinceTime, so this never touches the real delta cursor.
EPOCH_SINCE_TIME = "19700101000000Z"

# A full check that is missing more known people than this is taken for a feed
# fault, and nobody is flagged as gone.
MAX_VANISHED_SHARE = 0.2
MAX_VANISHED = 5  # so a handful of leavers still counts in a small list


class FeedError(Exception):
    """Anything that went wrong calling/parsing the feed - callers turn this
    into their own ok=False response rather than a 500, so a downstream
    RapidIdentity/network hiccup never crashes the admin API call."""


def _call_feed(
    settings: models.CardholderProvisioningSettings, since_time: str
) -> list[dict]:
    # sinceTime is always passed - it's the feed's resync mode, which does
    # not touch the server-side delta cursor, unlike a bare call. Nothing
    # in this router may ever call the bare delta endpoint.
    url = f"{settings.server_url.rstrip('/')}/changedUsers?sinceTime={since_time}"
    auth_header = _oauth1_authorization_header(
        "POST", url, settings.consumer_key, settings.consumer_secret
    )
    try:
        # RapidIdentity Connect's REST layer 415s a POST with no
        # Content-Type at all, even though this call has no body of its
        # own (confirmed live against a real tenant) - it's evaluating
        # media-type negotiation before it gets far enough to notice the
        # body is empty.
        resp = httpx.post(
            url,
            headers={
                "Authorization": auth_header,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=REQUEST_TIMEOUT_S,
        )
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise FeedError(f"could not reach the feed: {exc}") from exc

    if resp.status_code != 200:
        raise FeedError(resp.text[:MAX_ERROR_BODY_CHARS])

    try:
        records = resp.json()
        if not isinstance(records, list):
            raise ValueError("expected a JSON array")
    except (ValueError, TypeError) as exc:
        raise FeedError(f"unexpected response body: {exc}") from exc

    return records


@router.post(
    "/test-connection",
    response_model=schemas.CardholderProvisioningTestOut,
    dependencies=[Depends(require_admin)],
)
def test_connection(payload: schemas.CardholderProvisioningTestIn, db: Session = Depends(get_db)):
    settings = _get_settings(db)
    if not settings.server_url or not settings.consumer_key or not settings.consumer_secret:
        raise HTTPException(400, "set server address, consumer key, and consumer secret first")

    try:
        records = _call_feed(settings, payload.since_time)
    except FeedError as exc:
        return schemas.CardholderProvisioningTestOut(ok=False, error=str(exc))

    return schemas.CardholderProvisioningTestOut(
        ok=True, status_code=200, record_count=len(records), sample=records[:20]
    )


def _normalize_location_codes(raw) -> list[str]:
    """The feed's idautoPersonLocCodes field is a bare string for a person
    with one location, or a JSON array for someone with several (confirmed
    live against the district's real feed - about 6% of records currently
    report more than one). Normalizes either shape to a sorted, deduped,
    non-empty list of strings so every caller only has to handle one type."""
    if raw is None:
        values = []
    elif isinstance(raw, list):
        values = raw
    else:
        values = [raw]
    return sorted({str(v).strip() for v in values if v is not None and str(v).strip()})


def _raw_job_code(record: dict):
    """A feed record's job code(s). Prefers the multi-valued
    idautoPersonJobCodes (every job the person holds, including extra duty
    such as coaching) and falls back to the single-valued
    idautoPersonJobCode (primary job only), so DoorKey works whichever one
    the feed query returns. Key names are matched ignoring case. None if
    the record has neither, or both are empty."""
    by_name = {k.lower(): v for k, v in record.items() if isinstance(k, str)}
    for name in ("idautopersonjobcodes", "idautopersonjobcode"):
        value = by_name.get(name)
        if _split_job_codes(value):
            return value
    return None


def _split_job_codes(raw) -> list[str]:
    """idautoPersonJobCode as one sorted, deduped list. The feed sends a
    single string today; a list or a comma-joined string is accepted too."""
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else str(raw).split(",")
    return sorted({str(c).strip() for c in items if str(c).strip()})


def _encode_codes(codes: list[str]) -> str | None:
    return ",".join(codes) if codes else None


def _decode_codes(value: str | None) -> list[str]:
    return [c for c in (value or "").split(",") if c]


def _raw_location_codes(record: dict):
    # idautoPersonLocCode (singular) was the field name before the
    # district's feed was upgraded to support multiple locations per
    # person - fall back to it in case an older/unmigrated tenant is ever
    # pointed at this same code path.
    return record.get("idautoPersonLocCodes", record.get("idautoPersonLocCode"))


@router.get(
    "/location-codes",
    response_model=schemas.LocationCodesOut,
    dependencies=[Depends(require_admin)],
)
def list_known_location_codes(db: Session = Depends(get_db)):
    """Distinct idautoPersonLocCodes values actually seen in the feed, so the
    mapping screen can show a row for every code that exists out there - not
    just the ones an admin has already mapped."""
    settings = _get_settings(db)
    if not settings.server_url or not settings.consumer_key or not settings.consumer_secret:
        return schemas.LocationCodesOut(ok=False, error="cardholder provisioning server is not configured yet")

    try:
        records = _call_feed(settings, EPOCH_SINCE_TIME)
    except FeedError as exc:
        return schemas.LocationCodesOut(ok=False, error=str(exc))

    codes: set[str] = set()
    for r in records:
        if isinstance(r, dict):
            codes.update(_normalize_location_codes(_raw_location_codes(r)))
    return schemas.LocationCodesOut(ok=True, codes=sorted(codes))


@router.get(
    "/job-codes",
    response_model=schemas.LocationCodesOut,
    dependencies=[Depends(require_admin)],
)
def list_known_job_codes(db: Session = Depends(get_db)):
    """Distinct idautoPersonJobCode values actually seen in the feed, so the
    Settings tab's "Job Codes to Exclude" picker shows every real code that
    exists out there - not just ones already excluded. Reuses LocationCodesOut
    (its {ok, codes, error} shape has nothing location-specific about it)
    rather than adding a near-duplicate schema."""
    settings = _get_settings(db)
    if not settings.server_url or not settings.consumer_key or not settings.consumer_secret:
        return schemas.LocationCodesOut(ok=False, error="cardholder provisioning server is not configured yet")

    try:
        records = _call_feed(settings, EPOCH_SINCE_TIME)
    except FeedError as exc:
        return schemas.LocationCodesOut(ok=False, error=str(exc))

    codes: set[str] = set()
    for r in records:
        if isinstance(r, dict):
            codes.update(_split_job_codes(_raw_job_code(r)))
    return schemas.LocationCodesOut(ok=True, codes=sorted(codes))


# ---- Location code -> building, for door-tag access -------------------

@router.get(
    "/location-buildings",
    response_model=list[schemas.LocationDoorMappingOut],
    dependencies=[Depends(require_admin)],
)
def list_location_buildings(db: Session = Depends(get_db)):
    return db.query(models.LocationDoorMapping).order_by(models.LocationDoorMapping.location_code).all()


@router.put(
    "/location-buildings/{location_code}",
    response_model=Optional[schemas.LocationDoorMappingOut],
    dependencies=[Depends(require_admin)],
)
def set_location_building(
    location_code: str, payload: schemas.LocationDoorMappingIn,
    db: Session = Depends(get_db), actor: str = Depends(get_actor),
):
    """Which building a location code means for door tags ("060" -> HS),
    or every building. No building and not all = clear it (the row itself
    is kept while it still carries a name)."""
    location_code = location_code.strip()
    if not location_code:
        raise HTTPException(400, "location code is required")
    building = (payload.door_location or "").strip() or None
    row = db.query(models.LocationDoorMapping).filter_by(location_code=location_code).first()
    if not building and not payload.all_locations:
        if row:
            services.record_audit_log(db, actor, "clear_location_building", "location_mapping",
                                      target_label=location_code)
            if row.name:
                row.door_location = None
                row.all_locations = False
            else:
                db.delete(row)
            db.commit()
            services.publish_all_doors(db)
            return row if row.name else None
        return None
    if not row:
        row = models.LocationDoorMapping(location_code=location_code)
        db.add(row)
    row.all_locations = payload.all_locations
    row.door_location = None if payload.all_locations else building
    services.record_audit_log(
        db, actor, "set_location_building", "location_mapping", target_label=location_code,
        detail="all buildings" if payload.all_locations else f"building={building}",
    )
    db.commit()
    services.publish_all_doors(db)
    db.refresh(row)
    return row


@router.put(
    "/location-buildings/{location_code}/name",
    response_model=Optional[schemas.LocationDoorMappingOut],
    dependencies=[Depends(require_admin)],
)
def set_location_name(
    location_code: str, payload: schemas.LocationNameIn,
    db: Session = Depends(get_db), actor: str = Depends(get_actor),
):
    """A friendly name for a location code ("060" -> "Central High
    School"), shown wherever the code is. Display only. Blank clears it."""
    location_code = location_code.strip()
    if not location_code:
        raise HTTPException(400, "location code is required")
    name = (payload.name or "").strip() or None
    row = db.query(models.LocationDoorMapping).filter_by(location_code=location_code).first()
    if not row:
        if not name:
            return None
        row = models.LocationDoorMapping(location_code=location_code)
        db.add(row)
    row.name = name
    services.record_audit_log(
        db, actor, "set_location_name", "location_mapping", target_label=location_code, detail=f"name={name or '-'}"
    )
    if not name and not row.door_location and not row.all_locations:
        db.delete(row)
        db.commit()
        return None
    db.commit()
    db.refresh(row)
    return row


def _location_names(db: Session) -> dict[str, str]:
    return {
        code: name for code, name in
        db.query(models.LocationDoorMapping.location_code, models.LocationDoorMapping.name)
        if name
    }


def _codes_text(codes, names: dict[str, str]) -> str:
    return ", ".join(f"{c} ({names[c]})" if c in names else c for c in codes) or "(none)"


# ---- Job code titles ---------------------------------------------------
# The feed reports a bare idautoPersonJobCode ("7241"); an admin can give
# each code a readable title so the Updates tab says what it means. Display
# only - nothing here changes who is provisioned or into which group.

def _job_titles(db: Session) -> dict[str, str]:
    return dict(db.query(models.JobCodeTitle.job_code, models.JobCodeTitle.title).all())


@router.get(
    "/job-titles",
    response_model=list[schemas.JobCodeTitleOut],
    # Readable by every GUI role: the Cardholders and Updates tabs label job
    # codes with these titles, and a title is not sensitive.
    dependencies=[Depends(require_viewer)],
)
def list_job_titles(db: Session = Depends(get_db)):
    """Every titled job code plus every code in use, from the database only
    (no feed call). In use = an active cardholder has it, or an item on the
    Updates tab does. A code in use with no title comes back with title ""."""
    in_use: set[str] = set()
    for (stored,) in db.query(models.Cardholder.provisioning_job_codes).filter(
        models.Cardholder.active.is_(True), models.Cardholder.provisioning_job_codes.isnot(None)
    ):
        in_use.update(_decode_codes(stored))
    for (stored,) in db.query(models.ProvisioningPending.job_code).filter(models.ProvisioningPending.job_code.isnot(None)):
        in_use.update(_decode_codes(stored))
    titles = _job_titles(db)
    tags = _job_code_tags(db)
    groups = _job_code_groups(db)
    return [
        schemas.JobCodeTitleOut(
            job_code=code, title=titles.get(code, ""), in_use=code in in_use, tag_ids=tags.get(code, []),
            group_id=groups.get(code),
        )
        for code in sorted(set(titles) | in_use | set(tags) | set(groups))
    ]


def _job_code_groups(db: Session) -> dict[str, int]:
    return dict(db.query(models.JobCodeTimeGroup.job_code, models.JobCodeTimeGroup.group_id).all())


def _job_code_tags(db: Session) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for code, tag_id in db.execute(
        select(models.job_code_door_tags.c.job_code, models.job_code_door_tags.c.tag_id)
    ):
        out.setdefault(code, []).append(tag_id)
    return {code: sorted(ids) for code, ids in out.items()}


@router.put(
    "/job-titles/{job_code}/tags",
    response_model=schemas.JobCodeTitleOut,
    dependencies=[Depends(require_admin)],
)
def set_job_code_tags(
    job_code: str, payload: schemas.JobCodeTagsIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    """Which door tags this job needs. Decides door access
    (tag_access.py)."""
    job_code = job_code.strip()
    if not job_code:
        raise HTTPException(400, "job code is required")
    wanted = set(payload.tag_ids)
    tags = db.query(models.DoorTag).filter(models.DoorTag.id.in_(wanted)).all() if wanted else []
    if len(tags) != len(wanted):
        raise HTTPException(404, "tag not found")
    table = models.job_code_door_tags
    db.execute(delete(table).where(table.c.job_code == job_code))
    for tag in tags:
        db.execute(insert(table).values(job_code=job_code, tag_id=tag.id))
    services.record_audit_log(
        db, actor, "set_job_code_tags", "job_title", None, job_code,
        detail=", ".join(sorted(t.name for t in tags)) or "none",
    )
    db.commit()
    services.publish_all_doors(db)
    return schemas.JobCodeTitleOut(
        job_code=job_code, title=_job_titles(db).get(job_code, ""), tag_ids=sorted(wanted),
        group_id=_job_code_groups(db).get(job_code),
    )


@router.put(
    "/job-titles/{job_code}/time-group",
    response_model=schemas.JobCodeTitleOut,
    dependencies=[Depends(require_admin)],
)
def set_job_code_time_group(
    job_code: str, payload: schemas.JobCodeTimeGroupIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    """The hours this job's doors open (models.JobCodeTimeGroup). Limits only
    the doors this job gives: a second job or a personal tag on the same door
    keeps its own hours (tag_access.py)."""
    job_code = job_code.strip()
    if not job_code:
        raise HTTPException(400, "job code is required")
    group = None
    if payload.group_id is not None:
        group = db.get(models.Group, payload.group_id)
        if not group:
            raise HTTPException(404, "group not found")
    row = db.get(models.JobCodeTimeGroup, job_code)
    if group is None:
        if row:
            db.delete(row)
    elif row:
        row.group_id = group.id
    else:
        db.add(models.JobCodeTimeGroup(job_code=job_code, group_id=group.id))
    services.record_audit_log(
        db, actor, "set_job_code_time_group", "job_title", None, job_code,
        detail=group.name if group else "no time limit",
    )
    db.commit()
    services.publish_all_doors(db)
    return schemas.JobCodeTitleOut(
        job_code=job_code, title=_job_titles(db).get(job_code, ""), tag_ids=_job_code_tags(db).get(job_code, []),
        group_id=group.id if group else None,
    )


@router.put(
    "/job-titles/{job_code}",
    response_model=Optional[schemas.JobCodeTitleOut],
    dependencies=[Depends(require_admin)],
)
def set_job_title(
    job_code: str, payload: schemas.JobCodeTitleIn, db: Session = Depends(get_db), actor: str = Depends(get_actor)
):
    """Set (or, with a blank title, clear) the title for one job code."""
    job_code = job_code.strip()
    title = payload.title.strip()
    if not job_code:
        raise HTTPException(400, "job code is required")
    row = db.query(models.JobCodeTitle).filter_by(job_code=job_code).first()
    if not title:
        if row:
            services.record_audit_log(db, actor, "delete_job_title", "job_title", row.id, job_code,
                                      detail=f"was={row.title}")
            db.delete(row)
            db.commit()
        return None
    services.record_audit_log(db, actor, "set_job_title", "job_title", row.id if row else None, job_code,
                              detail=f"title={title}")
    if row:
        row.title = title
    else:
        row = models.JobCodeTitle(job_code=job_code, title=title)
        db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ---- Pulling people into the system -----------------------------------
# check_for_updates() turns feed records into ProvisioningPending rows;
# approve/dismiss turn a pending row into (or discard it without) a real
# models.Cardholder change. Gated the same as the facility-code updates below it
# in admin.py - require_admin_or_approver - so an approver can run the
# whole review loop from the Updates tab without ever holding the raw
# consumer secret (that stays admin-only, in Settings).

class CheckResult:
    """Internal result of a feed check - never serialized directly.
    new_names/changed_names/inactive_names are "<name> — <context>" strings,
    not bare names.
    Context provides the reason for the change (e.g., location/job for new,
    field-level diff for changed) to justify inclusion in summary emails.
    """

    def __init__(self, ok: bool, new_count: int = 0, changed_count: int = 0, inactive_count: int = 0,
                 error: Optional[str] = None, new_names: Optional[list] = None,
                 changed_names: Optional[list] = None, inactive_names: Optional[list] = None,
                 returned_names: Optional[list] = None):
        self.ok = ok
        self.new_count = new_count
        self.changed_count = changed_count
        self.inactive_count = inactive_count
        self.error = error
        self.new_names = new_names or []
        self.changed_names = changed_names or []
        self.inactive_names = inactive_names or []
        self.returned_names = returned_names or []


def _new_person_context(codes: list[str], job_codes: list[str], names: dict[str, str], titles: dict[str, str]) -> str:
    """Why a "new" item showed up: the location code(s) and job(s) the feed
    gave them, by name where one is set."""
    loc = f"location {_codes_text(codes, names)}" if codes else "no location code on the feed record"
    if job_codes:
        return f"{loc}; job {_codes_text(job_codes, titles)}"
    return loc


def _returned_key(location_codes: Optional[str], job_code: Optional[str]) -> str:
    """What a dismissed "returned" item is remembered by: the same job and
    buildings stay hidden, different ones are shown."""
    return f"returned:{location_codes or ''}|{job_code or ''}"


RELINK_KEY = "relink"  # ProvisioningDismissed.detail for a dismissed relink offer


def _feed_changes(
    cardholder: models.Cardholder, proposed_name: str, codes: list, raw_job_code, job_codes: list,
    location_names: dict, job_titles: dict,
) -> list[str]:
    """How the feed's record differs from what's stored: name, locations, jobs.
    A record with no job field leaves the stored jobs alone."""
    changes = []
    if proposed_name and cardholder.name != proposed_name:
        changes.append(f"Name: {cardholder.name} → {proposed_name}")
    old_codes = set(_decode_codes(cardholder.provisioning_location_codes))
    if set(codes) != old_codes:
        changes.append(
            f"Locations: {_codes_text(sorted(old_codes), location_names)} → {_codes_text(codes, location_names)}"
        )
    old_jobs = set(_decode_codes(cardholder.provisioning_job_codes))
    if raw_job_code is not None and set(job_codes) != old_jobs:
        changes.append(f"Jobs: {_codes_text(sorted(old_jobs), job_titles)} → {_codes_text(job_codes, job_titles)}")
    return changes


# The hourly loop, the button and a settings save can all start a check; two at
# once would add the same person twice and one would fail.
_check_lock = threading.Lock()


def run_check(db: Session, since_override: Optional[str] = None) -> CheckResult:
    with _check_lock:
        return _run_check(db, since_override)


def _run_check(db: Session, since_override: Optional[str]) -> CheckResult:
    """Shared by manual /check-updates and
    services.cardholder_provisioning_check_loop(). One place turns feed
    records into ProvisioningPending rows so callers never drift.
    """
    settings = _get_settings(db)
    if not settings.server_url or not settings.consumer_key or not settings.consumer_secret:
        return CheckResult(ok=False, error="set up the cardholder provisioning server first")

    since_time = (
        since_override
        or (
            settings.last_checked_at.strftime("%Y%m%d%H%M%SZ")
            if settings.last_checked_at
            else EPOCH_SINCE_TIME
        )
    )
    # Taken BEFORE the call: the next check must start from here, not from
    # when this one finished, or anything the feed changes while this call
    # is in flight falls between the two windows and is never seen.
    check_started_at = utcnow()
    try:
        records = _call_feed(settings, since_time)
    except FeedError as exc:
        return CheckResult(ok=False, error=str(exc))

    excluded_job_codes = set(_decode_codes(settings.excluded_job_codes))
    excluded_location_codes = set(_decode_codes(settings.excluded_location_codes))
    dismissed = dict(db.query(models.ProvisioningDismissed.idauto_id, models.ProvisioningDismissed.detail).all())
    # pending_by_id is kept current as rows are added and dropped.
    # idauto_id is unique, so duplicate entries in a single pull update the
    # existing row instead of queueing a second one.
    pending_by_id = {p.idauto_id: p for p in db.query(models.ProvisioningPending).all()}
    cardholders_by_idauto = {
        c.idauto_id: c for c in db.query(models.Cardholder).filter(models.Cardholder.idauto_id.isnot(None))
    }
    location_names = _location_names(db)
    job_titles = _job_titles(db)

    def add_pending(**fields) -> None:
        row = models.ProvisioningPending(**fields)
        db.add(row)
        pending_by_id[row.idauto_id] = row

    def drop_pending(row: models.ProvisioningPending) -> None:
        db.delete(row)
        # Flushed now: a later record in this pull may add a row for the
        # same person, and an INSERT is otherwise emitted before the DELETE.
        db.flush()
        pending_by_id.pop(row.idauto_id, None)

    new_count = 0
    changed_count = 0
    inactive_count = 0
    new_names = []
    changed_names = []
    inactive_names = []
    returned_names = []

    def forget_returned_dismissal(idauto_id: str) -> None:
        """They have left the feed again, so a later return is news."""
        mark = dismissed.get(idauto_id) or ""
        if mark.startswith("returned:") or mark == RELINK_KEY:
            db.query(models.ProvisioningDismissed).filter_by(idauto_id=idauto_id).delete()
            del dismissed[idauto_id]

    for r in records:
        if not isinstance(r, dict):
            continue
        idauto_id = r.get("idautoID")
        if not idauto_id:
            continue  # can't correlate this record to anything without it
        raw_job_code = _raw_job_code(r)
        job_codes = _split_job_codes(raw_job_code)
        # Comma-joined when the person has several jobs.
        job_code_value = _encode_codes(job_codes)
        given_name = r.get("givenName") or ""
        sn = r.get("sn") or ""
        codes = _normalize_location_codes(_raw_location_codes(r))
        location_codes_value = _encode_codes(codes)
        proposed_name = f"{given_name} {sn}".strip()

        existing_pending = pending_by_id.get(idauto_id)
        cardholder = cardholders_by_idauto.get(idauto_id)

        if cardholder and not cardholder.feed_managed:
            # Taken over by hand (admin.stop_feed_management()): nothing from
            # the feed changes them. Active in the feed again means it may be
            # time to hand them back, so offer that, once; a dismissal lasts
            # until they leave the feed again.
            if r.get("idautoPersonSourceStatus") == "I" or dismissed.get(idauto_id) == RELINK_KEY:
                if r.get("idautoPersonSourceStatus") == "I":
                    forget_returned_dismissal(idauto_id)
                if existing_pending:
                    drop_pending(existing_pending)
                continue
            changes = _feed_changes(cardholder, proposed_name, codes, raw_job_code, job_codes,
                                    location_names, job_titles)
            fields = dict(
                kind="relink", cardholder_id=cardholder.id, given_name=given_name, sn=sn,
                location_codes=location_codes_value, job_code=job_code_value,
                detail="; ".join(["Managed by hand, and active in RapidIdentity again"] + changes),
            )
            reported = existing_pending is not None and existing_pending.kind == "relink"
            if existing_pending:
                for name, value in fields.items():
                    setattr(existing_pending, name, value)
            else:
                add_pending(idauto_id=idauto_id, **fields)
            if not reported:
                returned_names.append(f"{cardholder.name} — managed by hand, back in RapidIdentity; relink?")
            continue

        # Overwrites any existing ProvisioningPending row for this idauto_id.
        # Kind is "inactive" to distinguish deactivation from routine updates.
        # Takes priority over subsequent name/location changes.
        # Skips already-inactive Cardholders and new people with no access.
        # Re-raised every check while the person remains active here but
        # inactive in RapidIdentity; dismissal only defers.
        # Checked before job-code exclusion to ensure leavers with codes like
        # "subs" are not hidden.
        if cardholder and cardholder.active and r.get("idautoPersonSourceStatus") == "I":
            if existing_pending:
                existing_pending.kind = "inactive"
                existing_pending.cardholder_id = cardholder.id
                existing_pending.given_name = given_name
                existing_pending.sn = sn
                existing_pending.location_codes = location_codes_value
                existing_pending.job_code = job_code_value
                existing_pending.detail = "RapidIdentity now reports this person as inactive."
            else:
                add_pending(
                    idauto_id=idauto_id,
                    kind="inactive",
                    cardholder_id=cardholder.id,
                    given_name=given_name,
                    sn=sn,
                    location_codes=location_codes_value,
                    job_code=job_code_value,
                    detail="RapidIdentity now reports this person as inactive.",
                )
            inactive_count += 1
            inactive_names.append(cardholder.name)
            continue

        if cardholder and not cardholder.active and r.get("idautoPersonSourceStatus") == "I":
            forget_returned_dismissal(idauto_id)
            if existing_pending:
                drop_pending(existing_pending)
            continue

        if idauto_id in dismissed and dismissed[idauto_id] is None and not cardholder:
            # An admin/approver already said no to this specific person,
            # permanently (see models.ProvisioningDismissed) - without
            # this check, the daily full resync would otherwise recreate
            # their dismissed row from scratch every time, since a plain
            # dismiss only ever deleted the one pending row. Checked
            # before the job-code exclusion and before new/changed
            # handling, so it blocks both regardless of job code.
            if existing_pending:
                drop_pending(existing_pending)
            continue

        # Skipped only when every job the person holds is excluded, same rule
        # as excluded location codes.
        # Exclusions only keep people without access off the Updates tab.
        # Someone already on file who moves into an excluded job or location
        # still gets a "changed" item, since their stored codes decide door
        # tags.
        no_access = not cardholder or not cardholder.active
        if no_access and job_codes and all(c in excluded_job_codes for c in job_codes):
            # Excluded people get no pending row, and lose one they already
            # had. Reached only after the inactive check, so this can't hide
            # someone leaving.
            if existing_pending:
                drop_pending(existing_pending)
            continue

        if no_access and codes and set(codes) <= excluded_location_codes:
            # Same as the job-code exclusion above, by location: only when
            # every code this person reports is excluded, so someone split
            # between an excluded building and another one still comes
            # through. Also after the inactive check, so it never hides a
            # departure.
            if existing_pending:
                drop_pending(existing_pending)
            continue

        if not cardholder and r.get("idautoPersonSourceStatus") == "I":
            # Never provisioned and already inactive upstream: no access was
            # ever granted, so there is nothing to review.
            if existing_pending:
                drop_pending(existing_pending)
            continue

        if not cardholder:
            if existing_pending:
                # Refresh stored fields for genuine upstream changes, but do
                # not re-count or re-announce. Re-announcing unconsumed "new"
                # records causes duplicate notifications.
                existing_pending.given_name = given_name
                existing_pending.sn = sn
                existing_pending.location_codes = location_codes_value
                existing_pending.job_code = job_code_value
                existing_pending.detail = None
            else:
                add_pending(
                    idauto_id=idauto_id,
                    kind="new",
                    given_name=given_name,
                    sn=sn,
                    location_codes=location_codes_value,
                    job_code=job_code_value,
                )
                new_count += 1
                new_names.append(
                    f"{proposed_name or '(unnamed)'} — "
                    f"{_new_person_context(codes, job_codes, location_names, job_titles)}"
                )
            continue

        # Location and job determine door tags, so changing either needs approval.
        changes = _feed_changes(cardholder, proposed_name, codes, raw_job_code, job_codes, location_names, job_titles)
        old_jobs = set(_decode_codes(cardholder.provisioning_job_codes))
        if not cardholder.active:
            # Back in the feed (or turned off here by hand). Approving gives
            # them what the feed says now, not what they had.
            if dismissed.get(idauto_id) == _returned_key(location_codes_value, job_code_value):
                if existing_pending:
                    drop_pending(existing_pending)
                continue
            if raw_job_code is None and old_jobs:
                changes.append(f"Jobs: {_codes_text(sorted(old_jobs), job_titles)} → (none)")
            fields = dict(
                kind="returned", cardholder_id=cardholder.id, given_name=given_name, sn=sn,
                location_codes=location_codes_value, job_code=job_code_value, detail="; ".join(changes) or None,
            )
            if existing_pending:
                reported = existing_pending.kind == "returned"
                for name, value in fields.items():
                    setattr(existing_pending, name, value)
            else:
                reported = False
                add_pending(idauto_id=idauto_id, **fields)
            if not reported:
                returned_names.append(
                    f"{proposed_name or cardholder.name} — "
                    f"{_new_person_context(codes, job_codes, location_names, job_titles)}"
                )
            continue

        if not changes:
            if existing_pending:
                drop_pending(existing_pending)  # feed caught up with what we already have
            continue

        detail = "; ".join(changes)
        if dismissed.get(idauto_id) == _changed_key(cardholder, proposed_name, codes, job_codes):
            # This exact change was dismissed; a different one (a later
            # location or job move) comes through. See ProvisioningDismissed.
            if existing_pending:
                drop_pending(existing_pending)
            continue
        # Until someone approves this, every check finds the same difference.
        # Only count and announce it when it is new or has changed since last
        # reported.
        already_reported = (
            existing_pending is not None
            and existing_pending.kind == "changed"
            # Not `detail`: its text includes location names and job titles,
            # so renaming one would announce everyone again.
            and (existing_pending.given_name, existing_pending.sn, existing_pending.location_codes,
                 existing_pending.job_code) == (given_name, sn, location_codes_value, job_code_value)
        )
        if existing_pending:
            existing_pending.kind = "changed"
            existing_pending.cardholder_id = cardholder.id
            existing_pending.given_name = given_name
            existing_pending.sn = sn
            existing_pending.location_codes = location_codes_value
            existing_pending.job_code = job_code_value
            existing_pending.detail = detail
        else:
            add_pending(
                idauto_id=idauto_id,
                kind="changed",
                cardholder_id=cardholder.id,
                given_name=given_name,
                sn=sn,
                location_codes=location_codes_value,
                job_code=job_code_value,
                detail=detail,
            )
        if not already_reported:
            changed_count += 1
            changed_names.append(f"{cardholder.name} — {detail}")

    # Only a full resync shows who vanished from the feed: an incremental pull
    # returns just the people who changed.
    if since_time == EPOCH_SINCE_TIME:
        seen_ids = {r.get("idautoID") for r in records if isinstance(r, dict) and r.get("idautoID")}
        known = [c for c in cardholders_by_idauto.values() if c.active and c.feed_managed]
        gone = [c for c in known if c.idauto_id not in seen_ids]
        # A short or empty answer is a feed fault, not everyone leaving.
        if not seen_ids or len(gone) > max(MAX_VANISHED, len(known) * MAX_VANISHED_SHARE):
            logger.warning(
                "full feed check: %d of %d known people are missing from %d records, so nobody is treated as gone",
                len(gone), len(known), len(seen_ids),
            )
        else:
            for cardholder in gone:
                pending = pending_by_id.get(cardholder.idauto_id)
                if pending is None:
                    pending = models.ProvisioningPending(idauto_id=cardholder.idauto_id, given_name=cardholder.name)
                    db.add(pending)
                    pending_by_id[cardholder.idauto_id] = pending
                pending.kind = "inactive"
                pending.cardholder_id = cardholder.id
                pending.detail = "No longer in the RapidIdentity feed."
                inactive_count += 1
                inactive_names.append(cardholder.name)
            for row in list(pending_by_id.values()):
                if row.kind in ("new", "changed", "returned", "relink") and row.idauto_id not in seen_ids:
                    drop_pending(row)
            for c in cardholders_by_idauto.values():
                if (not c.active or not c.feed_managed) and c.idauto_id not in seen_ids:
                    forget_returned_dismissal(c.idauto_id)

    # Single commit at the end, including the cursor bump - a mid-loop
    # exception rolls everything back together, so a failed check never
    # advances last_checked_at past records it never actually turned into
    # pending items.
    settings.last_checked_at = check_started_at
    db.commit()
    return CheckResult(
        ok=True, new_count=new_count, changed_count=changed_count, inactive_count=inactive_count,
        new_names=new_names, changed_names=changed_names, inactive_names=inactive_names,
        returned_names=returned_names,
    )


@router.post("/check-updates", response_model=schemas.ProvisioningCheckOut)
def check_for_updates(
    payload: schemas.ProvisioningCheckIn = schemas.ProvisioningCheckIn(),
    role: str = Depends(require_admin_or_approver),
    db: Session = Depends(get_db),
):
    if payload.since_override and role != "admin":
        raise HTTPException(403, "only an admin can override the check-from time")
    result = run_check(db, since_override=payload.since_override)
    return schemas.ProvisioningCheckOut(
        ok=result.ok, new_count=result.new_count, changed_count=result.changed_count,
        inactive_count=result.inactive_count, returned_count=len(result.returned_names), error=result.error,
    )


def _revision(p: models.ProvisioningPending) -> str:
    """Changes whenever what an approval would do, as shown, changes."""
    shown = [p.kind, p.given_name, p.sn, p.location_codes, p.job_code, p.detail]
    return hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:16]


def _usable_badge(cardholder: models.Cardholder) -> Optional[str]:
    return next((c.value for c in cardholder.credentials if c.type == "badge" and not c.is_lost), None)


def _returned_preview(p: models.ProvisioningPending, db: Session) -> tuple[list[str], list[str]]:
    """(doors the feed's job and buildings open now, old access approving removes)"""
    ids = tag_access.door_ids_for_codes(db, p.location_codes, p.job_code)
    doors = sorted(f"{d.location}: {d.name}" if d.location else d.name
                   for d in db.query(models.Door) if d.id in ids)
    c = p.cardholder
    old = [f"personal tag {g.tag_name} at {g.location or 'every building'}" for g in c.tag_grants]
    old += [f"time group {g.name}" for g in c.groups]
    if c.schedule:
        old.append("own schedule")
    if c.tags_personal_only:
        old.append('"Ignore job tags"')
    return doors, old


def _pending_out(
    p: models.ProvisioningPending, db: Session, location_names: Optional[dict[str, str]] = None,
    job_titles: Optional[dict[str, str]] = None,
) -> schemas.ProvisioningPendingOut:
    if location_names is None:
        location_names = _location_names(db)
    if job_titles is None:
        job_titles = _job_titles(db)
    codes = _decode_codes(p.location_codes)
    old_codes = set(_decode_codes(p.cardholder.provisioning_location_codes)) if p.cardholder else set()
    location_labels = {c: location_names[c] for c in set(codes) | old_codes if c in location_names}

    existing_card_number = None
    if p.kind in ("changed", "inactive", "relink") and p.cardholder:
        existing_card_number = next(
            (c.value for c in p.cardholder.credentials if c.type == "badge"), None
        )

    opens_doors, old_access = [], []
    if p.kind == "returned" and p.cardholder:
        existing_card_number = _usable_badge(p.cardholder)
        opens_doors, old_access = _returned_preview(p, db)

    return schemas.ProvisioningPendingOut(
        id=p.id,
        revision=_revision(p),
        opens_doors=opens_doors,
        old_access=old_access,
        idauto_id=p.idauto_id,
        kind=p.kind,
        cardholder_id=p.cardholder_id,
        proposed_name=f"{p.given_name or ''} {p.sn or ''}".strip(),
        current_name=p.cardholder.name if p.cardholder else None,
        existing_card_number=existing_card_number,
        location_codes=codes,
        job_code=p.job_code,
        job_title=" / ".join(job_titles.get(c, c) for c in _decode_codes(p.job_code)) or None
        if any(c in job_titles for c in _decode_codes(p.job_code)) else None,
        location_labels=location_labels,
        current_job_codes=_decode_codes(p.cardholder.provisioning_job_codes) if p.cardholder else [],
        current_time_groups=sorted(g.name for g in p.cardholder.groups) if p.cardholder else [],
        detail=p.detail,
        created_at=p.created_at,
    )


@router.get(
    "/pending",
    response_model=list[schemas.ProvisioningPendingOut],
    dependencies=[Depends(require_viewer)],
)
def list_pending(db: Session = Depends(get_db)):
    # Sort inactive items first so review actions with real security weight
    # are not buried under routine new/changed noise.
    items = db.query(models.ProvisioningPending).order_by(
        case((models.ProvisioningPending.kind == "inactive", 0), else_=1),
        models.ProvisioningPending.created_at,
    ).all()
    location_names = _location_names(db)
    job_titles = _job_titles(db)
    return [_pending_out(p, db, location_names, job_titles) for p in items]


@router.get("/pending/count", dependencies=[Depends(require_viewer)])
def count_pending(db: Session = Depends(get_db)):
    """Just the number, for the nav badge every open browser polls - the
    full list above does several lookups per row."""
    return {"count": db.query(models.ProvisioningPending).count()}


def _reclaim_if_held_by_inactive(db: Session, value: str, actor: str) -> None:
    """Reclaims credentials from inactive cardholders by deleting only the
    conflicting row, leaving the cardholder record intact. Never affects
    active cardholders.
    """
    existing = db.query(models.Credential).filter_by(value=value).first()
    if existing and existing.cardholder and not existing.cardholder.active:
        services.record_audit_log(
            db, actor, "delete_credential", "credential", existing.id, f"{existing.type}:{existing.value}",
            detail=f"cardholder={existing.cardholder.name} (inactive; reused for someone else)",
        )
        db.delete(existing)
        db.flush()


def _add_badge_and_pin(db: Session, cardholder: models.Cardholder, card_number: str, actor: str) -> None:
    # A PIN is just a credential under keypad facility code 99, sharing the
    # card's trailing number - same badge/PIN pairing convention as the
    # Cardholders tab's addCredentialPair() in index.html. No separate PIN field
    # to fill in here; it's assumed to match.
    card_number = services.clean_credential_value(card_number)
    if card_number is None:
        raise HTTPException(400, services.CREDENTIAL_VALUE_HELP)
    idx = card_number.rfind("-")
    number = card_number[idx + 1:] if idx >= 0 else card_number
    pin_value = f"99-{number}"
    _reclaim_if_held_by_inactive(db, card_number, actor)
    _reclaim_if_held_by_inactive(db, pin_value, actor)
    if db.query(models.Credential).filter_by(value=card_number).first():
        raise HTTPException(400, "that card number is already assigned to someone")
    if db.query(models.Credential).filter_by(value=pin_value).first():
        raise HTTPException(400, "that PIN value is already assigned to someone")
    db.add(models.Credential(cardholder_id=cardholder.id, type="badge", value=card_number))
    db.add(models.Credential(cardholder_id=cardholder.id, type="pin", value=pin_value))


def _reset_returning(
    db: Session, cardholder: models.Cardholder, pending: models.ProvisioningPending,
    payload: schemas.ProvisioningApproveIn, actor: str,
) -> None:
    """Turns someone back on as if they were new: the feed's job and buildings,
    the chosen time group and card, and nothing they had before."""
    cardholder.provisioning_location_codes = pending.location_codes
    cardholder.provisioning_job_codes = _encode_codes(_split_job_codes(pending.job_code))
    cardholder.tag_grants = []
    cardholder.tags_personal_only = False
    cardholder.schedule = None
    time_group = _time_group(db, payload.time_group_id)
    cardholder.groups = [time_group] if time_group else []

    card = (payload.card_number or "").strip()
    if card and services.clean_credential_value(card) is None:
        raise HTTPException(400, services.CREDENTIAL_VALUE_HELP)
    card = services.clean_credential_value(card)
    keep = set()
    if card and any(c.type == "badge" and c.value == card and not c.is_lost for c in cardholder.credentials):
        keep = {card, f"{services.PIN_FACILITY_CODE}-{card.rsplit('-', 1)[-1]}"}
    for c in list(cardholder.credentials):
        if c.value in keep and not c.is_lost:
            c.expires_at = None  # an old end date would leave the badge dead
            continue
        services.record_audit_log(
            db, actor, "delete_credential", "credential", c.id, f"{c.type}:{c.value}",
            detail=f"cardholder={cardholder.name} (reactivated with new access)",
        )
        db.delete(c)
    db.flush()
    if card and not keep:
        _add_badge_and_pin(db, cardholder, card, actor)
    cardholder.active = True


def _time_group(db: Session, group_id: Optional[int]) -> Optional[models.Group]:
    if group_id is None:
        return None
    group = db.get(models.Group, group_id)
    if not group:
        raise HTTPException(400, "that time group no longer exists")
    return group


@router.get(
    "/time-groups", response_model=list[schemas.TimeGroupOut], dependencies=[Depends(require_viewer)]
)
def list_time_groups(db: Session = Depends(get_db)):
    """The groups that can be picked on the Updates tab. Groups only set
    time. Note picking one can widen time as well as narrow it: replacing a
    person's restrictive group, or choosing none (24/7)."""
    return db.query(models.Group).order_by(models.Group.name).all()


@router.post("/pending/{pending_id}/approve")
def approve_pending(
    pending_id: int,
    payload: schemas.ProvisioningApproveIn,
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
    role: str = Depends(require_admin_or_approver),
):
    # Locked: the second of two people acting on one item waits, then gets a 404.
    pending = db.get(models.ProvisioningPending, pending_id, with_for_update=True)
    if not pending:
        raise HTTPException(404, "pending item not found")

    if payload.revision is not None and payload.revision != _revision(pending):
        raise HTTPException(409, "RapidIdentity changed this person since you opened the list. Nothing was approved - "
                                 "check the new details and approve again")

    proposed_name = f"{pending.given_name or ''} {pending.sn or ''}".strip()

    if pending.kind == "new":
        if db.query(models.Cardholder).filter_by(idauto_id=pending.idauto_id).first():
            raise HTTPException(409, "this person already has a door-access record - check for updates to refresh this item")
        card_number = (payload.card_number or "").strip()

        cardholder = models.Cardholder(
            name=proposed_name or "(unnamed)",
            active=True,
            idauto_id=pending.idauto_id,
            provisioning_location_codes=pending.location_codes,
            provisioning_job_codes=_encode_codes(_split_job_codes(pending.job_code)),
        )
        db.add(cardholder)
        db.flush()  # assign cardholder.id without a separate round trip

        # Door tags decide doors by job and location.
        # No group time limit applies when no time group is assigned.
        if card_number:
            _add_badge_and_pin(db, cardholder, card_number, actor)
        time_group = _time_group(db, payload.time_group_id)
        if time_group:
            cardholder.groups.append(time_group)
    elif pending.kind == "inactive":
        # Deactivates the cardholder without touching group membership or
        # credentials.
        # compute_allowlist() already excludes inactive cardholders, so
        # leaving groups alone allows re-activation without re-provisioning.
        cardholder = db.get(models.Cardholder, pending.cardholder_id)
        if not cardholder:
            db.delete(pending)
            db.commit()
            raise HTTPException(400, "that person's door-access record no longer exists")
        cardholder.active = False
    elif pending.kind == "relink":
        # Hands a person an admin took over back to the feed. Admin only: it
        # ends their contractor or emergency status (emergency badges open
        # doors in a lockdown) and turns their job tags back on.
        if role != "admin":
            raise HTTPException(403, "only an admin can hand this person back to the feed")
        cardholder = db.get(models.Cardholder, pending.cardholder_id)
        if not cardholder or cardholder.feed_managed:
            db.delete(pending)
            db.commit()
            raise HTTPException(409, "this person was already relinked or deleted")
        cardholder.feed_managed = True
        cardholder.holder_type = cardholder.sponsor = cardholder.access_until = cardholder.review_by = None
        if proposed_name:
            cardholder.name = proposed_name
        cardholder.provisioning_location_codes = pending.location_codes
        if pending.job_code:
            cardholder.provisioning_job_codes = _encode_codes(_split_job_codes(pending.job_code))
    elif pending.kind == "returned":
        cardholder = db.get(models.Cardholder, pending.cardholder_id)
        if not cardholder or cardholder.active:
            db.delete(pending)
            db.commit()
            raise HTTPException(409, "this person was already reactivated or deleted")
        if proposed_name:
            cardholder.name = proposed_name
        _reset_returning(db, cardholder, pending, payload, actor)
    else:  # "changed"
        cardholder = db.get(models.Cardholder, pending.cardholder_id)
        if not cardholder:
            db.delete(pending)
            db.commit()
            raise HTTPException(400, "that person's door-access record no longer exists")

        if proposed_name:
            cardholder.name = proposed_name
        cardholder.provisioning_location_codes = pending.location_codes
        if pending.job_code:
            cardholder.provisioning_job_codes = _encode_codes(_split_job_codes(pending.job_code))
        if payload.change_time:
            time_group = _time_group(db, payload.time_group_id)
            cardholder.groups = [time_group] if time_group else []


    # The one place the approver role grants door access (new cardholders,
    # badge values, group memberships), so who did it must be on record.
    card_number = (payload.card_number or "").strip()
    services.record_audit_log(
        db, actor, "approve_provisioning", "cardholder", cardholder.id, cardholder.name,
        detail=(
            f"kind={pending.kind} idauto_id={pending.idauto_id} "
            f"card={card_number or '-'} groups={','.join(sorted(g.name for g in cardholder.groups)) or '-'}"
            + (f" change: {pending.detail}" if pending.kind in ("changed", "relink") and pending.detail else "")
        ),
    )
    db.delete(pending)
    db.commit()
    services.publish_all_doors(db)
    return {"ok": True, "cardholder_id": cardholder.id}


def _changed_key(cardholder: models.Cardholder, name: str, location_codes: list, job_codes: list) -> str:
    """What a "changed" item changes, from and to. Not its text, which holds
    location and job names: renaming one would bring every dismissal back."""
    return "changed:" + json.dumps([
        cardholder.name, name,
        sorted(_decode_codes(cardholder.provisioning_location_codes)), sorted(location_codes),
        sorted(_decode_codes(cardholder.provisioning_job_codes)), sorted(job_codes),
    ])


def _remember_dismissal(db: Session, pending: models.ProvisioningPending) -> None:
    if pending.kind in ("new", "changed", "returned", "relink"):
        # Permanent, same durability an approval already has - see
        # models.ProvisioningDismissed's own comment for why this is
        # needed now that a full resync reprocesses everyone regardless
        # of whether they changed. "inactive" never
        # writes this: it must come back while they are active here.
        detail = None
        if pending.kind == "changed":
            detail = _changed_key(
                pending.cardholder, f"{pending.given_name or ''} {pending.sn or ''}".strip(),
                _decode_codes(pending.location_codes), _decode_codes(pending.job_code),
            )
        if pending.kind == "returned":
            detail = _returned_key(pending.location_codes, pending.job_code)
        if pending.kind == "relink":
            detail = RELINK_KEY
        existing = db.query(models.ProvisioningDismissed).filter_by(idauto_id=pending.idauto_id).first()
        if not existing:
            db.add(models.ProvisioningDismissed(
                idauto_id=pending.idauto_id, given_name=pending.given_name, sn=pending.sn, detail=detail,
            ))
        else:
            existing.detail = detail


@router.post("/pending/{pending_id}/dismiss", dependencies=[Depends(require_admin_or_approver)])
def dismiss_pending(pending_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    # Locked: the second of two people acting on one item waits, then gets a 404.
    pending = db.get(models.ProvisioningPending, pending_id, with_for_update=True)
    if not pending:
        raise HTTPException(404, "pending item not found")
    services.record_audit_log(
        db, actor, "dismiss_provisioning", "provisioning_pending", pending.id,
        f"{pending.given_name or ''} {pending.sn or ''}".strip() or None,
        detail=f"kind={pending.kind} idauto_id={pending.idauto_id}",
    )
    _remember_dismissal(db, pending)
    db.delete(pending)
    db.commit()
    return {"ok": True}


def _dismissed_out(d: models.ProvisioningDismissed) -> schemas.ProvisioningDismissedOut:
    return schemas.ProvisioningDismissedOut(
        id=d.id, idauto_id=d.idauto_id,
        proposed_name=f"{d.given_name or ''} {d.sn or ''}".strip(),
        dismissed_at=d.dismissed_at,
    )


@router.get(
    "/dismissed",
    response_model=list[schemas.ProvisioningDismissedOut],
    dependencies=[Depends(require_admin_or_approver)],
)
def list_dismissed(db: Session = Depends(get_db)):
    """Everyone permanently dismissed from new/changed review - the
    Settings tab's "Restore" list, so a dismiss made by mistake (or a
    contractor who later does need a badge after all) isn't a dead end."""
    rows = db.query(models.ProvisioningDismissed).order_by(models.ProvisioningDismissed.dismissed_at.desc()).all()
    return [_dismissed_out(d) for d in rows]


@router.delete("/dismissed/{dismissed_id}", dependencies=[Depends(require_admin_or_approver)])
def undismiss_pending(dismissed_id: int, db: Session = Depends(get_db), actor: str = Depends(get_actor)):
    """Un-does a permanent dismissal. Doesn't itself recreate a pending
    row - that happens naturally the next time this person shows up in a
    real check (an incremental change, or the next full resync), same as
    how any "new" person first appears."""
    d = db.get(models.ProvisioningDismissed, dismissed_id)
    if not d:
        raise HTTPException(404, "dismissed record not found")
    services.record_audit_log(
        db, actor, "undismiss_provisioning", "provisioning_dismissed", d.id,
        f"{d.given_name or ''} {d.sn or ''}".strip() or None, detail=f"idauto_id={d.idauto_id}",
    )
    db.delete(d)
    db.commit()
    return {"ok": True}
