# Changelog

Database changes are listed under each version. There is no migration tool: back up first, then run the
`ALTER TABLE` statements by hand before starting the new backend. New tables are created automatically.

## 2.5.1

- **A job can have its own hours.** A time group set on a job code limits only the doors that job gives
  (`JobCodeTimeGroup`). A person's own groups still apply everywhere.
- **Firmware:** an access point's routine disconnect counts as one failure, not three, so boards no longer
  move to weaker access points because of it. After 2 minutes without Wi-Fi the radio is restarted, then
  every 3 minutes, before the 10-minute board restart.
- Site-specific names and paths removed from code, tests and docs.

Database: one new table, created automatically. Firmware needs a new build.

## 2.5.0

- **People not managed by the feed:** everyone added by hand has a type (contractor, emergency services,
  other) and an optional sponsor. Contractors need an end date; their badges stop after it.
- **Emergency services badges** open doors during a lockdown (needs the new firmware), and an email goes out
  when one does.
- A feed person can be taken over by hand with **Stop managing from feed**, and relinked later.
- **Renewals:** people within a month of their end or review date appear under **Access ending** on the
  Updates tab, with **Extend 1 year**. An email goes out a month before, and an urgent one a week before.
- Date boxes accept typed or pasted dates and have a **+1 year** button.
- Middle-click or Ctrl-click opens cardholders, groups, door events, controller logs and menu sections in a
  new tab.

Database: add to `cardholders`: `feed_managed` (boolean not null default true), `holder_type`, `sponsor`
(varchar), `access_until`, `review_by`, `renewal_notice_for`, `renewal_urgent_for` (date). Add
`gui_accounts.notify_access_review` (boolean not null default false).

## 2.4.1

- Clearer titles for the settings sections.
- Doors can be renamed and their unlock time changed on the Doors tab. Schedules can be painted by touch.
  Settings fits on a phone. Typed values survive a refresh; double clicks no longer add things twice.
- Unlock confirmation compares event numbers, not the PC's clock.
- Event and audit history kept for 180 days by default, with the space used shown in Settings.
- Python packages are part of the monthly update.
- Containers run with only the Linux capabilities they need, most of them read-only.
- Holds started in Home Assistant are recorded by the server and survive a controller restart.
- A board that misses the reply carrying its API key gets it again, until it first uses it.
- Backups fail, and older ones are kept, if the firmware signing key is missing.
- Emails name the building with the door; lockdown emails go first.
- Changing an account's email ends its old invite link. Admins who never set a password don't count as the
  last admin. Approvers can't search events by card number. The feed secret is never sent to the browser.
- Stricter browser security policy, more rate limits, and limits on unclaimed controllers and on password
  and username length.
- Firmware: unchanged card lists aren't rewritten to flash, a denied blink doesn't delay the next badge,
  unclaimed boards recover from stuck Wi-Fi, each board has its own MQTT client ID.
- One firmware image file per version, so a build can't change a released image.

Database: add `app_settings.history_days` (integer not null default 180) and the indexes on `access_events`,
`controller_events` and `audit_log_entries` in `backend/app/models.py`. Before starting the new backend, copy
`webgui/firmware/firmware-release.bin` to `firmware-<released version>.bin` and `firmware.bin` to
`firmware-<candidate version>.bin`.

## 2.4.0

- Door tags are the only thing that decides doors; groups only set times. The older group-based door access
  is removed.
- A badge saved without a facility code works with any facility code except a card on file as its own.
- Leading zeros in card numbers are dropped. Marking a badge lost also removes the matching PIN.
- People who leave the feed are flagged for deactivation; people who come back are offered as Returned, with
  access for their current job and buildings only.
- Lockdown and hold-open are refused while the broker is down, so they can't be lost.
- Monthly container update with health checks, automatic rollback and an emailed report.
- Settings shows the last backup; an overdue one is emailed. Sign-ins end after 30 days.
- Firmware: a failed update gets a second try and full Wi-Fi power after 3 minutes.

Database: drop the tables `group_rule_doors`, `group_door_rules`, `group_doors`, `gui_auth`, and the
columns `groups.all_doors`, `app_settings.access_source`, and `extra_group_ids`, `excluded_group_ids`,
`proposed_group_id`, `suggested_card_number` on `provisioning_pending`.

## 2.3.x

- 2.3.2: Automatic Wi-Fi power starts at 15 dBm and adjusts a step at a time; fixed levels fall back to
  maximum after 5 minutes without Wi-Fi.
- 2.3.1: Single sign-on only accounts. Database: `gui_accounts.sso_only` (boolean not null default false).
- 2.3.0: Locations in a menu beside Doors and Controllers; Settings one section at a time; emailed invites,
  Change password, and single sign-on (OpenID Connect). A door is recorded offline only after 10 minutes.

## 2.2.0

- **Door tags decide door access:** a person opens a door that carries a tag their job has, at a building
  their location code maps to. Personal tags cover exceptions.
- Groups become time groups. Job and location changes from the feed wait for approval.
- Location codes get a name and a building. Doors can move to another building without affecting their
  controller.

## 2.0.0 – 2.1.0

- Job codes and titles across provisioning and cardholders; every job a person holds, not only the primary.
- Job and location exclusion skip a person only when all their codes are excluded.
- Side-mount enclosure and a soldering jig.

## 1.x

- 1.11: reader wire noise reported separately from bad reads; location codes to exclude.
- 1.10: controller log of Wi-Fi and broker drops, roaming away from a troublesome access point, crash
  reports decoded to function names, reader wiring hints.
- 1.9: collapsible locations; door slugs built from location and name; stuck claims recover by themselves.
- 1.8: OSDP readers (such as HID Signo) over RS-485, alongside Wiegand, in one firmware.
- 1.7: clearer Events tab; security fixes from an audit.
- 1.6: "online" means a request or heartbeat arrived, not just a broker login; heartbeat, roaming,
  separate door and network tasks, watchdog, resumable updates, Wi-Fi country and power.
- 1.5: card views for phones on every list.
- 1.4: first production board, bench-confirmed pin table, Re-claim, status LED.
- 1.3: test firmware channel; GUI only behind the TLS proxy; per-admin sign-in rate limit.
- 1.2: per-integration MQTT logins; hourly feed check with email.
- 1.1: provisioning key rotation, Juniper Mist access point lookup, door-aware Wi-Fi hostnames.
- 1.0: first release. Offline-first controllers with a cached card list, private CA with TLS everywhere,
  per-controller MQTT logins, signed updates with rollback, three GUI roles, lockdown, hold-open, Home
  Assistant discovery, email, WAVE camera links, RapidIdentity provisioning, weekly backups.
