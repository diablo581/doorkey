import datetime
import re
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class HolderInfoIn(BaseModel):
    """Who someone not managed by the feed is. Checked in admin.py's
    _clean_holder_info(): contractors need access_until, emergency services
    get a review date a year out when none is given."""

    holder_type: Optional[Literal["contractor", "emergency", "other"]] = None
    sponsor: Optional[str] = Field(default=None, max_length=200)
    access_until: Optional[datetime.date] = None
    review_by: Optional[datetime.date] = None


class RenewalOut(BaseModel):
    cardholder_id: int
    name: str
    holder_type: Optional[str] = None
    sponsor: Optional[str] = None
    due: Optional[datetime.date] = None  # end date, or review date for emergency services
    days_left: Optional[int] = None  # negative once it has passed
    what: str  # "access ends" or "review due"


class CardholderCreate(HolderInfoIn):
    name: str
    active: bool = True


class GroupCreate(BaseModel):
    name: str


class GroupCloneIn(BaseModel):
    name: str


class GroupOut(GroupCreate):
    model_config = ConfigDict(from_attributes=True)
    id: int
    schedule: Optional[str] = None
    notify_activity: bool = False
    member_count: int = 0


class DoorTagIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


class DoorTagOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    door_count: int = 0
    on_new_doors: bool = False


class DoorTagNewDoorsIn(BaseModel):
    on_new_doors: bool


class TagsPersonalOnlyIn(BaseModel):
    personal_only: bool


class DoorTagsIn(BaseModel):
    tag_ids: list[int] = []


class GroupNotificationsIn(BaseModel):
    notify_activity: bool


class NotificationFlagsIn(BaseModel):
    """Email + the opt-in event flags - currently only GuiAccount
    has these (see routers/gui_auth.py's set_account_notifications).
    Door-access cardholders don't: they're not people who use this
    app, so they have nothing to be notified about."""

    email: Optional[str] = None
    notify_controller: bool = False
    notify_blocked: bool = False
    notify_group: bool = False
    notify_lockdown: bool = False
    notify_certificate: bool = False
    notify_door_propped: bool = False
    notify_provisioning_updates: bool = False
    notify_lost_credential: bool = False
    notify_access_review: bool = False


class CredentialCreate(BaseModel):
    type: str = "badge"  # "badge" or "pin" — label only, see models.py
    value: str
    expires_at: Optional[datetime.date] = None  # last local day this credential works, or None


class CredentialOut(CredentialCreate):
    model_config = ConfigDict(from_attributes=True)
    id: int
    observed_facility_code: Optional[str] = None
    is_lost: bool = False


class CredentialExpirationIn(BaseModel):
    expires_at: Optional[datetime.date] = None  # None clears it back to "never expires"


class CredentialLostIn(BaseModel):
    is_lost: bool


class CardholderOut(CardholderCreate):
    model_config = ConfigDict(from_attributes=True)
    id: int
    schedule: Optional[str] = None
    groups: list[GroupOut] = []
    credentials: list[CredentialOut] = []
    # RapidIdentity job code(s) from the provisioning feed, if any
    # (models.Cardholder.job_codes).
    job_codes: list[str] = []
    # True when the feed keeps this person up to date (models.Cardholder.managed_by_feed).
    managed_by_feed: bool = False
    # Has a feed id but was taken over by hand ("Stop managing from feed").
    feed_managed: bool = True


class CardholderActiveIn(BaseModel):
    active: bool


class ScheduleIn(BaseModel):
    schedule: Optional[str] = None  # 672-char '0'/'1' string, or null to clear


class DoorCreate(BaseModel):
    name: str
    location: Optional[str] = None
    # Bounded 1-120s, matching the firmware's own clamp in saveAllowlist().
    # Prevents negative values from wrapping into multi-year delays when cast
    # to unsigned long.
    unlock_seconds: int = Field(default=7, ge=1, le=120)
    has_position_sensor: bool = False

    @field_validator("location")
    @classmethod
    def _clean_location(cls, v):
        # Building names are matched exactly by door tags, location codes
        # and personal grants, so "HS " or "" must not slip in.
        return (v or "").strip() or None


