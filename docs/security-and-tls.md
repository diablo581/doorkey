# Security and TLS

## What can reach what

| From | To | Protected by |
|---|---|---|
| Controllers | gateway, port 8443 (REST) | TLS from our own CA; per-device API key |
| Controllers, Home Assistant | Mosquitto, port 8883 | TLS from our own CA; login per controller or integration, with topic limits |
| Browsers | webgui, through your HTTPS proxy only | GUI login |
| The server itself | backend 8000, MQTT 1883 | bound to 127.0.0.1 |

The gateway forwards only `/api/controller/`, `/api/provision/` and `/health`, so the admin API
can't be reached through it. firmware-builder is on its own Docker network with only the backend.

## Our own certificate authority

Code: `pki/pki_service.py`. Nothing is configured by hand and no certificate needs attention for
decades.

- **Root CA:** RSA-4096, 100 years, created on first start, **never regenerated automatically**.
  Every controller trusts exactly this CA, so a new one cuts off all of them. If its files are
  missing or damaged the service reports an error and keeps the old server certificate. Restore it
  from backup.
- **Server certificate:** 10 years, renewed when less than 5 remain, or when the covered names
  change. The same certificate serves the gateway and the broker. Renewing never needs a reflash.
- The CA key is in `data/pki/ca/`, mounted only in the `pki` service (and read-only in `backup`).
- The names covered are the host from Settings → Firmware, the extra names from Settings →
  System & Security, `PKI_EXTRA_NAMES`, and localhost.
- Each IP address is written twice, as an IP and as a DNS name. **The ESP32's mbedTLS ignores IP
  entries**, so without the second form a controller configured with an IP couldn't connect.
- The service won't create a CA while the host clock is clearly wrong.
- Mosquitto reads its certificate only at start, so its entrypoint restarts the broker after a
  reissue. The gateway reloads by itself.

### Rotating the CA

Only needed after a compromise.

1. `docker compose exec pki python pki_service.py prepare-rotation`. From now on, builds trust both
   CAs.
2. Build and release firmware. Wait until **every** controller runs it.
3. `docker compose exec pki python pki_service.py promote-rotation --yes`.

A controller that missed step 2 can't connect afterwards and needs a USB reflash.

## MQTT logins

Code: `backend/app/mqtt_auth.py`. The backend writes Mosquitto's password and ACL files; there is
nothing to edit by hand.

| Login | Who | May do |
|---|---|---|
| `MQTT_USERNAME` from `.env` | backend | everything |
| `ctl-<id>` | one controller | its own door's topics and its own Home Assistant entries |
| `integ-<id>` | Home Assistant and others | see [integrations.md](integrations.md) |

- Passwords for `ctl-` and `integ-` are derived from `MQTT_DEVICE_SECRET` (or `ADMIN_API_KEY` when
  that is empty), not stored. **Changing that secret changes every one of them.** Controllers fetch
  the new one after two refused logins; integrations must be rotated.
- No MQTT password is in the firmware image.
- Files are rewritten on claim, delete and rotate, and checked every 60 seconds. Deleting a
  controller cuts it off within seconds.
- The salt is derived too, so unchanged logins give identical files and no needless reload.
- Door slugs with characters other than letters, digits, `-` and `_` get no ACL entry. A `+` or `#`
  would widen it.
- **Mosquitto answers a forbidden SUBSCRIBE with "granted"** and then delivers nothing. Test
  permissions by what a client receives.
- A new topic the firmware publishes needs an ACL line, or it is dropped without an error.

## Keys and secrets

| Secret | Where | If lost or leaked |
|---|---|---|
| CA key | `data/pki/ca/` | lost: reflash every controller. Leaked: rotate the CA |
| Firmware signing key | `data/firmware-signing/` | lost: reflash every controller. Leaked: rotate the key |
| `ADMIN_API_KEY` | `.env` | full admin access. Changing it also changes derived MQTT passwords unless `MQTT_DEVICE_SECRET` is set |
| Provisioning key | `.env`, or the rotated value in the database | lets a device ask to be claimed, nothing more. Rotate in the GUI |
| Controller API key | database, board's flash | re-claim the controller |
| Wi-Fi, SMTP, WAVE, Mist, SSO, feed credentials | database, plain text | change at the source |

