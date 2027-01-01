
from sqlalchemy import (
    Column,
    Integer,
    Float,
    String,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Table,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from .database import Base
from .clock import utcnow

cardholder_groups = Table(
    "cardholder_groups",
    Base.metadata,
    Column("cardholder_id", Integer, ForeignKey("cardholders.id", ondelete="CASCADE"), primary_key=True),
    Column("group_id", Integer, ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
)

# A door carries any number of tags (Staff, Admin, Kitchen, ...).
# tag_access.py decides who can open a door from them.
door_tag_links = Table(
    "door_tag_links",
    Base.metadata,
    Column("door_id", Integer, ForeignKey("doors.id", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", Integer, ForeignKey("door_tags.id", ondelete="CASCADE"), primary_key=True),
)

# Which door tags a job needs (a cook -> Kitchen). Keyed by the bare job
# code rather than JobCodeTitle, so a code with no title can have tags too.
job_code_door_tags = Table(
    "job_code_door_tags",
    Base.metadata,
    Column("job_code", String, primary_key=True),
    Column("tag_id", Integer, ForeignKey("door_tags.id", ondelete="CASCADE"), primary_key=True),
)

# Cardholder.holder_type values, for people not managed by the feed.
HOLDER_TYPES = ("contractor", "emergency", "other")


class Cardholder(Base):
    __tablename__ = "cardholders"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    # Optional 672-char weekly schedule (7 days x 96 15-min slots,
    # Monday first, '1'=allowed/'0'=not) narrowing this cardholder's access
    # on top of whatever their group(s) already allow. NULL means no
    # personal restriction — see services.schedule_allows().
    schedule = Column(String, nullable=True)
    # RapidIdentity's stable person ID for correlating feed records to this
    # cardholder. NULL for manually-created cardholders.
    idauto_id = Column(String, unique=True, nullable=True, index=True)
    # Comma-joined, sorted list of location codes from the feed. Used as the
    # diff baseline for provisioning checks to detect location (and group)
    # changes. NULL if never provisioned or no location reported. Stored as a
    # single string column because it is only ever read/written as a whole
    # set, never queried by individual code.
    provisioning_location_codes = Column("provisioning_location_code", String, nullable=True)
    # Comma-separated RapidIdentity idautoPersonJobCode values. Display only;
    # job codes are kept current by every feed check. NULL for anyone not
    # provisioned from the feed.
    provisioning_job_codes = Column(String, nullable=True)
    # When true, ignore job-based tags at feed buildings and use only personal
    # tags (CardholderTagGrant). Prevents overly broad access for substitutes
    # working across multiple schools.
    tags_personal_only = Column(Boolean, nullable=False, default=False, server_default="false")
    # False once an admin takes a feed person over by hand ("Stop managing from
    # feed"): the feed then raises nothing for them, and their stored job codes
    # stop giving door tags (tag_access.py), since nothing keeps them current.
    # idauto_id is kept so a return to the feed can be offered as a "relink"
    # item instead of a duplicate new person. People created by hand have no
    # idauto_id and are not managed by the feed either way (managed_by_feed).
    feed_managed = Column(Boolean, nullable=False, default=True, server_default="true")
    # For people not managed by the feed: "contractor", "emergency" or "other"
    # (HOLDER_TYPES). Emergency services credentials also open doors during a
    # lockdown (services.compute_lockdown_override()).
    holder_type = Column(String, nullable=True)
    sponsor = Column(String, nullable=True)  # why they have access / who asked for it
    # Last local day their credentials work (contractors must have one).
    # Checked in services.compute_allowlists(), like Credential.expires_at.
    access_until = Column(Date, nullable=True)
    # When someone should confirm this access is still needed (emergency
    # services). Reminder only: it never turns access off.
    review_by = Column(Date, nullable=True)
    # The end/review date each renewal email was last sent for
    # (services.renewal_tick()). Extending moves the date, so the next
    # window gets its own emails.
    renewal_notice_for = Column(Date, nullable=True)
    renewal_urgent_for = Column(Date, nullable=True)

    @property
    def managed_by_feed(self) -> bool:
        return self.idauto_id is not None and self.feed_managed

    @property
    def job_codes(self) -> list[str]:
        return [c for c in (self.provisioning_job_codes or "").split(",") if c]

    groups = relationship(
        "Group", secondary=cardholder_groups, back_populates="cardholders", order_by="Group.name"
    )
    tag_grants = relationship(
        "CardholderTagGrant", back_populates="cardholder", cascade="all, delete-orphan",
        order_by="CardholderTagGrant.id",
    )
    credentials = relationship(
        "Credential", back_populates="cardholder", cascade="all, delete-orphan"
    )


class Credential(Base):
    """One badge or PIN belonging to a cardholder. A cardholder can carry several
    (a replacement badge issued without revoking the old one, a PIN
    for keypad-equipped readers, etc.) — every credential value grants
    the same access as any other belonging to that cardholder."""

    __tablename__ = "credentials"

    id = Column(Integer, primary_key=True)
    cardholder_id = Column(Integer, ForeignKey("cardholders.id", ondelete="CASCADE"), nullable=False)
    # "badge" or "pin": a label for the GUI, not used for matching. The value
    # is "facilityCode-number" either way, the string the firmware compares. A
    # bare number (no "-") ignores the facility code.
    type = Column(String, nullable=False, default="badge")
    value = Column(String, unique=True, nullable=False, index=True)
    # Facility code actually seen on a real swipe matching this
    # credential's number, recorded automatically (see
    # routers/controller.py) regardless of matching mode — lets a
    # lenient (bare-number) credential's true facility code be
    # discovered over time, so it can eventually be edited to the
    # strict "facilityCode-number" form without ever needing to
    # physically re-scan the card.
    observed_facility_code = Column(String, nullable=True)
    # Valid through 23:59:59 in the district's local timezone
    # (AppSettings.timezone). NULL means no expiration. Checked in
    # services.compute_allowlist() alongside the active flag. The firmware's
    # 20-minute allowlist poll catches lapsed dates automatically.
    expires_at = Column(Date, nullable=True)
    # Not deleted when lost: it can be un-marked without re-issuing, and old
    # swipes stay attributed. compute_allowlist() skips it. Any swipe of it,
    # granted or denied, emails whoever opted into notify_lost_credential.
    is_lost = Column(Boolean, nullable=False, default=False, server_default="false")

    cardholder = relationship("Cardholder", back_populates="credentials")


class Group(Base):
    __tablename__ = "groups"

    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, nullable=False)
    # Same 672-char weekly-schedule format as Cardholder.schedule. NULL means
    # no time limit. Groups only set time; door tags decide which doors.
    schedule = Column(String, nullable=True)
    # When true, a badge swipe by any member is emailed to every cardholder who
    # ticked "group activity" (see notifications.group_activity).
    notify_activity = Column(Boolean, nullable=False, default=False, server_default="false")

    cardholders = relationship(
        "Cardholder", secondary=cardholder_groups, back_populates="groups", order_by="Cardholder.name"
    )

    @property
    def member_count(self):
        """Active members (the Groups list shows it)."""
        return sum(1 for c in self.cardholders if c.active)


class Door(Base):
    __tablename__ = "doors"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    location = Column(String, nullable=True)
    # slug used in MQTT topics and REST paths, e.g. "front-office"
    slug = Column(String, unique=True, nullable=False, index=True)
    unlock_seconds = Column(Integer, default=7, nullable=False)
    # Set when a hold-open window is active; the background loop in
    # main.py releases it (publishes hold/set OFF) once this passes.
    # NULL means not currently held open. Always has a cap — see
    # HoldIn's minutes validation in routers/admin.py — there is no
    # indefinite hold anymore.
    hold_until = Column(DateTime, nullable=True)
    # Set when a mass-lockdown window is active for this door. Deny-all (badge
    # reads AND remote unlock). Deliberately a separate flag from hold_until
    # because hold-open and lockdown are opposite states that must never be
    # conflated. The background loop in main.py releases it once this
    # timestamp passes.
    lockdown_until = Column(DateTime, nullable=True)
    # WAVE's own device id. Name is cached at assignment time for display
    # only; not validated on read, so a camera renamed or removed in Wave
    # shows stale name until reassigned. No footage or thumbnail is stored.
    wave_camera_id = Column(String, nullable=True)
    wave_camera_name = Column(String, nullable=True)
    # Which configured WaveServer connection this camera came from - most
    # sites only ever have one row there, but this disambiguates for a
    # district running several separate, unmerged WAVE Systems. SET NULL
    # (not CASCADE) on delete so removing a server connection doesn't
    # silently wipe a door's camera assignment - the id/name pointer above
    # is left in place, just orphaned, same as a camera renamed in Wave.
    wave_server_id = Column(Integer, ForeignKey("wave_servers.id", ondelete="SET NULL"), nullable=True)
    # Admin-set gate: door_propped/door_propped_clear ControllerEvent rows and
    # notifications are only ever raised for a door with this set True.
    # Prevents false alarms from INPUT_PULLUP floating HIGH on unwired doors.
    has_position_sensor = Column(Boolean, nullable=False, default=False, server_default="false")

    tags = relationship("DoorTag", secondary=door_tag_links, back_populates="doors", order_by="DoorTag.name")

    @property
    def tag_ids(self) -> list[int]:
        return [t.id for t in self.tags]

    @property
    def label(self) -> str:
        """For emails: several buildings have a "Main Entrance"."""
        return f"{self.location} {self.name}" if (self.location or "").strip() else self.name


class DoorTag(Base):
    """A label for a kind of door (Staff, Admin, Kitchen, ...). The list is
    kept in Settings so the same tag isn't spelled two ways."""

    __tablename__ = "door_tags"

    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, nullable=False)
    # Put on every door created from now on (admin.create_door), for tags
    # meant to be on every door (Admin, Maint, Emergency Services).
    on_new_doors = Column(Boolean, nullable=False, default=False, server_default="false")

    doors = relationship("Door", secondary=door_tag_links, back_populates="tags", order_by="Door.name")


class Controller(Base):
    """Identified by MAC address. Created automatically on first announcement;
    unclaimed (api_key NULL) until an admin claims it. Claiming sets
    relay_count (1, 2, or 4) and creates that many ControllerRelay rows.
    Current firmware only drives relay_index 0 (primary_door); additional
    channels on multi-relay boards will not receive live allowlist/unlock
    traffic until firmware gains multi-channel support.
    """

    __tablename__ = "controllers"

    id = Column(Integer, primary_key=True)
    mac_address = Column(String, unique=True, nullable=False, index=True)
    relay_count = Column(Integer, nullable=False, default=1)
    # Which physical reader technology this controller's firmware should
    # drive (see firmware/src/card_reader.h's CardReader abstraction) - set
    # by an admin at claim time in admin.py's claim_controller(), same
    # mechanism/timing as relay_count and door assignment, and delivered to
    # the device the same way (routers/provision.py's announce() response).
    # "wiegand" or "osdp" (schemas._READER_TYPES). Another reader type is one
    # more accepted value there and one more CardReader subclass in firmware.
    reader_type = Column(String, nullable=False, default="wiegand")
    # Which firmware this controller is offered. "release" (default) gets the
    # released build; "candidate" gets the built-but-not-released one, so an
    # admin can try a build on one board before releasing it fleet-wide.
    ota_channel = Column(String, nullable=False, default="release")
    # Wi-Fi transmit power for this one board, sent in the allow-list poll:
    # "auto" (starts at 15 dBm and adjusts, firmware/src/tx_auto.h),
    # "max", or a fixed level in dBm ("17", "15", "13", "11", "8.5").
    # Keep the default the same as the firmware's TX_DEFAULT_MODE.
    wifi_tx_power_setting = Column(String, nullable=False, default="auto")
    api_key = Column(String, unique=True, nullable=True, index=True)
    # Set the first (and only the first) time /api/provision/announce
    # actually hands api_key back to the device. NULL again whenever a
    # fresh key is minted (see admin.py's claim_controller). Without
    # this, re-announcing an already-claimed MAC — trivial for anyone
    # holding the shared PROVISION_KEY, which every controller ships —
    # re-discloses that controller's permanent api_key forever. See
    # routers/provision.py.
    api_key_delivered_at = Column(DateTime, nullable=True)
    # Random secret returned on the first /announce ever seen for this MAC;
    # the board must send it back on every later call. Anyone with
    # PROVISION_KEY and the MAC could otherwise announce faster than the real
    # board and collect its api_key. NULL means not issued yet.
    claim_secret = Column(String, nullable=True)
    # When claim_secret was last issued or correctly echoed. Lets announce()
    # replace a secret whose one response never reached the board
    # (CLAIM_SECRET_STALE_AFTER).
    claim_secret_issued_at = Column(DateTime, nullable=True)
    # Updated on every /api/controller/allowlist poll (not just at
    # claim time), so this stays live instead of frozen at whatever
    # version the device was running when first claimed.
    firmware_version = Column(String, nullable=True)
    # A version the device itself tried via OTA, failed to boot
    # healthily on, and was automatically rolled back from — see
    # main.cpp's checkForOtaUpdate()/confirmOtaHealthy(). The device
    # won't retry this exact version again; only a build newer than
    # this one will re-trigger an OTA attempt. NULL means no known
    # failure.
    last_failed_ota_version = Column(String, nullable=True)
    # A firmware_version reported exactly once so far, not yet logged as
    # ota_success - see authenticate_controller()'s confirm-on-second-
    # sighting logic. A single report isn't trustworthy: it could be the
    # device's very first post-OTA request before it's actually confirmed
    # itself healthy, or (after a self-triggered revert) just the old
    # version reappearing, which must NOT look like a fresh "success".
    pending_firmware_version = Column(String, nullable=True)
    last_seen = Column(DateTime, nullable=True)
    # Reported alongside firmware_version on every authenticated request
    # (main.cpp's addHealthHeaders()) - plain live state, overwritten each
    # time, no confirm-on-repeat bookkeeping needed since these aren't an
    # identity like a version string. largest_free_block matters more
    # than free_heap for spotting trouble: mbedTLS needs one contiguous
    # buffer per TLS session, so a device can show plenty of free heap
    # while still being too fragmented to open a new handshake.
    free_heap_bytes = Column(Integer, nullable=True)
    largest_free_block_bytes = Column(Integer, nullable=True)
    uptime_seconds = Column(Integer, nullable=True)
    # Reported by the device with other health headers. Confirms whether a
    # hostname change actually took on the device, versus AP/DHCP/Mist side
    # not reflecting it yet.
    wifi_hostname = Column(String, nullable=True)
    # Reported by the device with the other health headers.
    # wifi_rssi_dbm is how well the board hears its AP (Mist shows only the
    # AP's side).
    # reset_reason is why it last started (esp_reset_reason()).
    wifi_rssi_dbm = Column(Integer, nullable=True)
    reset_reason = Column(String, nullable=True)
    # Max TX power ceiling read back from WiFi.getTxPower() in dBm.
    # Distinguishes software power limits from physical TX-path hardware
    # issues.
    wifi_tx_power_dbm = Column(Float, nullable=True)
    # Country code the radio reports it is using (X-Wifi-Country), read
    # back from the driver rather than copied from the build setting.
    wifi_country = Column(String, nullable=True)
    # From the MQTT heartbeat (see mqtt_client._on_heartbeat_message):
    # when the last one arrived, and how many bytes of events the board is
    # still holding because it couldn't upload them.
    last_heartbeat_at = Column(DateTime, nullable=True)
    queued_event_bytes = Column(Integer, nullable=True)
    # Matched by WiFi MAC against Mist's currently-associated wireless
    # clients, not reported by the controller. NULL if Mist is unconfigured,
    # the device is offline, or sync hasn't occurred. Populated for unclaimed
    # devices as a location hint independent of the claim flow.
    mist_ap_name = Column(String, nullable=True)
    mist_ap_seen_at = Column(DateTime, nullable=True)
    # How strongly the AP hears this controller, per Mist (stats/clients),
    # and when Mist measured it. The other half of wifi_rssi_dbm (how the
    # board hears the AP). Sent to the board in the poll for auto transmit
    # power, and used for the "lopsided link" warning on the Controllers tab.
    mist_rssi_dbm = Column(Integer, nullable=True)
    mist_rssi_at = Column(DateTime, nullable=True)
    # The AP the board says it is joined to (BSSID, lowercase hex, and
    # channel), from its heartbeat. The board's view; mist_ap_name is Mist's.
    wifi_bssid = Column(String, nullable=True)
    wifi_channel = Column(Integer, nullable=True)
    # The board's latest scan for our SSID (doors/<slug>/diag): JSON text,
    # {"why", "cur", "cur_rssi", "aps": [{"b", "r", "ch"}]}, strongest first.
    wifi_scan = Column(String, nullable=True)
    wifi_scan_at = Column(DateTime, nullable=True)
    # Tracks staleness of the cached allowlist. Both the poll fallback and
    # MQTT-triggered fetches update this timestamp. The controller evaluates
    # schedules and deactivation server-side only; an offline controller
    # continues granting access based on its last cached list.
    allowlist_fetched_at = Column(DateTime, nullable=True)

    relays = relationship(
        "ControllerRelay",
        back_populates="controller",
        cascade="all, delete-orphan",
        order_by="ControllerRelay.relay_index",
    )

    @property
    def primary_door(self):
        """The door wired to relay 0 — the only channel current
        firmware knows how to drive. See class docstring."""
        for relay in self.relays:
            if relay.relay_index == 0:
                return relay.door
        return None


class ControllerRelay(Base):
    """One relay channel on a physical Controller board, independently
    assignable to a door. relay_index is 0-based; a controller has
    exactly `relay_count` of these, created at claim time."""

    __tablename__ = "controller_relays"
    __table_args__ = (
        UniqueConstraint("controller_id", "relay_index", name="uq_controller_relay_index"),
    )

    id = Column(Integer, primary_key=True)
    controller_id = Column(Integer, ForeignKey("controllers.id", ondelete="CASCADE"), nullable=False)
    relay_index = Column(Integer, nullable=False)
    door_id = Column(Integer, ForeignKey("doors.id", ondelete="SET NULL"), nullable=True)

    controller = relationship("Controller", back_populates="relays")
    door = relationship("Door")


class MqttIntegration(Base):
    """Admin-issued MQTT login for integrations like Home Assistant. Username is
    derived from id (never stored); password is HMAC-derived from server
    secret and this row's secret_key (only secret_key is stored). Shown once
    at creation/rotation; only "rotate" is available. Permission is strictly
    "read" or "control". "control" allows unlock/set and hold/set only.
    Lockdown/set, restart/set, and raw allow-list topics are never exposed to
    any integration credential.
    """

    __tablename__ = "mqtt_integrations"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    secret_key = Column(String, nullable=False)
    permission = Column(String, nullable=False, default="read")
    created_at = Column(DateTime, nullable=False, default=utcnow)
    rotated_at = Column(DateTime, nullable=True)


class MistSettings(Base):
    """Singleton row (id is always 1) for a Juniper Mist org connection.
    Read-only: only looks up which AP a controller's WiFi MAC is associated
    to. Plaintext api_key is write-only (never returned in
    schemas.MistSettingsOut) to prevent exposure on shared admin screens.
    """

    __tablename__ = "mist_settings"

    id = Column(Integer, primary_key=True)
    org_id = Column(String, nullable=True)
    api_key = Column(String, nullable=True)
    updated_at = Column(DateTime, nullable=True)


class FirmwareSettings(Base):
    """Singleton row (id is always 1) holding the values the web GUI's
    firmware builder needs that aren't already known from the backend's
    own environment (WiFi creds, the LAN-reachable host, and pin
    overrides) — MQTT credentials and the provisioning key are pulled
    straight from the backend's env instead of being duplicated here."""

    __tablename__ = "firmware_settings"

    id = Column(Integer, primary_key=True)
    wifi_ssid = Column(String, nullable=True)
    wifi_password = Column(String, nullable=True)
    # LAN-reachable IP/hostname for both BACKEND_HOST and MQTT_HOST —
    # same box for every pilot deployment so far, see config.h.example.
    backend_host = Column(String, nullable=True)
    # G26/G27 put the whole reader on one header (JP1). See
    # docs/hardware-and-pins.md before changing a pin.
    wiegand_d0_pin = Column(Integer, nullable=False, default=26)
    wiegand_d1_pin = Column(Integer, nullable=False, default=27)
    # 12, not 16. Confirmed on actual 30A board; 16 was an unverified guess
    # from a similar 10A board.
    relay_pin = Column(Integer, nullable=False, default=12)
    relay_active_high = Column(Boolean, nullable=False, default=True)
    # Version string of whatever firmware-builder last produced —
    # what /api/controller/allowlist offers devices to compare against
    # their own compiled-in FIRMWARE_VERSION for OTA. Set by
    # routers/firmware.py's build_firmware() from the builder's response.
    latest_version = Column(String, nullable=True)
    # SHA-256 (hex) of that build's OTA image. Catches a corrupted download;
    # the signature below is what proves the image is genuine.
    latest_sha256 = Column(String, nullable=True)
    # Base64 RSA/PKCS#1-v1.5/SHA-256 signature of the raw OTA app image,
    # signed by firmware-builder's private key (never held here). Prevents
    # MITM of the backend from forging signatures for swapped images. Verified
    # by main.cpp's verifyOtaSignature() against OTA_VERIFY_PUBLIC_KEY_PEM
    # baked into firmware.
    latest_signature = Column(String, nullable=True)
    # Candidate build not yet offered to devices. POST
    # /api/admin/firmware/release copies these into latest_* fields to prevent
    # accidental release to all controllers.
    candidate_version = Column(String, nullable=True)
    candidate_sha256 = Column(String, nullable=True)
    candidate_signature = Column(String, nullable=True)
    candidate_built_at = Column(DateTime, nullable=True)
    # Optional NTP host controllers try first for time (baked into the
    # firmware at build time, like the WiFi settings) - for a network that
    # blocks public NTP but has its own time server. Public pools remain
    # as fallbacks. NULL/empty = public pools only.
    ntp_server = Column(String, nullable=True)
    # Two-letter Wi-Fi country code baked into the firmware (US, CA, GB...).
    # It sets which channels and transmit power the radio may use. NULL =
    # the driver's own default ("01", a conservative worldwide setting).
    wifi_country = Column(String, nullable=True)
    # NULL means "still using the env-var value" — the common case, and how a
    # fresh install starts. Set by firmware.py's rotate_provision_key(); never
    # surfaced back to the GUI. Rotating does NOT affect already-claimed
    # controllers (they never call /announce again), only devices still
    # waiting to be claimed or freshly BOOT-hold-reset back to unclaimed,
    # which need a reflash with a build made after the rotation.
    provision_key_override = Column(String, nullable=True)
    provision_key_rotated_at = Column(DateTime, nullable=True)
    # Fingerprint of the OTA-signing key from the most recent successful
    # build. NULL until the first build succeeds. Sent back on every build
    # request to prevent firmware-builder from silently creating or signing
    # with a different key than the one already-flashed controllers trust.
    signing_key_fingerprint = Column(String, nullable=True)
    updated_at = Column(DateTime, nullable=True)


class CardholderProvisioningSettings(Base):
    """Singleton row (id is always 1) for the RapidIdentity Connect "Changed
    Person Users Feed" connection — see routers/cardholder_provisioning.py. Plaintext
    consumer_secret, same threat model as FirmwareSettings.wifi_password
    above (pilot on a trusted LAN, admin-key-gated GUI)."""

    __tablename__ = "cardholder_provisioning_settings"

    id = Column(Integer, primary_key=True)
    # Base REST-points URL; /changedUsers is appended at call time.
    server_url = Column(String, nullable=True)
    consumer_key = Column(String, nullable=True)
    consumer_secret = Column(String, nullable=True)
    # Our own resync cursor for check_for_updates() - NOT RapidIdentity's
    # server-side delta cursor, which this feature never touches (always
    # calls the feed in sinceTime resync mode). NULL means "never checked",
    # so the first check pulls everything from EPOCH_SINCE_TIME.
    last_checked_at = Column(DateTime, nullable=True)
    # Persisted to avoid triggering a full resync on backend restarts. NULL
    # means never run yet, which triggers one initial resync.
    last_full_resync_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)
    # Comma-joined idautoPersonJobCode values. A person whose current job code
    # is in this list is skipped entirely by run_check() - no
    # ProvisioningPending row, new or changed.
    excluded_job_codes = Column(String, nullable=True)
    # Comma-joined location codes. A person whose location codes are ALL in
    # this list is skipped by run_check(). Someone with one excluded code and
    # one that isn't still comes through.
    excluded_location_codes = Column(String, nullable=True)


class WaveServer(Base):
    """One Hanwha Wisenet WAVE VMS connection. Used only to log in and list
    cameras for linking to a Door; never pulls footage or thumbnails.
    Plaintext password.

    Not a singleton: WAVE's multi-server merging means one connection often
    sees every camera across several physical servers. Most sites need one
    row; add one row per genuinely separate, unmerged WAVE System.

    `name` is an admin-chosen label for the GUI only; never sent to Wave.
    """

    __tablename__ = "wave_servers"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    # e.g. https://nvr.district.local:7001 — no trailing slash assumed;
    # routers/wave.py strips one if present before appending a path. Still
    # required even for auth_type="cloud" - it's how routers/wave.py finds
    # this server's cloudId and where camera/device calls actually go; only
    # the login step itself is redirected to the cloud for that type.
    server_url = Column(String, nullable=False)
    # "local" (a Local/LDAP account created directly on this VMS Server -
    # the default, and what every site should use if it can) or "cloud"
    # (a WAVE Sync account, i.e. the same login used at sync.wavevms.com -
    # for a site with no way to create a local account). See
    # routers/wave.py's _login_local()/_login_cloud().
    auth_type = Column(String, nullable=False, default="local")
    username = Column(String, nullable=False)
    password = Column(String, nullable=False)

    @property
    def password_set(self) -> bool:
        return bool(self.password)

    # Wave servers are typically LAN appliances with a self-signed cert;
    # default to not verifying so Test Connection doesn't fail out of the
    # box on a fresh install. An admin with a real cert can turn this on.
    verify_tls = Column(Boolean, nullable=False, default=False)
    # WAVE's own cloud system id (its /rest/v3/system/info's `cloudId`) -
    # cached opportunistically whenever Test Connection succeeds (see
    # routers/wave.py's _cache_cloud_id()), not admin-settable directly.
    # NULL means either never tested, or this server genuinely isn't
    # connected to WAVE Sync - either way, view_url() just can't build a
    # deep link for it and admin.py's Events tab omits the link for that
    # door rather than erroring.
    cloud_id = Column(String, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    updated_at = Column(DateTime, nullable=True)


class LocationDoorMapping(Base):
    """Maps a feed location code to a Door.location value for tag_access.py.
    all_locations means the code covers every building (the district office).
    name is a friendly display label for the code.
    """

    __tablename__ = "location_door_mappings"

    id = Column(Integer, primary_key=True)
    location_code = Column(String, unique=True, nullable=False, index=True)
    name = Column(String, nullable=True)
    door_location = Column(String, nullable=True)
    all_locations = Column(Boolean, nullable=False, default=False, server_default="false")


class CardholderTagGrant(Base):
    """A door tag given to one person directly, on top of what their job
    gives (a coach from another school: the gym at one building). location NULL = every
    building."""

    __tablename__ = "cardholder_tag_grants"
    __table_args__ = (UniqueConstraint("cardholder_id", "tag_id", "location", name="uq_cardholder_tag_grant"),)

    id = Column(Integer, primary_key=True)
    cardholder_id = Column(Integer, ForeignKey("cardholders.id", ondelete="CASCADE"), nullable=False, index=True)
    tag_id = Column(Integer, ForeignKey("door_tags.id", ondelete="CASCADE"), nullable=False)
    location = Column(String, nullable=True)

    cardholder = relationship("Cardholder", back_populates="tag_grants")
    tag = relationship("DoorTag")

    @property
    def tag_name(self) -> str:
        return self.tag.name if self.tag else ""


class JobCodeTitle(Base):
    """Admin-supplied display-only title for a RapidIdentity idautoPersonJobCode
    value. Changes nothing about provisioning or group assignment.
    """

    __tablename__ = "job_code_titles"

    id = Column(Integer, primary_key=True)
    job_code = Column(String, unique=True, nullable=False, index=True)
    title = Column(String, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class JobCodeTimeGroup(Base):
    """The hours a job's doors open: the doors its door tags give
    (job_code_door_tags) open only while this group's schedule allows.
    Limits only that job's doors, so someone with a second job keeps that
    job's hours there (tag_access.cardholder_times_by_door()). No row = no
    limit from the job. A group used here can't be deleted (admin.delete_group)."""

    __tablename__ = "job_code_time_groups"

    job_code = Column(String, primary_key=True)
    group_id = Column(Integer, ForeignKey("groups.id"), nullable=False)
    group = relationship("Group")


class ProvisioningPending(Base):
    """One row per RapidIdentity person currently awaiting an admin/approver
    decision - upserted (by idauto_id) on every check_for_updates() call
    rather than recomputed live from the feed each time, because the feed's
    sinceTime resync mode only returns records changed since that
    timestamp: recomputing on every load would make an untouched pending
    item silently vanish forever once the window moved past it. See
    routers/cardholder_provisioning.py."""

    __tablename__ = "provisioning_pending"

    id = Column(Integer, primary_key=True)
    idauto_id = Column(String, unique=True, nullable=False, index=True)
    # "new" | "changed" | "inactive" | "returned" (active in the feed, off here)
    kind = Column(String, nullable=False)
    # NULL for "new": the person this item would update or deactivate.
    cardholder_id = Column(Integer, ForeignKey("cardholders.id", ondelete="CASCADE"), nullable=True)
    given_name = Column(String, nullable=True)
    sn = Column(String, nullable=True)
    # Comma-joined, as the feed reported them (see
    # Cardholder.provisioning_location_codes).
    location_codes = Column("location_code", String, nullable=True)
    # Purely for display on the Updates tab. The exclude-list check in
    # run_check() reads the job code from the live feed record, not from here.
    job_code = Column(String, nullable=True)
    # Human-readable diff summary, "changed" rows only (e.g. "Name: Jon Doe
    # -> John Doe; Locations: 1001 -> 1001, 1005"), or why they are inactive.
    detail = Column(String, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)

    cardholder = relationship("Cardholder")


class ProvisioningDismissed(Base):
    """Blocks re-provisioning of dismissed persons during daily full resyncs.
    Prevents silent recreation of ProvisioningPending rows by the resync loop.
    Only applies to "new" or "changed" dismissals; "inactive" items
    come back while the person is still active here. Checked in run_check() before new/changed
    handling. Removable only via undismiss_pending().
    """

    __tablename__ = "provisioning_dismissed"

    id = Column(Integer, primary_key=True)
    idauto_id = Column(String, unique=True, nullable=False, index=True)
    given_name = Column(String, nullable=True)
    sn = Column(String, nullable=True)
    dismissed_at = Column(DateTime, nullable=False, default=utcnow)
    # "changed:..." is the change that was dismissed (_changed_key()). Hides that specific
    # change for provisioned users; different changes (e.g., location or job
    # moves affecting door tags) remain visible. NULL (for dismissed "new"
    # persons) hides the user only while they have no cardholder. "returned:..."
    # hides someone who is off here while their job and buildings stay the same.
    detail = Column(String, nullable=True)


class AppSettings(Base):
    """Singleton row (id is always 1) for small admin-configurable
    values that don't warrant their own table."""

    __tablename__ = "app_settings"

    id = Column(Integer, primary_key=True)
    default_unlock_seconds = Column(Integer, nullable=False, default=7)
    # Minutes a door with has_position_sensor stays open before publishing
    # "propped" instead of "open". Sent to every controller in the retained
    # allowlist payload alongside unlock_seconds. One value for the whole
    # deployment, matching Settings -> Doors & Schedules. Firmware clamps/defaults
    # this to DOOR_PROPPED_ALERT_MS if the controller predates this field or
    # the payload omits it.
    default_propped_alert_minutes = Column(Integer, nullable=False, default=1, server_default="1")
    # IANA tz name (e.g. "America/Chicago") that group/cardholder schedules
    # are evaluated in — see services.schedule_allows(). Everything
    # else in this app stores UTC; this is the one deliberate exception
    # since "8am-4pm" is meaningless without a local timezone.
    timezone = Column(String, nullable=False, default="UTC")
    # Events, controller events and audit entries older than this are deleted
    # daily (history.py). 0 = keep everything.
    history_days = Column(Integer, nullable=False, default=180, server_default="180")
    updated_at = Column(DateTime, nullable=True)


class GuiAccount(Base):
    """A named login for the web GUI, with a role (admin, approver or monitor).
    The server enforces the role on each endpoint (auth.py).
    """

    __tablename__ = "gui_accounts"

    id = Column(Integer, primary_key=True)
    username = Column(String, unique=True, nullable=False, index=True)
    password_salt = Column(String, nullable=False)
    password_hash = Column(String, nullable=False)
    role = Column(String, nullable=False, default="approver")  # "admin", "approver" or "monitor"
    # Email notifications (see notifications.py) - the only place these
    # live. A door-access Cardholder is not a person who uses this app,
    # so has nothing to be notified about; only a GuiAccount does. An
    # account with no address never gets mail whatever its flags say.
    email = Column(String, nullable=True)
    notify_controller = Column(Boolean, nullable=False, default=False, server_default="false")
    notify_blocked = Column(Boolean, nullable=False, default=False, server_default="false")
    notify_group = Column(Boolean, nullable=False, default=False, server_default="false")
    notify_lockdown = Column(Boolean, nullable=False, default=False, server_default="false")
    notify_certificate = Column(Boolean, nullable=False, default=False, server_default="false")
    notify_door_propped = Column(Boolean, nullable=False, default=False, server_default="false")
    notify_provisioning_updates = Column(Boolean, nullable=False, default=False, server_default="false")
    # A credential marked Credential.is_lost was just scanned, granted or
    # denied - its own flag rather than folded into notify_blocked, since
    # this fires regardless of that setting (see Credential.is_lost's
    # own comment) and is worth knowing about even for an admin who
    # doesn't otherwise want every routine denied badge.
    notify_lost_credential = Column(Boolean, nullable=False, default=False, server_default="false")
    # Contractor access ending within a week, and emergency badge reviews due
    # (services.renewal_loop()).
    notify_access_review = Column(Boolean, nullable=False, default=False, server_default="false")
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    # Emailed "set your password" link (routers/gui_auth.py). Only the
    # SHA-256 of the token is stored; the token itself exists only in the
    # email. Single use: cleared when a password is set from it.
    invite_token_hash = Column(String, nullable=True, index=True)
    invite_expires_at = Column(DateTime, nullable=True)
    # Signs in through single sign-on only: no password, no emailed
    # set-password links. Needs an email, which is what SSO matches on.
    sso_only = Column(Boolean, nullable=False, default=False, server_default="false")

    @property
    def invite_pending(self) -> bool:
        return bool(self.invite_token_hash and self.invite_expires_at and self.invite_expires_at > utcnow())


class AccessEvent(Base):
    __tablename__ = "access_events"
    __table_args__ = (
        UniqueConstraint("door_id", "device_event_id", name="uq_door_device_event"),
        Index("ix_access_events_door_received", "door_id", "received_at"),
    )

    id = Column(Integer, primary_key=True)
    door_id = Column(Integer, ForeignKey("doors.id", ondelete="CASCADE"), nullable=False)
    card_number = Column(String, nullable=False)
    granted = Column(Boolean, nullable=False)
    # ESP32-assigned id (e.g. millis()-based) so replayed/re-sent queue
    # entries during store-and-forward don't get double-counted.
    device_event_id = Column(String, nullable=False)
    occurred_at = Column(DateTime, nullable=False)
    received_at = Column(DateTime, default=utcnow, nullable=False, index=True)
    # Why a denial was a denial, when it's not just "not on the
    # allowlist" - currently only ever "lockdown" (see main.cpp's loop(),
    # set when lockdownActive short-circuits isCardAllowed()). Optional,
    # firmware-reported, same as every other EventIn field; None for a
    # normal swipe/remote-unlock/hold event.
    detail = Column(String, nullable=True)


class ControllerEvent(Base):
    """Separate from AccessEvent to avoid bending its badge-swipe shape
    (device_event_id uniqueness, credential fields).
    Event sources already exist on the wire: "online"/"offline" from the
    door's existing `doors/<slug>/status` LWT topic;
    "ota_success"/"ota_failed" synthesized server-side by diffing
    `X-Firmware-Version` and `X-Last-Failed-Ota-Version` headers on
    authenticated controller requests.
    """

    __tablename__ = "controller_events"
    __table_args__ = (Index("ix_controller_events_door_occurred", "door_id", "occurred_at"),)

    id = Column(Integer, primary_key=True)
    door_id = Column(Integer, ForeignKey("doors.id", ondelete="CASCADE"), nullable=False)
    event_type = Column(String, nullable=False)  # "online" | "offline" | "ota_success" | "ota_failed"
    # Firmware version string for ota_success/ota_failed; unused for online/offline.
    detail = Column(String, nullable=True)
    occurred_at = Column(DateTime, default=utcnow, nullable=False, index=True)


class ControllerLinkLog(Base):
    """Why a controller's link dropped, from both ends: the board's own
    record of Wi-Fi/broker drops and roams (source "device", sent on
    doors/<slug>/diag) and Mist's client events for its MAC (source "mist",
    pulled by services.mist_sync_loop). Kept out of ControllerEvent so the
    Events tab doesn't fill with dozens of rows a day for one weak board;
    the Controllers tab shows it per controller. Pruned after
    LINK_LOG_KEEP_DAYS (services.py)."""

    __tablename__ = "controller_link_log"

    id = Column(Integer, primary_key=True)
    controller_id = Column(Integer, ForeignKey("controllers.id", ondelete="CASCADE"), nullable=False, index=True)
    occurred_at = Column(DateTime, nullable=False, index=True)
    source = Column(String, nullable=False)  # "device" | "mist"
    kind = Column(String, nullable=False)    # e.g. "wifi_lost", "mqtt_lost", "roam", or Mist's event type
    detail = Column(String, nullable=True)   # human-readable reason
    count = Column(Integer, nullable=False, default=1)  # identical device entries merged
    bssid = Column(String, nullable=True)    # device: the AP involved (lowercase hex); mist: AP mac
    rssi = Column(Integer, nullable=True)


class AuditLogEntry(Base):
    """Log admin GUI/API actions (actor, action, target) separately from physical
    AccessEvent/ControllerEvent.
    Logs immediately upon acceptance, even if controllers are offline (e.g.,
    lockdown_location).
    target_label is a point-in-time snapshot; renames or deletions of the
    target do not retroactively change this row.
    """

    __tablename__ = "audit_log_entries"

    id = Column(Integer, primary_key=True)
    actor = Column(String, nullable=False)
    action = Column(String, nullable=False)  # e.g. "create_cardholder", "delete_door", "lockdown_start"
    target_type = Column(String, nullable=True)  # e.g. "cardholder", "door", "credential", "group", "location"
    target_id = Column(String, nullable=True)  # stringified - a location has no numeric id
    target_label = Column(String, nullable=True)  # human-readable snapshot at the time
    detail = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False, index=True)


class SsoSettings(Base):
    """Single sign-on for the web GUI (routers/sso.py): one OpenID Connect
    provider, singleton row id 1. A sign-in is accepted only when the
    provider's verified email matches an active GuiAccount.email - SSO never
    creates accounts. Password sign-in keeps working alongside it."""

    __tablename__ = "sso_settings"

    id = Column(Integer, primary_key=True)
    enabled = Column(Boolean, nullable=False, default=False)
    button_label = Column(String, nullable=True)
    issuer_url = Column(String, nullable=True)
    client_id = Column(String, nullable=True)
    client_secret = Column(String, nullable=True)  # plaintext, never returned (same model as SmtpSettings.password)
    # Only accept emails at this domain (and, for Google, this Workspace
    # "hd" claim). Blank = any domain.
    allowed_domain = Column(String, nullable=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=True)


class SmtpSettings(Base):
    """Singleton row (id is always 1) for email notifications - see
    notifications.py. Plaintext password, same accepted threat model as
    the other stored integration secrets (FirmwareSettings.wifi_password,
    WaveServer.password): pilot on a trusted LAN, admin-gated GUI. The
    password is never sent back to the browser, only whether one is set."""

    __tablename__ = "smtp_settings"

    id = Column(Integer, primary_key=True)
    enabled = Column(Boolean, nullable=False, default=False)
    host = Column(String, nullable=True)
    port = Column(Integer, nullable=False, default=25)
    # "none" (plain, e.g. an internal relay), "starttls", or "ssl" (implicit TLS)
    security = Column(String, nullable=False, default="none")
    username = Column(String, nullable=True)
    password = Column(String, nullable=True)
    # Only matters for starttls/ssl; an internal server with a self-signed
    # certificate needs this off.
    verify_tls = Column(Boolean, nullable=False, default=True)
    from_address = Column(String, nullable=True)
    # A door must stay offline this long before anyone is emailed - a
    # WiFi blip shouldn't page anybody.
    offline_grace_minutes = Column(Integer, nullable=False, default=10)
    # The browser URL for this deployment's own web GUI (e.g.
    # https://door.example.org) - appended as a link to every outgoing
    # notification email so a recipient can jump straight to the GUI. Not
    # auto-detected: the backend has no reliable way to know what URL a
    # browser actually reaches it at (could be behind any reverse proxy),
    # so an admin sets it here once. Left unset, emails just omit the link.
    gui_url = Column(String, nullable=True)
    updated_at = Column(DateTime, nullable=True)
