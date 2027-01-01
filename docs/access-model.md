# Who can open a door

Code: `backend/app/services.py` (`compute_allowlist()`), `backend/app/tag_access.py`,
`backend/app/routers/admin.py`, and `isCardAllowed()` in `firmware/src/main.cpp`.

## The short version

1. The server works out, per door, the list of credential values that may open it
   right now. `services.compute_allowlist()` is the only place this is decided.
2. Each controller keeps a copy of its door's list in flash and matches cards
   against that copy. The server is never asked at swipe time, so an outage never
   blocks a valid badge. It only delays list changes and event reporting.

## Tags decide which doors

A door opens for an active person when the door carries a tag the person has **at
that door's building** (`tag_access.cardholder_ids_by_door()`). A person gets tags
two ways:

- **From their job.** Each job code has door tags (`job_code_door_tags`, ticked under
  Settings → People Feed → Job Code Titles). They apply at every building the
  person's location codes map to (`LocationDoorMapping`, Settings → People Feed →
  Location Codes). A code can map to one building or to all of them.
- **Personally.** A tag given on the cardholder page (`CardholderTagGrant`), at one
  building or every building.

`Cardholder.tags_personal_only` ("Ignore job tags") drops the job tags for someone
whose job rule is too broad.

"Building" means the text in `Door.location`. It is compared exactly. A door with no
tags opens for nobody.

**Groups only set times.** A person may badge in when any of their
groups' schedules allows it. A group with no schedule means always. A person in no
group has no group time limit, so they have access 24/7. That is why a group with
members can't be deleted.

**A job can have its own hours.** Job Code Titles has an **Hours** column
(`JobCodeTimeGroup`): the doors that job gives open only while that time group's schedule
allows. It limits only that job's doors. Someone with a second job, or a personal tag, on
the same door keeps that way in's hours (each way in to a door carries a time key, and the
door is open when any of them is). The person's own groups and schedule still narrow
everything on top. Example: subs (2099) → Sub tag, Hours: Work Hours. A group used for a
job's hours can't be deleted, because those doors would then open at any time. The
cardholder page marks a door that only a job's hours open with ⏱ and the group name.

