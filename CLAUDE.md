# CLAUDE.md

Self-hosted door access control for a school district: FastAPI + Postgres backend, Mosquitto, ESP32
controllers (card reader + relay), and one static HTML page as the GUI.

**Real doors depend on it.** There is one deployment, the work host. Nothing else runs this code.

## Documentation

This file is the short version, loaded into every session. Read the topic file before working in an area:

| File | Topic |
|---|---|
| [docs/access-model.md](docs/access-model.md) | who can open a door: tags, groups, schedules, credentials, PINs, hold-open, lockdown |
| [docs/provisioning.md](docs/provisioning.md) | people from the RapidIdentity feed, the Updates tab |
| [docs/controllers-firmware.md](docs/controllers-firmware.md) | firmware tasks, claiming, Wi-Fi, online state, builds, updates, MQTT topics |
| [docs/hardware-and-pins.md](docs/hardware-and-pins.md) | board, pins, Wiegand and OSDP readers |
| [docs/security-and-tls.md](docs/security-and-tls.md) | CA, MQTT logins, keys and rotation, GUI roles, single sign-on |
| [docs/operations.md](docs/operations.md) | deploying, database changes, backup and restore, HTTPS proxy, troubleshooting |
| [docs/integrations.md](docs/integrations.md) | Home Assistant, Mist, WAVE cameras, email |
| [docs/open-items.md](docs/open-items.md) | problems found in the last audit that still need a decision or a fix |
| [docs/decisions.md](docs/decisions.md) | accepted risks, deliberate choices, what is untested. **Read before an audit.** |

Keeping them useful:

- Describe how the system works **now**. Edit the existing text; don't add dated entries. History is in git.
- Give the reason for anything surprising, in a sentence or two.
- Name functions and files, not line numbers.
- Keep this file under 300 lines. Detail goes in `docs/`.
- No names of staff or students, no secrets, no Net2 data anywhere in the repo.

## Commands

```bash
ruff check .                                   # lint only, no formatter
cd backend && python -m pytest                 # in-memory SQLite
cd pki && python -m pytest
cd firmware-builder && python -m pytest
g++ -std=c++17 -Ifirmware/src firmware/test_native/tx_auto_test.cpp -o /tmp/t && /tmp/t
g++ -std=c++17 -Ifirmware/src firmware/test_native/link_trouble_test.cpp -o /tmp/t && /tmp/t
g++ -std=c++17 -Ifirmware/src firmware/test_native/osdp_test.cpp -o /tmp/t && /tmp/t
# saved_list_test.cpp also needs ArduinoJson: add -Ifirmware/.pio/libdeps/esp32dev/ArduinoJson/src
```

Python test tools: `pip install -r backend/requirements-dev.txt`. The PKI tests also need
`pki/requirements.txt`. The GUI has no automated tests; check it in a browser. The rest of the firmware can
only be checked by compiling it and trying it on a board.

## Deploying

Details and the per-folder table: [docs/operations.md](docs/operations.md).

1. Copy the changed files with rsync to `/opt/stacks/dooraccesscontrol` on the host. The host does not use git.
   Never use `--delete`; never overwrite `data/`, `backups/` or `.env`.
2. If an existing table changed: `pg_dump` first, then run the `ALTER TABLE` by hand, then start the new
   backend. There is no migration tool; `create_all` only adds missing tables.
3. `docker compose up -d --build <service>` for what changed. `webgui/index.html` needs nothing; `webgui/nginx.conf`
   needs `docker compose restart webgui`.
4. Check `/health`, the backend log, and that controllers are online.

- **Restarting the backend signs every GUI user out.**
- **Copy `firmware/` to the host before building firmware.** The build compiles the host's files, not git, and an
  old tree still produces a new version number.
- Firmware: build → offer to one or two test controllers → release to the fleet.

## Architecture

```
browser ── HTTPS proxy ── webgui (nginx) ──┐
                                           ├── backend ── db
controller ── gateway :8443 (REST, TLS) ───┘    │  └── firmware-builder
controller, Home Assistant ── mosquitto :8883 ──┘
pki: issues the certificate used by gateway and mosquitto     backup: weekly archive
```

| Path | What |
|---|---|
| `backend/app/main.py` | startup, background loops, routers |
| `backend/app/services.py` | `compute_allowlist()`, publishing, hold/lockdown expiry, memory watch, Mist sync, feed check |
| `backend/app/tag_access.py` | which people's tags match which doors |
| `backend/app/auth.py` | GUI sessions and the role checks |
| `backend/app/mqtt_client.py`, `mqtt_auth.py` | MQTT publish/subscribe; broker logins and ACLs |
| `backend/app/link_state.py`, `link_diag.py` | is a controller really online; Controller log and crash reports |
| `backend/app/notifications.py` | email |
| `backend/app/models.py`, `schemas.py` | tables; request and response shapes |
| `backend/app/routers/admin.py` | people, doors, groups, tags, controllers, events |
| `backend/app/routers/controller.py`, `provision.py` | what controllers call |
| `backend/app/routers/cardholder_provisioning.py` | the people feed |
| `backend/app/routers/firmware.py` | build, release, key rotation, USB download |
| `backend/app/routers/gui_auth.py`, `sso.py` | logins |
| `backend/app/routers/{wave,mist,mqtt_integrations,pki,notifications}.py` | Settings pages |
| `firmware/src/main.cpp` | controller firmware; readers in `card_reader.h`, `wiegand.h`, `osdp*.h`; Wi-Fi power in `tx_auto.h` |
| `firmware-builder/app/main.py` | compiles and signs firmware |
| `pki/pki_service.py` | the private CA |
| `webgui/index.html` | the whole GUI: vanilla JS, no build step |
| `gateway/`, `mosquitto/`, `backup/` | small containers, each with an `entrypoint.sh` |
| `hardware/`, `tools/` | board and enclosure files; helper scripts |

