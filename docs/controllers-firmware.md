# Controllers and firmware

Code: `firmware/src/main.cpp` (nearly everything), `tx_auto.h` (Wi-Fi power decisions),
`card_reader.h`, `wiegand.h`, `osdp*.h`. Server side: `backend/app/routers/controller.py`,
`provision.py`, `firmware.py`, `backend/app/link_state.py`, `link_diag.py`.

Every controller runs the same image. Wi-Fi, server address, pins and the provisioning
key are compiled in. Which door it is, its reader type and its keys arrive when it is
claimed.

## Two tasks

| Task | Runs | Never does |
|---|---|---|
| Door task, `loop()` | reader, keypad, decision, relay, LEDs, door sensor, BOOT button | touch the network |
| Network task, `netTask()` | Wi-Fi, MQTT, REST, heartbeat, roaming, updates | drive the relay |

This keeps a slow TLS handshake from delaying a badge or the end of an unlock.

- **Only the network task may use `mqttClient`, `httpsClient` or `mqttWifiClient`.** The
  door task publishes with `mqttPublishAsync()`.
- MQTT commands only set a flag in `mqttCallback()`. `serviceRemoteRequests()` acts on
  unlock, hold and lockdown from the door task; `netLoopOnce()` acts on restart and poll.
  Don't do slow work inside the callback.
- `allowlistMutex` guards the list in RAM; `queueMutex` guards the event queue file.
- Both tasks are watched by a 90-second watchdog. Any loop that can block for more than a
  few seconds must call `feedWatchdog()`.
- The unlock pulse ends on a hardware timer, so it ends even if the door task is busy.

## Claiming

1. An unclaimed board posts to `/api/provision/announce` every 5 seconds with the shared
   provisioning key and its MAC. It appears under Unclaimed devices.
2. An admin picks door, reader type and relay count, and clicks Claim.
3. The next announce returns the door slug, reader type and a new per-device API key. The
   board saves them in NVS and fetches its own MQTT login.

- **Claiming always issues a new API key.** A running controller has no way to receive it
  and loses contact with the server. Re-claim only a board that is announcing: after a USB
  reflash, or after holding BOOT for 3 seconds while it runs.
- A USB reflash erases NVS, so the board forgets its claim, but the server still lists it
  as claimed. Use **Re-claim** on its row.
- After 3 rejected polls (401) a controller keeps serving its cached list and announces
  once a minute, so a re-claim then reaches it.
- `Controller.claim_secret` is created at first contact and must be repeated before the API
  key is handed out. It stops someone with the provisioning key and a MAC address from
  collecting another board's key. If the reply carrying the secret was lost, the board looks
  claimed but never comes online. That clears itself after 2 minutes, or use **reset
  handshake** on its row. The key itself is sent again until the board first uses it.
- At most 50 controllers can be unclaimed (`MAX_UNCLAIMED`); further new ones are refused.
- The relay count can be 1, 2 or 4, but the firmware drives only relay 0.

## Swipes and events

- `isCardAllowed()` searches the list held in RAM, loaded from `/allowlist.json` at boot,
  before Wi-Fi is started. During a lockdown `handleCredentialRead()` searches only
  `lockdown_override` (emergency services) and reports a granted entry as `lockdown_override`.
- A new list is checked, written to a temporary file and renamed into place. A bad reply or
  a power cut leaves the old list. An unchanged list isn't written again (`saved_list.h`).
- Each event goes to a flash queue first (256 KB; new events are dropped when it is full),
  then is uploaded in batches of 50. The server ignores an event it already has
  (`door_id` + `device_event_id`).
- 401, 404, 408, 429 and 5xx are retried. On any other 4xx the batch is retried one event
  at a time and only the rejected event is dropped.
- With no clock, an event is sent with time 0 and the server stores its arrival time.

### Unreadable cards

| Event detail | Meaning |
|---|---|
| `reader_wires_swapped` | D0 and D1 are swapped. Every bit is inverted; the event shows the real card number. Access is still denied: fix the wiring. |
| `reader_bad_read` | 8 or more bits that aren't a valid 26-bit card |
| `reader_noise_d0`, `reader_noise_d1` | only one data wire pulsed. Electrical noise, not a card. No email. |

At most one is reported per 2 seconds and 30 per hour.

## Time

- The board has no clock of its own. If NTP doesn't answer, the clock is raised to the
  firmware's build time so TLS certificates still validate.
