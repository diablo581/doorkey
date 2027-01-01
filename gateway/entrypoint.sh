#!/bin/sh
# Starts nginx once the pki service has published a certificate, and
# reloads it (no dropped connections) whenever the certificate is
# reissued. See mosquitto/entrypoint.sh for why the pki service publishes
# via a symlink flip and how "changed" is detected.
set -e

LINK=/pki/server/current

i=0
while [ ! -f "$LINK/server.pem" ] && [ "$i" -lt 120 ]; do
  sleep 1
  i=$((i + 1))
done

current() { readlink "$LINK" 2>/dev/null || echo none; }
LOADED="$(current)"
echo "[gateway] serving certificate version: $LOADED"

(
  while true; do
    sleep "${TLS_WATCH_INTERVAL:-30}"
    NOW="$(current)"
    if [ "$NOW" != "$LOADED" ]; then
      if nginx -t >/dev/null 2>&1 && nginx -s reload; then
        echo "[gateway] certificate changed ($LOADED -> $NOW), reloaded"
        LOADED="$NOW"
      else
        echo "[gateway] certificate changed but reload failed - will retry"
      fi
    fi
  done
) &

exec nginx -g 'daemon off;'