class DoorOut(DoorCreate):
    model_config = ConfigDict(from_attributes=True)
    id: int
    # Derived from name+location at creation time (services.door_slug_for()),
    # not admin-supplied.
    slug: str
    hold_until: Optional[datetime.datetime] = None
    lockdown_until: Optional[datetime.datetime] = None
    wave_camera_id: Optional[str] = None
    wave_camera_name: Optional[str] = None
    wave_server_id: Optional[int] = None
    # What the door's own controller last reported (its retained
    # lockdown/state topic), filled in by admin.py's list_doors() - True/False,
    # or None when it has never reported or the backend isn't connected to
    # the broker. lockdown_until above only says a lockdown was REQUESTED.
    lockdown_confirmed: Optional[bool] = None
    # Same link_state as the door's controller (see ControllerOut); None when no controller drives it.
    link_state: Optional[str] = None
    link_detail: Optional[str] = None
    tag_ids: list[int] = []


class BrokerStatusOut(BaseModel):
    connected: bool


class DoorCameraIn(BaseModel):
    camera_id: Optional[str] = None  # None clears the assignment
    camera_name: Optional[str] = None
    server_id: Optional[int] = None


class DoorLocationIn(BaseModel):
    location: Optional[str] = None  # blank = no location


class DoorDetailsIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    unlock_seconds: int = Field(ge=1, le=120)  # same bounds as DoorCreate

    @field_validator("name", mode="before")
    @classmethod
    def _clean_name(cls, v):
        return v.strip() if isinstance(v, str) else v


class DoorSensorIn(BaseModel):
    has_position_sensor: bool


class GroupDetailOut(GroupOut):
    cardholders: list[CardholderOut] = []


class CardholderTagGrantIn(BaseModel):
    tag_id: int
    location: Optional[str] = None  # None or blank = every building


class CardholderTagGrantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    tag_id: int
    tag_name: str = ""
    location: Optional[str] = None


class CardholderDetailOut(CardholderOut):
    tag_grants: list[CardholderTagGrantOut] = []
    tags_personal_only: bool = False
    # Doors this person's tags open (tag_access.py). Empty for an inactive person.
    tag_doors: list[DoorOut] = []
    # Door id -> names of the job time groups that are its only hours for this
    # person; a door open to them at any time isn't listed.
    tag_door_hours: dict[int, list[str]] = {}


class LocationDoorMappingIn(BaseModel):
    door_location: Optional[str] = None  # blank + all_locations false = clear
    all_locations: bool = False


class LocationNameIn(BaseModel):
    name: Optional[str] = None  # blank = clear


class LocationDoorMappingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    location_code: str
    name: Optional[str] = None
    door_location: Optional[str] = None
    all_locations: bool = False


class HoldIn(BaseModel):
    active: bool
    minutes: Optional[int] = None  # required (1-120) when active=True; ignored when False


class AuditLogEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    actor: str
    action: str
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    target_label: Optional[str] = None
    detail: Optional[str] = None
    created_at: datetime.datetime


class LockdownIn(BaseModel):
    # Matches Door.location exactly - every door at that location is
    # affected. Empty/None means "the doors that have no location set", so
    # there is no door a lockdown can't reach.
    location: Optional[str] = None
    active: bool
    minutes: Optional[int] = None  # required (1-MAX_LOCKDOWN_MINUTES) when active=True; ignored when False


class ControllerRelayOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    relay_index: int
    door_id: Optional[int] = None


class OtaChannelIn(BaseModel):
    channel: str

    @field_validator("channel")
    @classmethod
    def _known_channel(cls, v):
        if v not in _OTA_CHANNELS:
            raise ValueError("channel must be 'release' or 'candidate'")
        return v


_OTA_CHANNELS = {"release", "candidate"}
WIFI_TX_POWER_SETTINGS = ("max", "auto", "17", "15", "13", "11", "8.5")