- **Give SNTP IP addresses, never host names** (`startNtp()`, not `configTime()`). With
  names, a Wi-Fi rejoin during an SNTP lookup crashes the board inside Arduino's own DNS
  code. `startNtp()` resolves the names itself and repeats every 12 hours.
- The toolchain must keep a 64-bit `time_t` (Arduino core 3.x). Core 2.x stops working in
  January 2038. Use `int64_t` for times; `long` is still 32 bits.

## Wi-Fi

- The board scans all channels and joins the strongest AP. Modem sleep is off.
- It looks for a better AP when its signal has been -72 dBm or weaker for 3 minutes, or
  after 3 separate connection failures in 20 minutes (a strong signal can still be a bad link). After
  a move caused by failures it avoids the old AP for 2 hours.
- Failures within a minute of each other count as one (`link_trouble.h`). The district's APs disconnect every
  board about once a day; counted per symptom, that alone moved boards to weaker APs.
- After 2 minutes without Wi-Fi a claimed board restarts its radio (`restartWifiRadio()`), again every 3 minutes,
  and joins any AP. The driver can get stuck so that reconnecting never works.
- 10 minutes without Wi-Fi restarts the board, claimed or not. Badges keep working before and after.
- The host name is `<door slug>-<last 6 of the MAC>`, set at boot. A newly claimed board uses
  it from its next restart.

### Transmit power

Set per controller on the Controllers tab (`PUT /api/admin/controllers/{id}/wifi-tx-power`):
`auto` (default), `max`, or a fixed level. It arrives with the next poll, with no rebuild.

`auto` (`tx_auto.h`):

- Starts at 15 dBm. More power is not always better: boards in the field dropped more often
  at maximum.
- Goes down one step after 10 steady minutes if the board's own signal has room. A drop within
  15 minutes undoes the step and blocks it for 6 hours.
- Goes up to 17 dBm after 3 broker drops in 20 minutes, or at -75 dBm or weaker.
- Goes to maximum only after 5 minutes without reaching the server.
- Mist's reading can hold back or undo a step down. It never raises power above 15 dBm,
  because that reading isn't reliable.

A fixed level also goes to maximum after 5 minutes without Wi-Fi or 45 minutes without a
successful poll, so a level that is too low can't strand a board.

The default is in two places that must match: `TX_DEFAULT_MODE` in `main.cpp` and
`Controller.wifi_tx_power_setting`. A test checks it. Firmware older than 2026-12-18 treats
`auto` as "start at maximum"; give such a board `15`.

## Is it online?

A broker login doesn't prove the link works, so `link_state.compute()` also wants a REST
request or heartbeat since the last connect. The heartbeat is sent every 60 seconds.

- The badge on the Doors and Controllers tabs is the live state: online, pending, unstable,
  offline, or unknown (the backend itself has no broker connection).
- The Events tab and email use a slower record (`link_state.step()`): **offline** after 10
  minutes unreachable (Settings → Email), then **online** when it returns;
  **unstable** for 3 short drops within an hour, then **stable** after a clean hour. Only
  offline and online are emailed.
- Every single drop is in the **Controller log** (`GET
  /api/admin/controllers/{id}/link-diagnostics`): the board's own Wi-Fi and broker failures
  with reasons, its hourly AP scan, Mist's events, and crashes. Kept for 14 days. The board
  holds up to 32 unsent entries in RAM and loses them on a restart.

### Health

Every REST request and heartbeat carries free memory, uptime, signal and so on. Watch
**largest free block**, not free memory: TLS needs one large contiguous buffer, and the GUI
warns below 20 KB. `services.heap_watch_loop()` restarts a controller that stays
under 12 KB for 30 minutes, at most every 6 hours.

### Crashes

The ESP32 saves a core dump to its `coredump` partition. The next boot sends a summary on
`doors/<slug>/diag` and erases it. firmware-builder keeps the symbols of the last 25 builds
(`firmware/.pio/elf-archive/`), so the Controller log shows function names.

## Door sensor

`DOOR_SENSOR_PIN` (G25) is read on every board. With nothing wired it reads open forever, so
the server ignores it until **Sensor** is ticked for that door. A door open longer than the
propped limit (Settings → Doors & Schedules) reports `propped` once. A hold-open doesn't count.
Ordinary opening and closing isn't logged.

## Building and releasing

1. Copy changed files to the server first. **The build compiles the host's
   `firmware/src/`, not git.** A build without your change still gets a new version number.