Job tags apply only to people the feed manages (`Cardholder.managed_by_feed`). Someone taken
over by hand keeps their stored job codes, but nothing keeps them current, so they get only
personal tags. See [People not managed by the feed](#people-not-managed-by-the-feed).

`tag_access._door_times_for()` is the per-person version used by the cardholder page.
It must give the same answer as `cardholder_times_by_door()`.

A door tag can be set to go on every new door (`DoorTag.on_new_doors`).

## Time limits

- A schedule is a 672-character string: 7 days × 96 quarter hours, Monday first, `1` =
  allowed. `NULL` = no limit. A string of the wrong length denies.
- A person's own schedule narrows what the groups allow. It never widens it.
- Times are evaluated in `AppSettings.timezone` (Settings → Doors & Schedules
  → Scheduling), not UTC.
- `Credential.expires_at` is a date. The credential works through the end of that
  local day. `Cardholder.access_until` (the end date of a contractor or "other") does the same for all of
  a person's credentials at once.
- `services.schedule_recompute_loop()` recomputes every door each minute and tells the
  controller only when the result changed. That is how schedule boundaries, expiry
  dates and midnight take effect.

## Credentials

- A value is `<facility code>-<card number>` (`12-4821`) or a bare card number
  (`4821`). **This format is shared by the database, the firmware and the GUI.** Change
  it in all of them or not at all.
- Leading zeros are dropped when a value is saved (`clean_credential_value()`), because the controller compares
  text and never pads.
- With a facility code the match is exact. A bare number matches that card number with
  **any** facility code, except one that is on file as its own credential (`2-4821`): that card opens only what
  its own owner may open. The server sends those exceptions with the list (`compute_blocked_numbers()`).
  Which rule applies depends only on how the value was typed.
- Values are unique across all cardholders.
- Every swipe reports the real `facility-card`. For a bare-number badge,
  `services.record_observed_facility_code()` remembers the code seen on a granted
  swipe, and the Updates tab offers to save the exact value.
- **Lost** (`Credential.is_lost`) takes a credential off every list at once but keeps
  it on the person's record. Any later use is labelled on the Events tab and emailed to
  subscribers, granted or denied. Marking a badge lost also **deletes** the PIN with the same number,
  because the number is printed on the card. Un-marking it doesn't bring the PIN back; add one by hand. The controller doesn't know a card is lost; to it the
  card is simply not on the list.

### PINs

A PIN is a credential with facility code 99 (`99-4821`). There is no separate PIN
logic. Adding a badge with the quick-add field also adds a PIN with the same number.

- Firmware collects keypad digits and submits at 5 digits (`PIN_EXPECTED_DIGITS`), or
  earlier on `#`. `*` clears. 5 seconds without a key clears a partial entry.
- **Someone with a 4-digit PIN types a 0 first**, or presses `#` after it. The leading
  zero disappears when the digits become a number.
- 5 wrong entries in a row lock the keypad for 5 minutes. Badges still work.
- Because a PIN entry reports facility code 99, `record_observed_facility_code()`
  ignores that code. Otherwise a PIN would overwrite the suggestion for a badge with
  the same number.

## Getting a change to the controllers

Anything that can change a door's list must be followed by a publish, **after the
commit**. It is done at each call site; there is no automatic hook:

- `services.publish_all_doors()` – anything about a person, tag, job, location code or time group. Any of
  these can affect any door.
- `services.publish_door_allowlist()` – only that door changed.

Publishing sends a small retained "something changed" message on
`doors/<slug>/allowlist`. The controller then fetches the list over REST
(`GET /api/controller/allowlist`). The list itself is not sent over MQTT: the client
library silently drops messages over 2 KB. The controller also polls every 20 minutes,
and refuses a response over 64 KB.

`compute_allowlist()` reads committed rows, so publishing before the commit sends the
old list.

## Hold-open and lockdown

| | Hold open | Lockdown |
|---|---|---|
| Scope | one door | every door at one location |
| Effect | relay stays on | every badge, PIN and remote unlock is refused, except emergency services credentials |
| Longest | 120 min (`MAX_HOLD_MINUTES`); 8 hours from Home Assistant | 240 min (`MAX_LOCKDOWN_MINUTES`) |
| Ends by itself | yes, server loop, plus an 8-hour cap in the firmware | server loop only |

- Both are refused while the server can't reach the broker, starting and ending alike, and one that runs out
  then is released once it's back. Otherwise the change could be lost.
- No door can be added to, or moved in or out of, a building that is locked down.
- A hold started or released in Home Assistant is recorded by the server (`mqtt_client._on_hold_command()`), so
  the Doors tab shows it and a controller that restarts gets it back. One that arrives while the backend is down
  isn't recorded, and then ends if the controller restarts.
- Lockdown wins: it cancels a hold, cuts an unlock pulse short, and a hold or unlock
  during it is refused.
- The controller saves lockdown in flash. If it restarts with no network it **stays
  locked down** until it reaches the server. This is deliberate.
- A badge denied by lockdown is still logged, with the reason.
- **Emergency services credentials open doors during a lockdown.** The poll response carries
  `lockdown_override` (`services.compute_lockdown_override()`): the values on the door's list
  that belong to active people of type `emergency`. During a lockdown the firmware checks only
  that list, with the same matching rules. Such an entry is logged as granted with detail
  `lockdown_override` and emailed at once to everyone with the lockdown notification ticked.
  Remote unlocks are still refused. Firmware older than this feature has no such list and
  refuses them too.

## People not managed by the feed

Contractors, emergency services and anyone else who needs a badge but isn't in RapidIdentity.
Code: `admin.py` (`_clean_holder_info()`, `set_holder_info()`, `stop_feed_management()`,
`extend_access()`), `services.renewals()` and `services.renewal_tick()`.

- Everyone added on the Cardholders tab is one of these, and needs a type
  (`Cardholder.holder_type`): `contractor`, `emergency` or `other`, plus an optional sponsor
  ("why / who asked for it"). The Cardholders tab can list only them.
- **Contractor**: must have an end date (`access_until`). Their credentials stop working after
  that local day.
- **Other**: may have an end date, which works the same way; without one it never ends.
- **Emergency services**: never ends by itself. Gets a review date (`review_by`, a year out by
  default) as a reminder to check the badge is still accounted for, and opens doors during a
  lockdown. Best kept as one badge per agency or Knox box, with a door tag that goes on every
  new door and no time group.
- A feed person can be taken over by hand on their cardholder page (**Stop managing from
  feed**, `Cardholder.feed_managed = False`): the feed raises nothing more for them, they are
  never flagged as gone, their job tags stop applying, and their waiting Updates items are
  removed. If they turn up active in the feed again, the Updates tab offers a **relink**
  ([provisioning.md](provisioning.md)).
- The GUI's date boxes are text you can type or paste into (1/15/2027, 2027-01-15, Jan 15
  2027), with a calendar button and **+1 year** (a year past the date in the box, or past today
  if it's blank or already gone). The browser's own date input can't take a paste.
- **Renewals.** The date that matters is the end date (contractor, other) or the review date
  (emergency services). Within 30 days of it, the person appears under **Access ending** on the
  Updates tab (and in its count), and stays there until 30 days after the date has passed.
  Anyone with no type is listed there too. An admin or approver clicks **Extend 1 year**
  (`POST /api/admin/cardholders/{id}/extend-access`): the date moves a year past itself, or past
  today if it has gone, and the person drops off the list. It is the only change an approver
  can make to a cardholder.
- Accounts with the access-ending notification ticked get one email when someone comes within 30
  days, and a second with **URGENT** in the subject within 7 days if nobody has extended them.
  Someone who first appears already inside the 7 days gets only the urgent one.
  `Cardholder.renewal_notice_for` and `renewal_urgent_for` hold the date each email was sent for,
  so a restart can't repeat one and an extension starts afresh. Emails go out only between 7:00
  and 18:00 local, checked every 15 minutes. Best effort like all email: a send that fails is
  not retried.

## Doors

- `Door.slug` is derived from name and location when the door is created
  (`services.door_slug_for()`). It is the door's MQTT identity, so it never changes,
  even when the door is moved to another location or renamed. A new door that would get
  the same slug is refused.
- An admin can change a door's name and unlock time on the Doors tab
  (`PUT /api/admin/doors/{id}/details`). Renaming keeps the slug, and a new unlock time
  reaches the controller with its next list.
- Moving a door (`PUT /api/admin/doors/{id}/location`) changes which people's building
  tags reach it and which lockdown covers it.
- Deleting a door that has events needs `?force=true`.
