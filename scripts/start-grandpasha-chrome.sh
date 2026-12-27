#!/usr/bin/env bash
# Start the remote Chrome GrandPasha attaches to. Not Playwright's Chromium.
# Default DevTools port is 9224 so this does not take Kolay90's Chrome on 9222.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${GRANDPASHA_CDP_PORT:-9224}"
PROFILE="${GRANDPASHA_CHROME_PROFILE:-$ROOT/runtime/grandpasha-chrome}"
DISPLAY_VALUE="${GRANDPASHA_DISPLAY:-${DISPLAY:-:97}}"

mkdir -p "$PROFILE"

if curl -sf --connect-timeout 2 --max-time 2 "http://127.0.0.1:${PORT}/json/version" >/dev/null 2>&1; then
  echo "[grandpasha-chrome] already listening on 127.0.0.1:${PORT}"
  curl -s "http://127.0.0.1:${PORT}/json/version" || true
  exit 0
fi

CHROME="${GRANDPASHA_CHROME_BIN:-}"
if [ -z "$CHROME" ]; then
  CHROME="$(command -v google-chrome-stable || command -v google-chrome || command -v chromium || command -v chromium-browser || true)"
fi
if [ -z "$CHROME" ]; then
  echo "[grandpasha-chrome] google-chrome not found" >&2
  exit 1
fi

if [ ! -S "/tmp/.X11-unix/X${DISPLAY_VALUE#:}" ] && command -v Xvfb >/dev/null 2>&1; then
  echo "[grandpasha-chrome] starting Xvfb on ${DISPLAY_VALUE}"
  Xvfb "$DISPLAY_VALUE" -screen 0 1280x900x24 -ac >/tmp/grandpasha-xvfb.log 2>&1 &
  sleep 0.4
fi

echo "[grandpasha-chrome] starting $CHROME on 127.0.0.1:${PORT} display=${DISPLAY_VALUE}"
export DISPLAY="$DISPLAY_VALUE"
exec "$CHROME" \
  --remote-debugging-port="$PORT" \
  --remote-debugging-address=127.0.0.1 \
  --remote-allow-origins=* \
  --user-data-dir="$PROFILE" \
  --no-first-run \
  --no-default-browser-check \
  --disable-dev-shm-usage \
  --disable-background-timer-throttling \
  --window-size=1280,900