How it fits together:

- The server computes each door's card list. Controllers cache it in flash and decide locally, so **an outage
  never blocks a valid badge**. Keep it that way.
- REST carries data (lists, events, updates). MQTT carries state, commands and a "list changed" signal.
- All controllers run one image. The door, reader type and keys are assigned when the controller is claimed.
- The GUI is a client of the admin API; there is no GUI-only logic on the server.

## Rules that span files

**Access**
- The credential format `facility-card` (or a bare card number, which matches any facility code not on file as its own card) is shared by the
  database, firmware and GUI. PINs use it too, with facility code 99.
- `services.compute_allowlist()` is the only place that decides access.
- Any change that can affect a door's list must publish **after the commit**: `publish_all_doors()`,
  or `publish_door_allowlist()` when only that door changed. Nothing does this for you.
- Door tags decide access (`tag_access.py`). Groups only limit times: a person's groups, and a job's own
  time group for the doors that job gives (`JobCodeTimeGroup`).
- Lockdown overrides everything and fails secure, except emergency services credentials
  (`services.compute_lockdown_override()`).
- People not managed by the feed (`Cardholder.managed_by_feed` false) need a type; contractors
  need an end date. The feed never changes them, and job tags don't apply to them.

**API**
- Roles are enforced on the server by the dependency on each endpoint. `require_reader` and `require_viewer` are for
  reads only.
- Compare secrets with `auth.secret_equals()`; `secrets.compare_digest()` raises on non-ASCII text.
- Times are naive UTC. Use `clock.utcnow()`. Schedules and expiry dates use `AppSettings.timezone`.
- The database session doesn't autoflush. A row added in a loop isn't visible to a query until `flush()`.
- MQTT, email, Mist and WAVE are best effort. A failure is logged and must not fail the request.
- Record admin actions with `services.record_audit_log()`.

**MQTT**
- A new topic needs a line in `mqtt_auth.py`. Without it the broker drops messages silently.
- Commands match an exact payload and ignore everything else.

**Firmware**
- Only the network task touches the network; only the door task touches the relay. Cross over with flags,
  `mqttPublishAsync()` and the two mutexes.
- Anything that can block for more than a few seconds must call `feedWatchdog()`.
- Check a new pin against [docs/hardware-and-pins.md](docs/hardware-and-pins.md).

**GUI**
- Each list is drawn twice, as a table and as cards for narrow screens. Change both. Use `liveEl()` for inputs that
  exist in both.
- Escape server text with `escapeHtml()`.
- Monitors are locked down by default in `lockMonitorUi()`. Add a new read-only action to `MONITOR_KEEP_CLICK`.

## Don't

Each of these has gone wrong before.

- **Don't test writes on live controllers or doors.** Use a throwaway record or a bench board.
- **Don't re-claim a running controller.** It issues a new API key that the controller can't receive.
- **Don't change how firmware signatures are checked and made in the same build.** The check runs in the firmware
  already installed. Release a build that accepts both first.
- **Don't regenerate the CA or the signing key.** Every controller would need a USB reflash. Restore from backup.
- **Don't change `ADMIN_API_KEY` without setting `MQTT_DEVICE_SECRET` to its old value.** MQTT passwords derive
  from it.
- **Don't publish empty retained messages to live command topics.** Old firmware took one as an unlock and a restart.
- **Don't put card lists or anything over 2 KB in an MQTT message.** The controller drops it silently.
- **Don't give SNTP host names.** A Wi-Fi rejoin can crash the board. Resolve first, as `startNtp()` does.
- **Don't call `digitalWrite()` before `pinMode()`** on Arduino core 3.x; it does nothing. The relay uses
  `gpio_set_level()`.
- **Don't put code in `setup()` before `checkForRollback()`.** A hang there can't recover without USB.
- **Don't drop the DNS-name copies of IP addresses from the server certificate.** The ESP32 ignores IP entries.
- **Don't trust a "granted" SUBSCRIBE when testing MQTT permissions.** Check what is delivered.
- **Don't trust Mist's per-client signal alone.** Confirm with a packet capture.
- **Don't call the people feed without `sinceTime`.** It moves the feed's own cursor.
- **Don't trust a pinout from another board.**
- **Don't serve firmware images without a login.** They contain the Wi-Fi password and provisioning key.
- **Don't stop Docker containers by image or pattern.** Use exact names.
