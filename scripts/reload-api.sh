#!/usr/bin/env bash
#
# Load this checkout's API into the process nginx is proxying.
#
# The engine and the API are different processes. Restarting the engine
# refreshes collector status and leaves the API on the route table it
# imported at boot. That is why POST /betfair/live can keep answering
# {"detail":"Not Found"} after the handler is already in api.py.
# arbscanner-frontend is not installed on this host, so a restart that
# names that unit reports failure even when the API unit itself ran.
# This script restarts only arbscanner-api, then checks port 8000. If
# that listener is still this checkout and still has no Betfair route,
# it stops that process and starts this checkout again.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

log() { echo "[reload-api] $*"; }

if ! grep -q 'def ingest_betfair_live' api.py || ! grep -q 'def ingest_betfair_prematch' api.py; then
    log "api.py in $ROOT does not define the Betfair ingest routes."
    exit 1
fi

PYTHON_BIN="${PYTHON_BIN:-$ROOT/.venv/bin/python}"
if [ ! -x "$PYTHON_BIN" ]; then
    PYTHON_BIN="$(command -v python3)"
fi

route_loaded() {
    local base="$1"
    curl -fsS --max-time 8 "$base/openapi.json" | "$PYTHON_BIN" -c '
import json, sys
paths = json.load(sys.stdin).get("paths", {})
missing = [item for item in ("/betfair/live", "/betfair/prematch") if item not in paths]
if missing:
    print("missing " + " ".join(missing))
    raise SystemExit(1)
print("ok")
'
}

listener_pids() {
    if command -v ss >/dev/null 2>&1; then
        ss -ltnp 'sport = :8000' 2>/dev/null | sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' | sort -u
    fi
}

describe_listener() {
    local pid="$1"
    local cwd cmd
    cwd="$(readlink -f "/proc/$pid/cwd" 2>/dev/null || echo unknown)"
    cmd="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || echo unknown)"
    log "port 8000 pid $pid cwd=$cwd"
    log "command: $cmd"
}

owns_this_checkout() {
    local pid="$1"
    local cwd cmd
    cwd="$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)"
    cmd="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
    [ "$cwd" = "$ROOT" ] || [[ "$cmd" == *"$ROOT"* ]] || return 1
    [[ "$cmd" == *api:app* || "$cmd" == *uvicorn* ]]
}

restart_unit() {
    if command -v systemctl >/dev/null 2>&1 \
        && systemctl list-unit-files 'arbscanner-api.service' --no-legend 2>/dev/null \
        | grep -q arbscanner-api; then
        log "restarting arbscanner-api"
        sudo systemctl restart arbscanner-api
        return 0
    fi
    return 1
}

start_direct() {
    log "starting uvicorn from $ROOT"
    mkdir -p "$ROOT/logs"
    nohup "$PYTHON_BIN" -m uvicorn api:app --host 0.0.0.0 --port 8000 \
        >> "$ROOT/logs/api.log" 2>&1 &
}

log "checkout $(git rev-parse --short HEAD 2>/dev/null || echo unknown) at $ROOT"

if restart_unit; then
    sleep 2
else
    log "arbscanner-api.service is not installed"
fi

if route_loaded "http://127.0.0.1:8000"; then
    log "localhost has POST /betfair/live and POST /betfair/prematch"
else
    log "localhost still has no Betfair ingest route"
    mapfile -t pids < <(listener_pids || true)
    if [ "${#pids[@]}" -eq 0 ]; then
        log "nothing is listening on port 8000"
        start_direct
        sleep 2
    else
        replace=0
        for pid in "${pids[@]}"; do
            describe_listener "$pid"
            if owns_this_checkout "$pid"; then
                replace=1
            fi
        done
        if [ "$replace" -eq 1 ]; then
            log "stopping the API process from this checkout that is still missing the route"
            for pid in "${pids[@]}"; do
                if owns_this_checkout "$pid"; then
                    kill "$pid" 2>/dev/null || sudo kill "$pid"
                fi
            done
            sleep 1
            if ! restart_unit; then
                start_direct
            fi
            sleep 2
        else
            log "port 8000 belongs to a different checkout. nginx is still serving that process."
            exit 1
        fi
    fi
fi

if ! route_loaded "http://127.0.0.1:8000"; then
    log "POST /betfair/live is still missing on port 8000"
    listener_pids | while read -r pid; do
        [ -n "$pid" ] && describe_listener "$pid"
    done
    exit 1
fi

if route_loaded "https://api.lintonbeautynrb.org"; then
    log "public API has POST /betfair/live and POST /betfair/prematch"
else
    log "port 8000 has the route, but https://api.lintonbeautynrb.org does not."
    log "nginx is proxying to a different process."
    exit 1
fi
