# Operations

## The deployment

There is one: the work host, stack in `/opt/stacks/dooraccesscontrol`. Real doors depend
on it. The development machine runs nothing in Docker.

All state is in `./data/` (database, CA, broker files, signing key), `./backups/` and `.env`. There are
no named volumes, so `docker compose down -v` doesn't reset anything.

## Deploying

Copy changed files with rsync, then rebuild what changed. The host has no git checkout.

```bash
rsync -av backend/app/ root@<host>:/opt/stacks/dooraccesscontrol/backend/app/
ssh root@<host> 'cd /opt/stacks/dooraccesscontrol && docker compose up -d --build backend'
```

Never use `--delete`, and never copy over `data/`, `backups/` or `.env`.

| Changed | After copying |
|---|---|
| `backend/` | `docker compose up -d --build backend`. **Signs every GUI user out.** |
| `webgui/index.html` | nothing; reload the page |
| `webgui/nginx.conf` | `docker compose restart webgui`. It is a single-file mount, so a reload keeps the old file. |
| `mosquitto/config/` | `docker compose restart mosquitto` |
| `firmware/` | build and release in the GUI ([steps](controllers-firmware.md#building-and-releasing)) |
| `firmware-builder/`, `pki/`, `gateway/`, `mosquitto/`, `backup/` | `docker compose up -d --build <service>` |

Then check `curl http://localhost:8000/health` on the host, `docker compose logs --tail 50 backend`, and
that controllers come back online in the GUI.

## Changing the database

There is no migration tool. On startup the backend creates missing **tables** only. A new column on an
existing table needs a hand-run `ALTER TABLE` **before** the new backend starts:

```bash
docker compose exec -T db pg_dump -U doors -d doors | gzip > backups/pre-change.sql.gz
docker compose exec -T db psql -U doors -d doors -c "ALTER TABLE ... ADD COLUMN ..."
```

Apply it to the live database as part of the work, and give a `NOT NULL` column a default. Nothing needs to
be recorded in the docs; `backend/app/models.py` is the schema.

## Backups

The `backup` service writes `./backups/dooraccesscontrol-backup-<time>.tar.gz`, weekly by default, keeping
the newest 4 (`BACKUP_INTERVAL_DAYS`, `BACKUP_KEEP`). Each holds:

| File | Contents |
|---|---|
| `db.sql.gz` | the database, as plain SQL |
| `pki.tar.gz` | `data/pki/`, including the CA key |
| `firmware-signing.tar.gz` | `data/firmware-signing/`, once a build has been made |
| `env` | `.env` |

- A run fails, and is retried hourly, if the CA key is missing, or the signing key once firmware has been signed.
  Older archives are then kept.
- The archives contain every secret the system has.
- **The copy off the host** is made by the host's own nightly job, `/usr/local/sbin/stack-backup.py`
  (`local-data-backup.timer`, 02:30 UTC), which covers every stack. It dumps this database to `backups/db/`
  (kept 14 days), then mirrors `/opt/stacks`, so `data/pki`, the signing key, `.env` and the weekly archives
  too, to the NAS, and emails a report. This service doesn't depend on it.
- Settings → System & Security shows the last one. If it is a day overdue, accounts with the certificate
  notification ticked are emailed daily. The backend only sees the time, through `data/backup-status/`.
- To force one now: delete `backups/.last-backup` and restart the `backup` service.

### Restoring

As root, so file owners are kept, in the stack folder with the stack stopped:

```bash
mkdir restore && tar xzf backups/<archive>.tar.gz -C restore
cp restore/env .env
tar xzf restore/pki.tar.gz -C data/
tar xzf restore/firmware-signing.tar.gz -C data/
mv data/db data/db.old                       # the dump needs an empty database
docker compose up -d db                      # only db: the backend would create tables first
gunzip -c restore/db.sql.gz | docker compose exec -T db psql -U doors -d doors
docker compose up -d --build
```

Restore `.env` too: the derived MQTT passwords depend on it. Firmware images aren't in the backup, so on a new
host build and release once. This procedure has not been rehearsed.

## The HTTPS proxy in front of the GUI

The `webgui` container publishes no port. The only way in is an HTTPS reverse proxy that joins the
`dooraccesscontrol_default` Docker network and forwards to `webgui:80`. The GUI doesn't work over plain HTTP:
the session cookie is `Secure`, and USB flashing needs HTTPS.

On the work host this is Zoraxy (`/opt/stacks/zoraxy/compose.yaml`, not in this repo), at the fixed address
172.30.0.250. `webgui/nginx.conf` trusts `X-Forwarded-For` from that address only (`set_real_ip_from`), so the
sign-in limit counts each person separately. **If the proxy's address changes, change that line**, or everyone
shares one limit.

`webgui` and the gateway look the backend up on every request, so recreating the backend doesn't cause 502
errors.

## Releases

- Server releases are git tags on `master` (`v2.5.1`).
- A firmware version is the UTC time of the build (`20261218231416`) and has nothing to do with the tag.
- Test firmware on one or two controllers with **Offer test build** before releasing to the fleet.

## Troubleshooting

| Symptom | Look at |
|---|---|
| Controller offline or unstable | its **Controller log**. Badges still work from the cached list. |
| Claimed but never online | "Never came online — reset handshake" on its row |
| Lost contact after a claim | it was running when re-claimed. Hold BOOT for 3 seconds while it runs, then claim it again. |
| A badge is refused | Events tab for the reason; the person's doors, groups and schedule; whether the controller's list is stale |
| Nothing at all on a swipe | reader power, D0/D1 wiring, serial log at 115200 baud |
| "Update failed" on a controller | that version is blacklisted there. Build again; a new version is tried. |
| Build refused, signing key missing or different | restore `data/firmware-signing/` |
| Certificate warnings | `docker compose logs pki` |

All containers log to Docker (10 MB × 5 files each). Door events, the audit log and controller events are kept
forever.

## History

`backend/app/history.py` deletes door events, controller events and audit entries older than
`AppSettings.history_days` (default 180, 0 = never) once a day. Settings → System & Security changes it and
shows how much space each takes. A door's latest controller event of each type is kept however old, because
`link_state.py` reads it. The controller connection log always keeps 14 days. Weekly backups still hold deleted rows
until they age out.

## Monthly container update

`tools/host_update/doorkey-update.py`, installed as `/usr/local/sbin/doorkey-update.py`, runs on the first Sunday
of the month (`doorkey-update.timer`). It saves the database, rebuilds every image on the newest base of its
line, restarts what changed, and waits for the containers and controllers. If they don't come back, it puts the old
images back. It emails a report either way, and Settings → System & Security shows the last one, through
`data/update-status/last.json`. It signs GUI users out.

- It builds **the files in the stack folder**, so don't leave half-copied changes there.
- It skips the month if something is already wrong, or a door is locked down or held open. To run it by hand:
  `systemctl start doorkey-update`. `doorkey-update.py --check` only looks.
- Major versions don't change by themselves: Postgres 16, Python 3.12 and Mosquitto 2 are set in the
  Dockerfiles and the compose file.
- Python packages move too, to the newest release that is at least a week old and inside the range in each
  `requirements.txt`. `PACKAGES_AS_OF` in `.env` holds the date, so a later build by hand gets the same packages.
- The image builds run the tests, so a package that breaks them stops the update before anything restarts. That
  also applies to your own changes: copy `tests/` to the host with the code.
- The report lists packages that still have a known vulnerability (from osv.dev). If one stays on the list, its fix
  is outside our range: raise the range in `requirements.txt`.
- The tests don't cover a real Google sign-in or Postgres itself. The health checks after the restart cover Postgres.
- The mail addresses are in `/etc/doorkey-update.env` on the host, not in this repo.

## Old Net2 data

A read-only copy of the previous access system's database is on the work host only, in
`/opt/stacks/net2-import`. It holds personal data. Never copy any of it into this repo.
