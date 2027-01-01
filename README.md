# DoorKey

Self-hosted school door access control system: a FastAPI + Postgres backend, a
Mosquitto MQTT broker, ESP32-based door controllers (Wiegand card reader +
dry-contact relay, optional door-position sensor), and a static web GUI.
Card matching happens entirely on the controller against a locally cached
allow-list, so a network or backend outage never blocks a valid badge —
only allow-list updates and event reporting are delayed until it's back.

**Built for one school district, not a hardened commercial product.** Read "Operational
notes" near the bottom before relying on it for a door that matters.

How it works in detail: [`docs/`](docs/). `CLAUDE.md` is the short guide for working on the code.

## Quick start

```bash
cp .env.example .env
# fill in the five required values:
#   POSTGRES_PASSWORD, ADMIN_API_KEY, PROVISION_KEY, MQTT_USERNAME, MQTT_PASSWORD
docker compose up -d --build
curl http://localhost:8000/health
```

That's the whole setup. On first start the stack creates **its own
certificate authority** (the `pki` service) and generates every broker
login itself — there's no certificate, CA, or password file to create by
hand, now or later. See "Security model" below.

The optional `.env` variables (ports, extra certificate names, backup schedule) are listed,
commented out, in `.env.example`.

## First login

Put an HTTPS reverse proxy in front of the `webgui` container (it publishes no port, and the
GUI doesn't work over plain HTTP) and open its address. The first visit shows a one-time setup
screen: paste in `ADMIN_API_KEY` from `.env` and pick a password for the `admin` account.

Add more accounts under Settings → Users & Sign-In. The roles are **admin**, **approver**
(reviews people on the Updates tab) and **monitor** (view only). With email set up, a new person
gets a link to choose their own password. Single sign-on through an OpenID Connect provider such
as Google can be turned on there too.

## Bringing up a controller

1. **Settings → Firmware**: fill in the Wi-Fi name and password and the address controllers
   use to reach this server, then click **Save & build firmware**. Nothing needs to be installed
   locally. The first build takes a few minutes.
2. **Install firmware** on the same page flashes the board over USB from Chrome or Edge.
3. The board restarts, joins Wi-Fi and appears under **Controllers → Unclaimed devices** within
   seconds. Pick its door and click **Claim**.

To move a controller to another door, hold its BOOT button for 3 seconds **while it is running**.
It becomes unclaimed again, with no reflash. (Holding BOOT at power-up puts the ESP32 in download
mode instead.)

A USB reflash erases the board's claim, but the server still lists it as claimed. Click
**Re-claim** on its row. Never do that to a controller that is running normally: it gets a new key
the controller has no way to receive.

## Using the GUI

- **Doors**: add doors (name and location), give them door tags, unlock, hold open, lock down a
  location, turn on a door-position sensor, assign a camera.
- **Controllers**: claim new boards, see connection state and health, the Controller log, restart.
- **Groups**: time limits. A person in a group can badge in only during its schedule; a person in
  no group has no time limit.
- **Cardholders**: people, their badges and PINs, optional expiry dates, lost badges, personal
  door tags.
- **Updates**: review people from the HR feed (RapidIdentity Connect) before they get access.
- **Events**: swipes, denials, controllers going offline, updates, lockdowns and propped doors,
  linked to camera footage where WAVE is set up.
- **Audit Log**: who changed what.
- **Settings**: everything else.

**Who opens what is decided by door tags.** A door carries tags such as "Staff" or "Custodian". A
person gets tags from their job code at the buildings they work in, plus any given to them
personally. See [`docs/access-model.md`](docs/access-model.md).

Changes reach the controllers within seconds. The GUI uses the same REST API
(`backend/app/routers`) you can script against.

## Key features

- **Offline-first**: a change is signalled at once over MQTT, with a poll every 20 minutes as the
  fallback. Swipes queue on the controller until the network is back.
- **Remote unlock / hold-open / mass lockdown**, from the GUI or Home
  Assistant.
- **Door-propped alerting** — with a physical door-position sensor wired
  in and enabled per-door, an admin-configurable alert fires (event log +
  email) if a door stays open past a threshold.
- **Home Assistant integration** — each controller publishes MQTT
  auto-discovery, so it shows up in HA automatically (unlock button, hold
  switch/lock, connectivity sensor, last-access sensor) once HA's MQTT
  integration points at this stack's broker.
- **Email notifications** — per-GUI-account opt-in for controller
  events, blocked badges, group activity, lockdowns, and certificate
  problems.
- **Signed, verified OTA updates** with automatic self-rollback if a new
  build doesn't come up healthy.
- **Per-controller MQTT credentials**, confined by broker ACL to that
  controller's own door topics.

## Hardware

The controller firmware targets an ESP32-WROOM dual-relay board sold as
an "ESP32 Relay Module 2CH 30A" — the exact unit this was bench-verified
against:
[ESP32-WROOM relay board, Amazon](https://www.amazon.com/gp/product/B0H7NXTRLT/ref=ox_sc_act_title_1?smid=A8PUMCEAFUV05&psc=1).
Onboard dual relay with COM/NO/NC screw terminals, 7–28V DC input, two
breakout headers (JP1/JP2) exposing the ESP32's GPIOs.
Photos of the real board (front, back with the pin labels) and the
seller's dimensioned drawing are in [`hardware/board/`](hardware/board/README.md).

**Boards sold under a near-identical name are not guaranteed to match this pinout.** A 10A-rated
look-alike has different wiring. Check a board you haven't used before:
[`docs/hardware-and-pins.md`](docs/hardware-and-pins.md).

| Signal | GPIO | Admin-configurable? | Notes |
|---|---|---|---|
| Relay 1 (drives the door) | **G12** (JP1) | Settings → Firmware | Boot-strapping pin (selects flash voltage at reset) — wired that way on the board. |
| Relay 2 | G13 (JP1) | — | Present on the board, unused — firmware drives one relay/reader per controller today. |
| Wiegand D0 | **G26** (JP1) | Settings → Firmware | |
| Wiegand D1 | **G27** (JP1) | Settings → Firmware | |
| Onboard status LED | G5 (JP2) | — (compile-time only) | Breathes blue while the controller has WiFi + MQTT up; dark otherwise. |
| Reader LED green / red | G32 / G33 (JP1) | — (compile-time only) | Not yet hardware-confirmed on a real unit. |
| Door-position sensor | G25 (JP1) | — (compile-time only) | Not yet hardware-confirmed on a real unit. |

JP1 and JP2 are each 2 rows × 6 pads, labelled only on the back of the board. Settings → Firmware → "Pin diagram" shows both as seen from the front.

`RELAY_ACTIVE_HIGH` (Settings → Firmware) is likewise still
unconfirmed against a real door strike/maglock — a granted swipe audibly
clicks the relay, but which electrical state corresponds to physically
unlocked hasn't been verified yet. Confirm this **before** wiring to a
real door: get it backwards and the door could default unlocked instead
of locked.

## Wiring

- **Wiegand reader D0/D1** → the controller's configured Wiegand pins,
  reader GND common with the controller's GND.
- **Relay/SSR output** → the Altronix (or similar) power supply's
  trigger input (dry contact) — the lock itself stays wired to the power
  supply, not the controller.
- **Optional door-position sensor** → a normally-closed contact to GND on
  the configured sensor pin (internal pull-up; unwired reads permanently
  "open," so only enable the feature per-door once a sensor is actually
  wired).
- **Controller power**: feed it from the same power supply's low-voltage
  output where practical, rather than a separate wall-wart.

## Backups

The `backup` service writes one archive a week to `./backups/` and keeps the newest four. Each
holds the database, the private CA, the firmware signing key and `.env`, so treat it as a secret.

**The archives stay on this host.** Copy them somewhere else, or a dead disk takes everything.
Restore steps: [`docs/operations.md`](docs/operations.md#restoring).

## Security model

- **This stack is its own certificate authority.** The `pki` service
  creates a private root CA on first start and a server certificate
  signed by it, covering whatever hostname you set under Settings →
  Firmware plus any extra names/IPs under Settings → System & Security.
  Controllers trust only that CA (baked into every firmware build) and
  validate the MQTT broker (8883) and device gateway (8443) against it.
  Renews itself automatically; Settings → System & Security shows current state.
- **One MQTT login per controller**, fetched over TLS after claim and
  never baked into firmware. The broker's ACL confines each login to its
  own door's topics; deleting a controller revokes it within seconds.
- **OTA images are signed**, not just hashed — `firmware-builder` holds
  its own signing key (never mounted into the backend), so a backend
  compromised after a build can't get a swapped image accepted.
- **Provisioning key is rotatable** (Settings → Firmware) — good
  practice after any controller is lost, stolen, or physically
  compromised. Takes effect on the next build; doesn't affect
  already-claimed controllers.
- **Back up `data/pki/` and `data/firmware-signing/`.** Losing either means reflashing every
  controller by USB.

## Operational notes

- Not a finished commercial product — no independent security audit,
  pilot-scale by design. Put controllers on their own isolated
  VLAN/SSID; a flashed device's WiFi and provisioning-key secrets are
  recoverable from it by anyone with physical access (the MQTT login is
  not, since it's fetched at runtime, not baked in). Deploying
  controllers inside locked enclosures closes off that physical-access
  path in practice; ESP32 flash encryption would close it at the
  firmware level too, but isn't implemented yet.
- The web GUI has no TLS of its own. Put it behind an HTTPS reverse proxy.
- If any door in scope relies on this for fire egress, confirm it also
  has independent mechanical free-egress hardware (e.g. panic bars) —
  this system should never be the only thing standing between someone
  and getting out.
- There is no migration framework. A change to an existing table needs a hand-run `ALTER TABLE`.
  Back up first.
