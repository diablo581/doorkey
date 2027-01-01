# Decisions, accepted risks and open checks

Read this before an audit. Everything here is known and was decided. Raise it again only with new
information.

## Deliberate

**Access**
- A PIN is facility code 99 plus the badge number, and a bare-number badge also matches a PIN entry. The
  keypad lockout limits guessing.
- Bare-number credentials ignore the facility code. They exist for badges whose code isn't known.
- A person in no group has access 24/7, and new people from the feed default to that. Approvers may pick it.
- Approvers see existing badge numbers on the Updates tab. They issue the badges.
- Monitors see badge values.
- Excluded job and location codes apply only to people not on file yet.
- An offline controller keeps using its last list, however old. Expiry, schedules and deactivation reach it
  when it reconnects. The Controllers tab shows how old the list is.
- Lockdown survives a restart of the controller and has no local time limit. It fails secure.
- Emergency services credentials open doors during a lockdown, because first responders are who
  needs in. Each use is emailed. Anyone holding such a badge can get through a lockdown, so keep
  them few (one per agency or Knox box) and do the yearly review.
- A person not managed by the feed with a type of emergency or other has no end date. The daily
  review email is the only thing that brings them up again.
- Hold-open has an 8-hour limit in the firmware as a backstop only.
- Facility 255, card 65535 is treated as an ordinary card, not as a bad read.

**Security**
- CORS allows any origin. The API needs a header a foreign site can't send.
- Stored service passwords (Wi-Fi, SMTP, WAVE, feed) are plain text in the database. The Wi-Fi password and
  feed secret are shown to admins.
- No flash encryption or Secure Boot. Locked enclosures and a separate network cover it for now. Both would
  change how a board is recovered, and need bench work first.
- The backend's MQTT login can use every topic.
- Rotating the provisioning key has no overlap period.
- Backups stay on the host and contain every key.
- WAVE servers are used without certificate checks by default. They are usually LAN appliances with
  self-signed certificates.

**Firmware and hardware**
- Relay 1 is on a boot-strapping pin (G12). It's the board's own wiring.
- A card read during an update's flash writes could lose a bit. The person swipes again.
- The Docker network's address range is not fixed in the compose file. The HTTPS proxy sits at 172.30.0.250 on it, and
  Docker keeps the range as long as the network exists. Only `docker compose down` removes the network, so use
  `up -d` or `restart` instead. Fixing it would need the whole stack and the proxy taken off the network once.
- GUI sessions, link-state tracking and low-memory timers are in the backend's memory. A restart resets them.
- The bus to an OSDP reader is clear text.

**Data and code**
- No migration tool.
- Events and the audit log are never pruned.
- A controller moved to another door without being reset keeps the old door's card list until its first good
  poll, normally seconds. Boards are erased when they move, so this is left as it is.
- Old database constraint and index names still say `users` after the table was renamed.

## Not tested on real hardware

- Pulling power in the middle of a firmware update.
- `RELAY_ACTIVE_HIGH` against a strike or maglock, and reader LED colours. Neither is recorded as checked.
- The door sensor on the production board. It was tested on a bench ESP32.
- An OSDP reader with the door firmware. The protocol and wiring were tested with the bench probe.
- An emergency services badge opening a door during a lockdown. Compiled only.
- Automatic transmit power's step-up and rescue paths. Only the decision logic has tests.
- A badge and keypad entry mixed together, the 5-second PIN timeout, and `*`.
- Rotating the CA or the signing key across real controllers.
- Re-claim after 3 rejected polls, and the crash-loop rollback.
- Restoring a backup.

Known not to work: recovery from a hang in `setup()` before `checkForRollback()`. It was tested, and needs a USB
reflash.
