#!/bin/sh
# Backs up the Postgres database, the private CA (data/pki), the OTA signing
# key (data/firmware-signing) and .env into one gzipped tarball per run, and
# keeps the BACKUP_KEEP most recent. Losing either key means reflashing every
# controller over USB; losing .env changes every derived MQTT password.
#
# The time of the last backup is kept in a marker file, so a restart neither
# resets the clock nor skips a week.
#
# To restore on a stopped stack (as root, so file owners are kept):
#   tar xzf dooraccesscontrol-backup-<stamp>.tar.gz
#   cp env <stack>/.env
#   tar xzf pki.tar.gz -C <stack>/data                # makes data/pki
#   tar xzf firmware-signing.tar.gz -C <stack>/data   # makes data/firmware-signing
#   # with data/db empty, start only the database, then load the dump:
#   docker compose up -d --wait db
#   gunzip -c db.sql.gz | docker compose exec -T db psql -v ON_ERROR_STOP=1 -U doors doors
#   docker compose up -d --build
set -e

# Archives hold the CA key, the signing key and .env.
umask 077

BACKUP_DIR=/backups
MARKER="$BACKUP_DIR/.last-backup"
INTERVAL_DAYS="${BACKUP_INTERVAL_DAYS:-7}"
KEEP="${BACKUP_KEEP:-4}"
CHECK_INTERVAL="${BACKUP_CHECK_INTERVAL_SECONDS:-3600}"

# KEEP=0 would delete the backup just made.
[ "$KEEP" -ge 1 ] 2>/dev/null || { echo "[backup] BACKUP_KEEP=$KEEP is not a number above 0, using 4"; KEEP=4; }
[ "$INTERVAL_DAYS" -ge 1 ] 2>/dev/null \
  || { echo "[backup] BACKUP_INTERVAL_DAYS=$INTERVAL_DAYS is not a number above 0, using 7"; INTERVAL_DAYS=7; }
INTERVAL_SECONDS=$((INTERVAL_DAYS * 86400))

mkdir -p "$BACKUP_DIR"
# Left by a run that was killed part-way.
rm -f "$BACKUP_DIR"/*.partial

# For the GUI and the overdue email. Only the time: the backend must not be
# able to read the archives.
publish_status() {
  [ -f "$MARKER" ] && mkdir -p /status && cp "$MARKER" /status/last-backup || true
}

fail() {
  echo "[backup] $1"
  rm -rf "$work"
  rm -f "$archive.partial"
}

# Called as `run_backup || ...`, which disables `set -e` inside it, so every
# step checks its own result. A failed or incomplete run must never become an
# archive, move the marker, or prune older good backups.
run_backup() {
  ts="$(date -u +%Y%m%d-%H%M%S)"
  archive="$BACKUP_DIR/dooraccesscontrol-backup-$ts.tar.gz"
  work="$(mktemp -d)" || return 1
  echo "[backup] starting run $ts"

  # Without the CA key a backup can't bring the controllers back.
  [ -s /pki/ca/ca.key ] && [ -s /pki/ca/ca.pem ] \
    || { fail "/pki/ca has no CA key and certificate"; return 1; }

  # Plain SQL, so restoring needs only psql and gunzip. Dumped to a file, not
  # piped into gzip, so pg_dump's own exit status is what gets checked.
  PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -h db -U "$POSTGRES_USER" -d "$POSTGRES_DB" > "$work/db.sql" \
    || { fail "pg_dump failed"; return 1; }
  tail -n 20 "$work/db.sql" | grep -q "PostgreSQL database dump complete" \
    || { fail "pg_dump output is incomplete"; return 1; }
  gzip "$work/db.sql" && gzip -t "$work/db.sql.gz" \
    || { fail "compressing the dump failed"; return 1; }

  tar -czf "$work/pki.tar.gz" -C / pki \
    || { fail "archiving /pki failed"; return 1; }
  bundle="db.sql.gz pki.tar.gz"

  # The key is created by the first firmware build, so it may not exist yet.
  # Once the database knows one, a backup without it must not push out the
  # older backups that have it.
  if [ ! -s /firmware-signing/signing_key.pem ]; then
    known="$(PGPASSWORD="$POSTGRES_PASSWORD" psql -h db -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc \
      "select count(*) from firmware_settings where coalesce(signing_key_fingerprint, '') <> ''")" \
      || { fail "checking for a firmware signing key failed"; return 1; }
    [ "$known" = 0 ] \
      || { fail "/firmware-signing/signing_key.pem is missing, but firmware was signed with it"; return 1; }
  fi
  if [ -n "$(ls -A /firmware-signing 2>/dev/null)" ]; then
    tar -czf "$work/firmware-signing.tar.gz" -C / firmware-signing \
      || { fail "archiving /firmware-signing failed"; return 1; }
    bundle="$bundle firmware-signing.tar.gz"
  else
    echo "[backup] /firmware-signing is empty or missing - no OTA-signing key to back up yet"
  fi

  if [ -f /config/env ]; then
    cp /config/env "$work/env" || { fail "copying .env failed"; return 1; }
    bundle="$bundle env"
  else
    echo "[backup] /config/env missing - .env is NOT in this archive"
  fi

  # shellcheck disable=SC2086  # $bundle is a list of names
  tar -czf "$archive.partial" -C "$work" $bundle && gzip -t "$archive.partial" \
    || { fail "writing the archive failed"; return 1; }
  mv "$archive.partial" "$archive" \
    || { fail "finalizing the archive failed"; return 1; }
  rm -rf "$work"

  date -u +%s > "$MARKER"
  publish_status
  echo "[backup] wrote $archive"

  # By name, which is the UTC time of the run. File times change when
  # archives are copied.
  ls -1 "$BACKUP_DIR"/dooraccesscontrol-backup-*.tar.gz 2>/dev/null | sort -r | tail -n "+$((KEEP + 1))" | while read -r old; do
    echo "[backup] removing old backup $old"
    rm -f "$old"
  done
}

due() {
  last="$(cat "$MARKER" 2>/dev/null)" || return 0
  case "$last" in ''|*[!0-9]*) return 0 ;; esac
  now="$(date -u +%s)"
  # A marker from the future means the clock was wrong when it was written.
  [ "$last" -gt "$now" ] || [ $((now - last)) -ge "$INTERVAL_SECONDS" ]
}

echo "[backup] every ${INTERVAL_DAYS}d, keeping the newest $KEEP, checking every ${CHECK_INTERVAL}s"
publish_status
while true; do
  if due; then
    run_backup || echo "[backup] run failed, will retry at the next check"
  fi
  sleep "$CHECK_INTERVAL"
done