class WifiTxPowerIn(BaseModel):
    setting: str

    @field_validator("setting")
    @classmethod
    def _known_setting(cls, v):
        if v not in WIFI_TX_POWER_SETTINGS:
            raise ValueError("setting must be one of: " + ", ".join(WIFI_TX_POWER_SETTINGS))
        return v


class ControllerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    mac_address: str
    relay_count: int
    api_key: Optional[str] = None
    # Set from api_key's presence in admin.py's _controllers_for_role()
    # BEFORE api_key is nulled out for non-admin roles - api_key itself is
    # a live credential hidden from monitor/approver, but "is this
    # controller claimed" (the GUI's claimed-vs-unclaimed split) is not
    # secret and monitor still needs it to render the Controllers tab.
    claimed: bool = False
    # Null means the controller has never fetched its api_key. The GUI uses
    # this to flag claimed controllers that have never come online.
    api_key_delivered_at: Optional[datetime.datetime] = None
    firmware_version: Optional[str] = None
    last_failed_ota_version: Optional[str] = None
    last_seen: Optional[datetime.datetime] = None
    free_heap_bytes: Optional[int] = None
    largest_free_block_bytes: Optional[int] = None
    uptime_seconds: Optional[int] = None
    wifi_hostname: Optional[str] = None
    wifi_rssi_dbm: Optional[int] = None
    reset_reason: Optional[str] = None
    wifi_tx_power_dbm: Optional[float] = None
    wifi_country: Optional[str] = None
    last_heartbeat_at: Optional[datetime.datetime] = None
    queued_event_bytes: Optional[int] = None
    # Filled in by admin.py from link_state.for_controller(): "online",
    # "unstable", "offline", "pending", "unknown", or None for an unclaimed
    # or unassigned controller. link_detail says why when it isn't online.
    link_state: Optional[str] = None
    link_detail: Optional[str] = None
    mist_ap_name: Optional[str] = None
    mist_ap_seen_at: Optional[datetime.datetime] = None
    mist_rssi_dbm: Optional[int] = None
    mist_rssi_at: Optional[datetime.datetime] = None
    allowlist_fetched_at: Optional[datetime.datetime] = None
    reader_type: str = "wiegand"
    ota_channel: str = "release"
    wifi_tx_power_setting: str = "auto"
    relays: list[ControllerRelayOut] = []


# The CardReader implementations the firmware ships (see
# firmware/src/card_reader.h and osdp_reader.h). A new reader type adds its
# value here and a branch in main.cpp's selectCardReader().
_READER_TYPES = {"wiegand", "osdp"}


class ClaimIn(BaseModel):
    relay_count: int = 1
    door_ids: list[Optional[int]] = []
    reader_type: str = "wiegand"

    @field_validator("reader_type")
    @classmethod
    def _valid_reader_type(cls, v):
        if v not in _READER_TYPES:
            raise ValueError(f"reader_type must be one of {sorted(_READER_TYPES)}")
        return v


class RelayAssignIn(BaseModel):
    door_id: Optional[int] = None