All of them are in the backup archives. Treat those files as secret.

`ADMIN_API_KEY` and `PROVISION_KEY` left at the compose placeholder stop the backend from starting.
Keep that check.

### Signing key for firmware

firmware-builder creates it at the first build and is the only service that can read it, so a
compromised backend can't make controllers accept an image firmware-builder didn't build.

- The backend remembers the key's fingerprint. firmware-builder refuses to build if its key is
  missing or different. Restore `data/firmware-signing/` from backup; don't work around it.
- To rotate, under Settings → Firmware → OTA Signing Key: **Prepare rotation**, build and
  release, wait for every controller, then **Promote rotation**. Promote is refused while any claimed
  controller hasn't reported a build made after Prepare.

### Provisioning key

Rotate it under Settings → Firmware after a controller is lost or stolen. It applies at once.
Claimed controllers don't use it. An unclaimed board needs firmware built after the rotation. There is
no overlap period because the board presents this key to the server, not the other way round.

## GUI accounts

Code: `backend/app/auth.py`, `backend/app/routers/gui_auth.py`.

| Role | Sees | Can change |
|---|---|---|
| Admin | everything | everything |
| Approver | Updates and Events | approve and dismiss people from the feed |
| Monitor | every tab except Settings | nothing |

- nginx limits sign-in, emailed links, password changes and the single sign-on exchange to 10 a minute per address,
  with a burst of 5.
- `webgui/nginx.conf` sets the browser's security policy: everything comes from this site. Anything new the page
  loads from elsewhere is blocked until it is added there.
- **The server enforces roles**, with `require_admin`, `require_admin_or_approver`, `require_reader`
  (admin + monitor) and `require_viewer` (all three). Hiding tabs in the browser is only cosmetic. Never
  put `require_reader` or `require_viewer` on something that writes.
- Approvers get card numbers hidden on the Events tab. Monitors can see badge values.
- On cardholders, an approver can approve feed items and **Extend 1 year** on the Updates tab
  (`extend_access()`), nothing else.
- A live admin session can do whatever `ADMIN_API_KEY` can.
- Sessions live in memory for 7 days from last use, and at most 30 days from sign-in, however the person signed in. **Restarting the backend signs everyone out.**
- A new account gets a password, or an emailed link (valid 72 hours, used once, only its hash is
  stored), or is single sign-on only.
- There must always be one active admin who has set a password, so a broken sign-on provider can't lock
  everyone out.
- An account's role can't be changed. Create another account.
- Lost all admin access: `POST /api/gui/set-password` with `ADMIN_API_KEY` in `X-API-Key` resets the
  `admin` account.
- Firmware downloads for the USB installer use the `gui_session` cookie, because that component can't
  send our header. The images contain the Wi-Fi password and provisioning key, so never serve them as
  plain files.

### Single sign-on

Code: `backend/app/routers/sso.py`. Any OpenID Connect provider; Google is the default.

- It never creates accounts. The verified email must match exactly one active account, whose role
  applies.
- Register the redirect URI shown in Settings with the provider. It is built from the Door Access URL
  under Settings → Email, so set that first.
- "Allowed email domain" is checked against the email, and against Google's own domain claim.
- A Google sign-in without the Workspace domain claim is refused unless the address is @gmail.com: anyone
  can open a personal Google account under another address.
- Changing the provider later is only a settings change.

## What a stolen controller gives away

The Wi-Fi password, the provisioning key, its own API key and its door's card list can all be read from
its flash over USB. Flash encryption isn't used. Keep controllers in locked enclosures on their own
network. After a theft: delete the controller, rotate the provisioning key, change the Wi-Fi password.

## Containers

`docker-compose.yml` drops every root capability and adds back only what each container needs (`cap_add`), blocks
gaining privileges, and mounts most containers read-only. After changing what a container writes, or which user owns
a file, try it on a copy of the stack under another project name and other ports first. A missing capability shows
as "Permission denied" at start, or only later: the broker needs KILL to reload logins, the gateway needs
DAC_READ_SEARCH to read the certificate key.
