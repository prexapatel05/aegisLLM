#!/usr/bin/env bash
# Runs migrations, then the gateway, the console server and Caddy. If any of the
# three exits, the others are stopped and the container exits, so the platform
# restarts it.
set -euo pipefail
cd /app

if [ -z "${AEGIS_METRICS_TOKEN:-}" ]; then
  # a random token nobody knows: /actuator/prometheus stays closed
  AEGIS_METRICS_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
  export AEGIS_METRICS_TOKEN
  echo "AEGIS_METRICS_TOKEN is not set: /actuator/prometheus is closed"
fi
# stray spaces pasted into the hosting form would make every scrape fail
AEGIS_METRICS_TOKEN="$(printf '%s' "$AEGIS_METRICS_TOKEN" | tr -d '[:space:]')"
# the same token as a Basic-auth password, user "aegis"
AEGIS_METRICS_BASIC="$(printf 'aegis:%s' "$AEGIS_METRICS_TOKEN" | base64 -w0)"
export AEGIS_METRICS_TOKEN AEGIS_METRICS_BASIC

echo "running migrations"
alembic upgrade head

pids=()
stop_all() {
  trap - TERM INT
  kill -TERM "${pids[@]}" 2>/dev/null || true
  wait || true
}
trap 'stop_all; exit 0' TERM INT

uvicorn aegis_gateway.main:app --host 127.0.0.1 --port 8080 \
  --loop uvloop --http httptools --no-access-log --timeout-graceful-shutdown 20 &
pids+=($!)

HOST=127.0.0.1 PORT=3001 STATIC_DIR=/app/console/dist \
  GATEWAY_URL=http://127.0.0.1:8080 \
  COOKIE_SECURE="${COOKIE_SECURE:-true}" \
  node console/server/index.mjs &
pids+=($!)

caddy run --config deploy/Caddyfile --adapter caddyfile &
pids+=($!)

# first one to exit takes the others down
set +e
wait -n
code=$?
echo "a process exited with code $code; stopping the others"
stop_all
exit "$code"
