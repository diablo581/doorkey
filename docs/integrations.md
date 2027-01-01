# Integrations

All of these are optional, and none can stop a door from working.

## Home Assistant (MQTT)

Each controller publishes Home Assistant discovery itself (`publishHaDiscovery()` in
`firmware/src/main.cpp`). The backend isn't involved. Entities per door: unlock button,
status, last access, hold-open as both a switch and a lock, and a read-only lockdown
sensor.

To connect it:

1. Settings → Home Assistant & MQTT → **Generate login** (`POST /api/admin/mqtt-integrations`).
   The password is shown once. Rotate to get a new one.
2. Settings → System & Security → Download CA certificate.
3. Point Home Assistant's MQTT integration at this stack's broker, port 8883, with that
   login and CA. A different broker (such as Home Assistant's own add-on) never sees
   these topics.

| Permission | May do |
|---|---|
| Read-only | read every door's status, hold, lockdown, position and last event |
| Control | also publish `unlock/set` and `hold/set` |

No integration login can start or end a lockdown, restart a controller, or read the
allow-list topic. Lockdown is per location and belongs to the backend; a per-door switch in
Home Assistant would bypass that. `last_event` hides the card number.

To add an entity, add a block in `publishHaDiscovery()` **and** its discovery topic to the
controller's write list in `backend/app/mqtt_auth.py`, or the broker drops it silently.

## Mist (Wi-Fi)

Read-only. Settings → Wi-Fi takes an org ID and API key. Code:
`backend/app/routers/mist.py`, `services._mist_sync_tick()`, every 5 minutes. It fills in:

- which AP each controller is on and when Mist last saw it;
- how strongly the AP hears the controller (`Controller.mist_rssi_dbm`);
- Mist's own connection events, shown in the Controller log;
- AP names for the radio addresses the controllers report.

Things to know:

- **Don't trust Mist's per-client signal on its own.** Packet captures showed it 20–30 dB
  too low for two boards, and right for a third. Confirm with a capture on the
  controller's MAC, read with `tshark`.
- `MIST_API_BASE` is fixed to the Global 01 region. A wrong region looks like a 401 or 404
  with good credentials.
- The bulk client search returns at most 1000 clients, so a claimed controller it misses is
  looked up by its own MAC.
- Mist writes MACs in lower case with no separators. `normalize_mac()` handles it.

## Cameras (Wisenet WAVE)

Settings → Cameras, then pick a camera per door on the Doors tab. Code:
`backend/app/routers/wave.py`. No footage is stored here. It is used for two things:

- **Links.** Each event on the Events tab, and each denied-badge, group and lost-badge
  email, links to that camera at that moment in WaveSync. The link needs the server's
  cloud id, which is saved the first time **Test Connection** succeeds. A server not
  connected to WaveSync gets no links.
- **Bookmarks.** A denied swipe creates a 15-second "Access denied" bookmark on that
  door's camera, starting 5 seconds before the swipe. Wire noise doesn't.

Notes:

- The API used is REST v3 (WAVE 6.0 or later).
- One connection normally sees every camera in a merged WAVE system. Add a second server
  only for a separate system.
- Use a local or LDAP account if you can. A WaveSync cloud account can't log in to the
  server directly, so `_login_cloud()` gets its token from sync.wavevms.com instead.
- The camera list includes every device WAVE reports, not only ones it calls cameras.

## Email

Settings → Email holds the SMTP server; each GUI account picks its own
notifications under Users & Sign-In. Code: `backend/app/notifications.py`.

| Checkbox | Sent for |
|---|---|
| Controllers | recorded offline / back online, firmware updated or failed, automatic restart |
| Blocked entry | every denied badge, except wire noise |
| Badge scans by marked groups | granted or denied swipes by members of a group with "Notification for Badge Scans" |
| Lockdown | start and end |
| Security certificate | certificate trouble |
| Door propped open | propped, and closed again |
| Provisioning feed | see [provisioning.md](provisioning.md) |
| Lost badge/PIN used | any use of a credential marked lost |

- Cardholders never get email. Only people with a GUI login do.
- Sending happens on one background thread, with a cooldown per event and door and a cap
  of 60 an hour. Lockdown and certificate emails ignore the cap, and lockdown emails go before any others.
- "Door Access URL" (`SmtpSettings.gui_url`) is the GUI's own address. It is added to
  every email, and login links and single sign-on need it.
- Login links are sent even when "Send email notifications" is off.
- Values put in headers go through `clean_line()`, so a door name can't inject headers.
