# People from the provisioning feed

Code: `backend/app/routers/cardholder_provisioning.py`, loop in
`services.cardholder_provisioning_check_loop()`. GUI: the Updates tab, and Settings →
People Feed.

The district's RapidIdentity Connect "Changed Person Users" feed proposes people. An
admin or approver reviews each proposal on the Updates tab. Nothing from the feed
changes door access until someone approves it.

## Calling the feed

- `_call_feed()` is the only place that calls it: OAuth 1.0a, HMAC-SHA1, two-legged.
- **Every call passes `sinceTime`.** The bare delta endpoint moves RapidIdentity's own
  cursor and would lose records. Our cursor is
  `CardholderProvisioningSettings.last_checked_at`, saved only when a whole check
  succeeds.
- Checks run every hour, matching how often the feed itself updates. Once a day the
  check is a full resync of everyone (`last_full_resync_at`, kept in the database so a
  restart doesn't trigger one).
- Location codes come from `idautoPersonLocCodes` (or `idautoPersonLocCode`). Job codes
  come from `idautoPersonJobCodes`, falling back to `idautoPersonJobCode`. A record with
  no job field leaves the stored jobs alone. **Keep the single job field in the feed
  query until the plural one is filled in for everyone**, or people lose their job code
  and the exclude list stops matching them.

## Pending items

`run_check()` turns records into `ProvisioningPending` rows.

| Kind | Raised when | Approving it |
|---|---|---|
| `new` | nobody on file has this feed id | creates the cardholder, plus a badge and PIN if a card number was typed |
| `changed` | name, location codes or job codes differ from what's stored | saves the new values |
| `inactive` | the feed says someone active here has left, or they are gone from it completely | deactivates them; badges and groups are kept |
| `returned` | someone turned off here is active in the feed: rehired, or turned off by hand | turns them on as if new: the feed's job and buildings, the chosen time and card. Old personal tags, groups, schedule and other badges are removed |
| `relink` | someone taken over by hand ("Stop managing from feed") is active in the feed again | **admin only**. Hands them back to the feed: saves the feed's name, buildings and jobs, ends their contractor or emergency status, and their job tags apply again |

- `returned` shows the doors they will open and the old access that goes. The exclude lists apply to it. While it
  waits, the Cardholders tab refuses to activate them, which would bring the old access back. Dismissing hides it
  until their job or building changes, or they leave the feed and return.
- An approval is refused if the item changed after it was shown (`_revision()`).
- Job and location codes decide door tags, so a job or building change has **no effect
  until it is approved**.
- `inactive` is checked first and comes back at every check until handled. Neither a
  dismissal nor an exclude list can hide a departure.
- Only the daily full check can see that someone is gone. If over 20% of the known people are missing, it
  treats that as a feed fault and flags nobody (`MAX_VANISHED_SHARE`).
- Someone the feed already reports as inactive who was never on file is skipped.
- People taken over by hand (`Cardholder.feed_managed` false) get no `changed`, `inactive`,
  `returned` or "gone" items; the only thing the feed can raise for them is `relink`. See
  [access-model.md](access-model.md#people-not-managed-by-the-feed).
- The approver picks a time group for a new person (Time column). None means 24/7. For a
  changed person, groups stay as they are unless a different time is chosen.
- Approving someone whose badge number is still held by an inactive person takes the
  number from that person.

## Dismissing

- A dismissed **new** person stays hidden until restored under Settings → People Feed →
  Dismissed People (`ProvisioningDismissed`).
- Dismissing a **relink** hides it until they leave the feed and come back.
- Dismissing a **changed** item hides only that exact change (`_changed_key()`, by codes, not names). A later, different change
  still shows up.

## Exclude lists

Job Codes to Exclude and Location Codes to Exclude keep people off the Updates tab. A
person is skipped only when **all** their job codes, or **all** their location codes, are
on the list. Both apply only to people not yet on file. Changing a list runs a full
resync straight away.
