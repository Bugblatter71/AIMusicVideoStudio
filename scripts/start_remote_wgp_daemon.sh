#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -f "remote_wgp_worker.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . ./remote_wgp_worker.env
  set +a
fi

export PYTHONUNBUFFERED=1
export REMOTE_WGP_WRAPPER=1
PORT="${REMOTE_WGP_PORT:-7865}"
PY_EXEC="${PINOKIO_PY:-${WGP_PYTHON:-python3}}"
DAEMON_SCRIPT="work/remote_wgp_daemon.py"
[ -f "$DAEMON_SCRIPT" ] || DAEMON_SCRIPT="remote_wgp_daemon.py"

while true; do
  set +e
  "$PY_EXEC" -u "$DAEMON_SCRIPT" --port "$PORT" "$@"
  CODE=$?
  set -e
  if [ "$CODE" -eq 42 ]; then
    echo "[RemoteWGP] Restarting daemon after remote update..."
    sleep 1
    continue
  fi
  exit "$CODE"
done