2. Settings → Firmware → **Save & build firmware**. Pins and Wi-Fi come from the
   `FirmwareSettings` database row, not from `config.h.example` or the defaults in code.
3. The result is a candidate; no controller gets it yet. Use **Offer test build** on one or
   two controllers and watch them come up.
4. **Release to fleet**. Controllers on the test channel return to release. Others update at
   their next poll, or at once with "Reboot controllers now".

- There is no manual build. The image needs this stack's CA and a signature that only
  firmware-builder can make.
- Each build has its own file, `firmware-<version>.bin` (those offered and the newest three are kept), so a new
  build can't change a released image.
- Install firmware (USB) flashes the most recent build, released or not.
- The partition table and the bootloader change only by USB. A USB install also erases the
  board's claim (see Claiming).

## Over-the-air updates

- The offer comes only with the REST poll. A version lower than the running one is refused.
- The image's SHA-256 and signature are checked before it is accepted. The signature covers
  `version + SHA-256`, so an old image can't be offered under a new version number.
- A stalled download continues with a `Range` request, up to 12 times. After 3 failed
  attempts the board waits 6 hours.
- A bad hash or signature blacklists that version on the board. Other failures don't.

**Never change how a signature is checked and how it is made in the same build.** The check is
done by the firmware already on the board. First ship a build that accepts both forms, confirm
the whole fleet runs it, then change the signing. Doing both at once stopped every update in
the fleet.

### Rolling back

A new build must prove itself within 5 minutes by an MQTT connect or a successful poll
(`confirmOtaHealthy()`). After 3 minutes without proof it tries maximum Wi-Fi power. At 5 it returns
to the last good partition. It also rolls back after 3 restarts without proof (`checkForRollback()`),
and the bootloader has its own rollback as a second layer.

The first time, the build is offered again at the next good poll, because an outage looks the same as a
bad build. The second time, the version is blacklisted and reported (`noteUnhealthyBuild()`).

**Not covered:** a hang in `setup()` before `checkForRollback()` runs. That needs a USB
reflash, so keep new code out of that stretch.

## MQTT topics

All are under `doors/<slug>/`.

| Topic | From | Retained | Payload |
|---|---|---|---|
| `allowlist` | backend | yes | "list changed" trigger |
| `unlock/set` (QoS 0) | backend, HA | no | `PRESS` |
| `hold/set` | backend, HA | yes from the backend | `ON` / `OFF` |
| `lockdown/set` | backend | yes | `ON` / `OFF` |
| `restart/set` (QoS 0) | backend | no | `RESTART` |
| `status` | controller, last will | yes | `online` / `offline` |
| `hold/state`, `lockdown/state` | controller | yes | `ON` / `OFF` |
| `position/state` | controller | yes | `open` / `closed` / `propped` |
| `last_event` | controller | yes | JSON, card number hidden |
| `heartbeat`, `diag` | controller | no | JSON |

- Each board's MQTT client ID ends in its MAC, so two boards set to one door don't disconnect each other. A board
  that sees `offline` on its own `status` (the last will of a board it replaced) publishes `online` again.
- Commands must match exactly; anything else is ignored. A topic must never do something
  when it receives an empty or unknown message.
- **Never publish empty retained messages to clean up the command topics.** Subscribers
  receive them live, and older firmware took one as a command, unlocking a door and
  restarting.
- Unlock and restart are sent with QoS 0. With QoS 1 a command sent while the broker is down is kept and
  delivered on reconnect, opening the door long after the click. The GUI reports an error instead.
- Retained topics carry current state, so a reconnecting board or Home Assistant is right at
  once.
- A clean disconnect doesn't send the last will, so the firmware publishes `offline` itself
  before an update or restart.
- The client drops messages over 2048 bytes without an error.

## Arduino core 3.x surprises

- `digitalWrite()` before `pinMode()` does nothing. The relay's safe level is set with
  `gpio_set_level()` so it doesn't click at boot.
- `WiFi.macAddress()` returns zeros early in `setup()`. Use `esp_read_mac()`.
- Arduino marks a new image valid before `setup()` unless `verifyRollbackLater()` returns
  true. Keep that override.
- Set the Wi-Fi country before the transmit power; setting the country resets the power.
- "Compiles" doesn't mean "behaves the same". Check changes on a real board.
- The platform version is pinned in both `firmware/platformio.ini` and
  `firmware-builder/Dockerfile`. Change them together.
