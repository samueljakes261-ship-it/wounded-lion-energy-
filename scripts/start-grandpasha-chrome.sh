#!/usr/bin/env bash
# GrandPasha attaches to an existing Chrome. It does not start one.
# Kolay90 is 9222. OnWin is 9223.
set -euo pipefail

if [ -n "${GRANDPASHA_CDP_URL:-}" ]; then
  echo "[grandpasha] GRANDPASHA_CDP_URL=${GRANDPASHA_CDP_URL}"
  exit 0
fi

for spec in "9222:Kolay90" "9223:OnWin"; do
  port="${spec%%:*}"
  name="${spec##*:}"
  if curl -sf --connect-timeout 2 --max-time 2 "http://127.0.0.1:${port}/json/version" >/dev/null 2>&1; then
    echo "[grandpasha] existing ${name} Chrome on 127.0.0.1:${port}"
    curl -s "http://127.0.0.1:${port}/json/version" || true
    exit 0
  fi
done

echo "[grandpasha] no existing Chrome on 9222 (Kolay90) or 9223 (OnWin)" >&2
exit 1