class AnnounceIn(BaseModel):
    mac_address: str = Field(pattern=r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
    firmware_version: Optional[str] = Field(default=None, max_length=128)
    # Echoed back from a previous AnnounceOut.claim_secret - absent on a
    # device's first-ever call (nothing to echo yet) or on older firmware
    # that predates this field. See models.Controller.claim_secret.
    claim_secret: Optional[str] = Field(default=None, max_length=64)


class AnnounceOut(BaseModel):
    claimed: bool
    door_slug: Optional[str] = None
    unlock_seconds: Optional[int] = None
    api_key: Optional[str] = None
    reader_type: Optional[str] = None
    # Only ever non-null on the call that establishes it (see
    # provision.py's announce()) - older firmware that doesn't know this
    # field simply ignores it, same tolerance as any additive JSON change.
    claim_secret: Optional[str] = None


class AllowlistOut(BaseModel):
    door_slug: str
    door_name: str
    unlock_seconds: int
    propped_alert_seconds: int = 60
    wifi_tx_power: str = "auto"
    # How strongly the AP hears this board (Mist) and how old that reading
    # is, in seconds. Omitted when Mist has nothing recent.
    ap_rssi: Optional[int] = None
    ap_rssi_age_s: Optional[int] = None
    card_numbers: list[str]
    blocked_numbers: list[str] = []  # exceptions to the bare numbers, see services.compute_blocked_numbers()
    # Values on card_numbers that also open the door during a lockdown
    # (emergency services), see services.compute_lockdown_override().
    lockdown_override: list[str] = []
    latest_firmware_version: Optional[str] = None
    latest_firmware_sha256: Optional[str] = None
    latest_firmware_signature: Optional[str] = None


class EventIn(BaseModel):
    # Bounded: real values are a few characters ("<millis>-<random>",
    # "12-4821", "lockdown"); without a limit a compromised controller could
    # store arbitrarily large rows.
    device_event_id: str = Field(max_length=64)
    card_number: str = Field(max_length=64)
    granted: bool
    occurred_at: datetime.datetime
    detail: Optional[str] = Field(default=None, max_length=64)  # e.g. "lockdown" - why a denial was a denial


class AccessEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    card_number: str
    granted: bool
    received_at: datetime.datetime


class EventBatchIn(BaseModel):
    # Firmware sends at most 50 per batch (QUEUE_FLUSH_BATCH_LINES).
    events: list[EventIn] = Field(max_length=500)


class AccessEventDetailOut(BaseModel):
    """Renders a row without a second lookup. person_id/person_name are None for
    remote actions or unassigned cards. For ControllerEvent rows (kind
    "online"/"offline"/"ota_success"/"ota_failed"), card_number/granted are
    unused (None) and detail carries the firmware version string for ota_*
    kinds.
    """

    id: int
    kind: str = "access"  # "access" | "online" | "offline" | "ota_success" | "ota_failed" | "door_propped" | "door_propped_clear"
    door_id: int
    door_name: str
    card_number: Optional[str] = None
    person_id: Optional[int] = None
    person_name: Optional[str] = None
    granted: Optional[bool] = None
    detail: Optional[str] = None
    occurred_at: datetime.datetime
    received_at: datetime.datetime
    # A WaveSync web-client deep link straight to this door's camera at
    # this moment (see routers/wave.py's view_url()) - None whenever the
    # door has no camera assigned, or its server's cloud_id isn't cached
    # yet (needs a Test Connection first - see WaveServer.cloud_id).
    wave_view_url: Optional[str] = None


# Country codes the ESP32 Wi-Fi driver accepts (esp_wifi_set_country_code,
# ESP-IDF 5.5). Anything else is refused by the radio, so it is refused here.
WIFI_COUNTRY_CODES = frozenset(
    "AT AU BE BG BR CA CH CN CY CZ DE DK EE ES FI FR GB GR HK HR HU IE IN IS "
    "IT JP KR LI LT LU LV MT MX NL NO NZ PL PT RO SE SI SK TW US".split()
)


class FirmwareSettingsIn(BaseModel):
    wifi_ssid: str
    wifi_password: str
    backend_host: str
    wiegand_d0_pin: int = 26  # see models.FirmwareSettings.wiegand_d0_pin's comment
    wiegand_d1_pin: int = 27
    relay_pin: int = 12  # see models.FirmwareSettings.relay_pin's comment
    relay_active_high: bool = True
    ntp_server: Optional[str] = None
    wifi_country: Optional[str] = None

    @field_validator("wifi_country")
    @classmethod
    def _valid_wifi_country(cls, v):
        v = (v or "").strip().upper()
        if not v:
            return None
        if v not in WIFI_COUNTRY_CODES:
            raise ValueError("Wi-Fi country must be one of: " + ", ".join(sorted(WIFI_COUNTRY_CODES)))
        return v

    @field_validator("ntp_server")
    @classmethod
    def _valid_ntp_server(cls, v):
        v = (v or "").strip()
        if not v:
            return None
        if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", v):
            raise ValueError("NTP server must be a hostname or IP address")
        return v

    @field_validator("wiegand_d0_pin", "wiegand_d1_pin", "relay_pin")
    @classmethod
    def _usable_gpio(cls, v):
        # ESP32 GPIO 6-11 drive the flash chip; 34-39 are input-only, so they
        # can't drive the relay (wiegand data lines are inputs and may use them).
        if v in range(6, 12):
            raise ValueError(f"GPIO {v} is used by the ESP32's flash chip - pick another pin")
        if not 0 <= v <= 39:
            raise ValueError("GPIO must be between 0 and 39")
        return v

    @field_validator("relay_pin")
    @classmethod
    def _relay_is_output(cls, v):
        if v >= 34:
            raise ValueError(f"GPIO {v} is input-only on the ESP32 and can't drive the relay")
        return v


class FirmwareSettingsOut(FirmwareSettingsIn):
    model_config = ConfigDict(from_attributes=True)
    wifi_ssid: Optional[str] = None
    wifi_password: Optional[str] = None
    backend_host: Optional[str] = None
    latest_version: Optional[str] = None
    latest_sha256: Optional[str] = None
    candidate_version: Optional[str] = None
    candidate_sha256: Optional[str] = None
    candidate_built_at: Optional[datetime.datetime] = None
    provision_key_rotated_at: Optional[datetime.datetime] = None
    signing_key_fingerprint: Optional[str] = None
    updated_at: Optional[datetime.datetime] = None


class CardholderProvisioningSettingsIn(BaseModel):
    server_url: str
    consumer_key: str
    consumer_secret: Optional[str] = None  # blank keeps the saved one
    # Job codes (idautoPersonJobCode values, e.g. "2099") to leave off the
    # Updates tab entirely - see CardholderProvisioningSettings.excluded_job_codes.
    excluded_job_codes: list[str] = []
    # Location codes to leave off the Updates tab - see
    # CardholderProvisioningSettings.excluded_location_codes.
    excluded_location_codes: list[str] = []


class CardholderProvisioningSettingsOut(BaseModel):
    server_url: Optional[str] = None
    consumer_key: Optional[str] = None
    consumer_secret_set: bool = False  # the secret itself is never sent back
    excluded_job_codes: list[str] = []
    excluded_location_codes: list[str] = []
    last_checked_at: Optional[datetime.datetime] = None
    updated_at: Optional[datetime.datetime] = None


class UpdateStatusOut(BaseModel):
    finished: Optional[datetime.datetime] = None  # None: it has not run yet
    status: str = ""  # "OK", "SKIPPED", "FAILED, ..."
    details: list[str] = []
    packages: Optional[list[str]] = None  # with known vulnerabilities; None = could not be checked
    next_run: Optional[datetime.datetime] = None
    ok: bool


class BackupStatusOut(BaseModel):
    last_backup: Optional[datetime.datetime] = None
    overdue: bool
    interval_days: int


class ProvisioningLastCheckedOut(BaseModel):
    # A narrow, require_viewer-safe read of CardholderProvisioningSettings.
    # last_checked_at - the full settings object (consumer_secret) is
    # admin-only, but "when was this last checked" is harmless to show
    # anyone who can already see the Updates tab (admin/approver/monitor).
    last_checked_at: Optional[datetime.datetime] = None


class ProvisioningCheckIn(BaseModel):
    # yyyyMMddHHmmssZ - admin-only manual override of the resync start
    # time (normally CardholderProvisioningSettings.last_checked_at). Lets an
    # admin re-pull a window that already scrolled past without waiting
    # for that person's record to change again.
    since_override: Optional[str] = Field(default=None, pattern=r"^\d{14}Z$")


class ProvisioningPendingOut(BaseModel):
    id: int
    idauto_id: str
    kind: str  # "new" | "changed" | "inactive" | "returned"
    revision: str = ""  # sent back on approve, which refuses if the item changed since
    cardholder_id: Optional[int] = None
    proposed_name: str
    current_name: Optional[str] = None  # "changed"/"inactive" only
    existing_card_number: Optional[str] = None  # "changed" only - their badge on file, for context
    # A person can carry more than one RapidIdentity location code.
    location_codes: list[str] = []
    # idautoPersonJobCode as snapshotted on ProvisioningPending.job_code.
    job_code: Optional[str] = None
    # Admin-supplied title for job_code (models.JobCodeTitle), if any.
    job_title: Optional[str] = None
    # Location code -> its friendly name (LocationDoorMapping.name), for
    # every code in location_codes and (for a "changed" row) the
    # cardholder's current codes. A code with no name is left out.
    location_labels: dict[str, str] = {}
    # "changed" only: the job codes on file now, beside job_code (proposed).
    current_job_codes: list[str] = []
    # "changed"/"inactive": the time groups the person is in today.
    current_time_groups: list[str] = []
    # "returned" only: the doors approving opens, and the old access it removes.
    opens_doors: list[str] = []
    old_access: list[str] = []
    detail: Optional[str] = None
    created_at: datetime.datetime


class ProvisioningApproveIn(BaseModel):
    revision: Optional[str] = None  # ProvisioningPendingOut.revision, as shown
    card_number: Optional[str] = None  # "new" and "returned"; for "returned" it is their only badge
    # Time group (Updates tab "Time" column). For a "new" or "returned" person: the group
    # to put them in (None = no group = 24/7). For a "changed" person it
    # applies only when change_time is set: their time groups become just
    # this one (None = none, 24/7); otherwise they keep what they have.
    time_group_id: Optional[int] = None
    change_time: bool = False


class TimeGroupOut(BaseModel):
    id: int
    name: str
    schedule: Optional[str] = None


class ProvisioningDismissedOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    idauto_id: str
    proposed_name: str = ""
    dismissed_at: datetime.datetime


class ProvisioningCheckOut(BaseModel):
    ok: bool
    new_count: int = 0
    changed_count: int = 0
    inactive_count: int = 0
    returned_count: int = 0
    error: Optional[str] = None


class CardholderProvisioningTestIn(BaseModel):
    # yyyyMMddHHmmssZ (LDAP generalizedTime) - always required so a test
    # call always uses the feed's sinceTime resync mode, never the bare
    # delta mode, which would silently advance the server-side cursor.
    since_time: str = Field(pattern=r"^\d{14}Z$")


class CardholderProvisioningTestOut(BaseModel):
    ok: bool
    status_code: Optional[int] = None
    record_count: Optional[int] = None
    sample: list[dict] = []
    error: Optional[str] = None


class WaveServerIn(BaseModel):
    name: str
    server_url: str
    auth_type: Literal["local", "cloud"] = "local"  # "local" (or LDAP) account, or "cloud" (WAVE Sync)
    username: str
    password: str
    verify_tls: bool = False


class WaveServerOut(BaseModel):
    # Never echoes the stored password back (same write-only shape as
    # SmtpSettingsOut.password_set).
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    server_url: str
    auth_type: str = "local"
    username: str
    verify_tls: bool = False
    password_set: bool = False  # models.WaveServer.password_set
    cloud_id: Optional[str] = None
    updated_at: Optional[datetime.datetime] = None


class WaveTestOut(BaseModel):
    ok: bool
    camera_count: Optional[int] = None
    error: Optional[str] = None


class WaveCameraOut(BaseModel):
    id: str
    name: str
    server_id: int
    server_name: str


class LocationCodesOut(BaseModel):
    ok: bool
    codes: list[str] = []
    error: Optional[str] = None


class JobCodeTitleIn(BaseModel):
    # Blank clears the title for this code.
    title: str = Field("", max_length=200)


class JobCodeTitleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    job_code: str
    title: str
    # Only on GET /job-titles: an active cardholder or a pending item has it.
    in_use: bool = False
    # Door tags ticked for this job (models.job_code_door_tags).
    tag_ids: list[int] = []
    # The hours this job's doors open (models.JobCodeTimeGroup); None = no limit.
    group_id: Optional[int] = None


class JobCodeTagsIn(BaseModel):
    tag_ids: list[int] = []


class JobCodeTimeGroupIn(BaseModel):
    group_id: Optional[int] = None  # None: the job's doors have no time limit of their own


class FirmwareBuildOut(BaseModel):
    ok: bool
    size_bytes: int
    version: str
    ota_bin_size_bytes: int
    sha256: Optional[str] = None
    signature: Optional[str] = None
    signing_key_fingerprint: Optional[str] = None


class GuiPasswordIn(BaseModel):
    password: str


class GuiLoginIn(BaseModel):
    username: str = Field(max_length=500)
    password: str = Field(max_length=500)


class GuiLoginOut(BaseModel):
    token: str
    role: str
    username: str
    sso_only: bool = False


class GuiVerifyOut(BaseModel):
    ok: bool
    role: str
    username: str
    sso_only: bool = False


class GuiStatusOut(BaseModel):
    accounts_exist: bool
    sso_enabled: bool = False
    sso_label: Optional[str] = None


class GuiAccountCreateIn(BaseModel):
    username: str
    role: str  # "admin", "approver" or "monitor"
    # Give an email and no password to send a "set your password" link;
    # give a password to set one directly.
    email: Optional[str] = None
    password: Optional[str] = None
    sso_only: bool = False  # single sign-on only: email required, no password


class GuiInviteTokenIn(BaseModel):
    token: str


class GuiInviteInfoOut(BaseModel):
    username: str


class GuiAcceptInviteIn(BaseModel):
    token: str
    password: str


class GuiChangePasswordIn(BaseModel):
    current_password: str
    new_password: str


class GuiAccountUpdateIn(BaseModel):
    password: Optional[str] = None
    active: Optional[bool] = None
    sso_only: Optional[bool] = None


class GuiAccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    role: str
    active: bool
    created_at: datetime.datetime
    invite_pending: bool = False
    invite_expires_at: Optional[datetime.datetime] = None
    sso_only: bool = False
    email: Optional[str] = None
    notify_controller: bool = False
    notify_blocked: bool = False
    notify_group: bool = False
    notify_lockdown: bool = False
    notify_certificate: bool = False
    notify_door_propped: bool = False
    notify_provisioning_updates: bool = False
    notify_lost_credential: bool = False
    notify_access_review: bool = False


class PersonLiteOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str


class AppSettingsIn(BaseModel):
    default_unlock_seconds: int = Field(default=7, ge=1, le=120)
    # Upper bound matters too: the controller multiplies this out to
    # milliseconds in 32-bit arithmetic.
    default_propped_alert_minutes: int = Field(default=1, ge=1, le=1440)
    timezone: str = "UTC"


class AppSettingsOut(AppSettingsIn):
    model_config = ConfigDict(from_attributes=True)
    updated_at: Optional[datetime.datetime] = None


class HistoryIn(BaseModel):
    # 0 = keep everything. Otherwise at least a month, so a typo can't wipe the log.
    days: int = Field(ge=0, le=3650)

    @field_validator("days")
    @classmethod
    def _at_least_a_month(cls, v: int) -> int:
        if 0 < v < 30:
            raise ValueError("keep at least 30 days, or 0 to keep everything")
        return v


class HistoryTableOut(BaseModel):
    label: str
    rows: int
    oldest: Optional[datetime.datetime] = None
    bytes: Optional[int] = None
    fixed_days: Optional[int] = None  # not governed by the setting


class HistoryOut(BaseModel):
    days: int
    tables: list[HistoryTableOut]
    database_bytes: Optional[int] = None


class FacilityCodeUpdateOut(BaseModel):
    credential_id: int
    cardholder_id: int
    cardholder_name: str
    current_value: str
    observed_facility_code: str
    proposed_value: str


class NtpTestIn(BaseModel):
    server: str


class NtpTestOut(BaseModel):
    ok: bool
    offset_seconds: Optional[float] = None
    stratum: Optional[int] = None
    error: Optional[str] = None


class SmtpSettingsIn(BaseModel):
    enabled: bool = False
    host: Optional[str] = None
    port: int = 25
    security: str = "none"
    username: Optional[str] = None
    # None/empty = keep the stored password; the GUI never has it to send back.
    password: Optional[str] = None
    clear_password: bool = False
    verify_tls: bool = True
    from_address: Optional[str] = None
    offline_grace_minutes: int = 10
    gui_url: Optional[str] = None


class SmtpSettingsOut(BaseModel):
    enabled: bool
    host: Optional[str] = None
    port: int
    security: str
    username: Optional[str] = None
    password_set: bool
    verify_tls: bool
    from_address: Optional[str] = None
    offline_grace_minutes: int
    gui_url: Optional[str] = None
    updated_at: Optional[datetime.datetime] = None


class SsoSettingsIn(BaseModel):
    enabled: bool = False
    button_label: Optional[str] = None
    issuer_url: Optional[str] = None
    client_id: Optional[str] = None
    # None/empty = keep the stored secret (same convention as MistSettingsIn.api_key).
    client_secret: Optional[str] = None
    allowed_domain: Optional[str] = None


class SsoSettingsOut(BaseModel):
    enabled: bool = False
    button_label: Optional[str] = None
    issuer_url: Optional[str] = None
    client_id: Optional[str] = None
    client_secret_set: bool = False
    allowed_domain: Optional[str] = None
    redirect_uri: Optional[str] = None  # what to register with the provider; None until the Door Access URL is set


class SsoTestOut(BaseModel):
    ok: bool
    message: str


class SsoExchangeIn(BaseModel):
    code: str


class MistSettingsIn(BaseModel):
    org_id: Optional[str] = None
    # None/empty = keep the stored key; the GUI never has it to send back
    # (same convention as SmtpSettingsIn.password).
    api_key: Optional[str] = None
    clear_api_key: bool = False


class MistSettingsOut(BaseModel):
    org_id: Optional[str] = None
    api_key_set: bool
    updated_at: Optional[datetime.datetime] = None


class MistTestOut(BaseModel):
    ok: bool
    org_name: Optional[str] = None
    error: Optional[str] = None


_MQTT_INTEGRATION_PERMISSIONS = {"read", "control"}


def _clean_integration_name(v: Optional[str]) -> Optional[str]:
    # The name is written into the broker's ACL file as a comment; a line
    # break in it makes mqtt_auth.render() refuse the whole file, which
    # stops every controller's login/ACL from being updated.
    if v is None:
        return None
    v = re.sub(r"[\x00-\x1f\x7f]+", " ", v).strip()
    if not v or len(v) > 64:
        raise ValueError("name must be 1-64 characters")
    return v


class MqttIntegrationCreate(BaseModel):
    name: str
    permission: str = "read"

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v):
        return _clean_integration_name(v)

    @field_validator("permission")
    @classmethod
    def _valid_permission(cls, v):
        if v not in _MQTT_INTEGRATION_PERMISSIONS:
            raise ValueError(f"permission must be one of {sorted(_MQTT_INTEGRATION_PERMISSIONS)}")
        return v


class MqttIntegrationUpdate(BaseModel):
    name: Optional[str] = None
    permission: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v):
        return _clean_integration_name(v)

    @field_validator("permission")
    @classmethod
    def _valid_permission(cls, v):
        if v is not None and v not in _MQTT_INTEGRATION_PERMISSIONS:
            raise ValueError(f"permission must be one of {sorted(_MQTT_INTEGRATION_PERMISSIONS)}")
        return v


class MqttIntegrationOut(BaseModel):
    # Never echoes secret_key or the derived password - see models.MqttIntegration.
    id: int
    name: str
    username: str
    permission: str
    created_at: datetime.datetime
    rotated_at: Optional[datetime.datetime] = None


class MqttIntegrationCredentialOut(MqttIntegrationOut):
    # Only ever returned once, from create/rotate - see routers/mqtt_integrations.py.
    password: str


class SmtpTestIn(BaseModel):
    to: str  # required - no more shared recipient list to fall back to


class SmtpTestOut(BaseModel):
    ok: bool
    message: str
