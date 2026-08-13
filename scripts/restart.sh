#!/usr/bin/env bash
# Free the server port and start Collaborator again.
#
# Use this rather than restarting by hand: uvicorn's reloader runs as a parent
# and a child, and killing only the one holding the socket leaves the other to
# respawn it a moment later.
#
#   ./scripts/restart.sh
#   PORT=8000 SERVER_HOST=192.168.10.6 ./scripts/restart.sh
#   KILL_ONLY=1 ./scripts/restart.sh
set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${PORT:-8000}"

port_holders() {
    # Two sources: the socket table misses a reloader parent that does not hold
    # the listener itself.
    {
        if command -v lsof >/dev/null 2>&1; then
            lsof -ti ":${PORT}" -sTCP:LISTEN 2>/dev/null || true
        elif command -v ss >/dev/null 2>&1; then
            ss -lptnH "sport = :${PORT}" 2>/dev/null |
                grep -oE 'pid=[0-9]+' | cut -d= -f2 || true
        fi
        pgrep -f "uvicorn app.main" 2>/dev/null || true
    } | sort -u
}

port_is_free() {
    # Binding is the only honest test; a socket in TIME_WAIT still shows up in
    # the tables while being perfectly reusable.
    ! (exec 3<>"/dev/tcp/127.0.0.1/${PORT}") 2>/dev/null
}

echo "Freeing port ${PORT}..."
holders="$(port_holders)"

if [ -z "$holders" ]; then
    echo "  nothing was running."
else
    for pid in $holders; do
        echo "  stopping pid ${pid}"
        kill -TERM "$pid" 2>/dev/null || true
    done
    sleep 2
    for pid in $holders; do
        kill -KILL "$pid" 2>/dev/null || true
    done
fi

for _ in $(seq 1 20); do
    if port_is_free; then break; fi
    sleep 0.5
done

if ! port_is_free; then
    echo "Port ${PORT} is still held by: $(port_holders). Stop it by hand and retry." >&2
    exit 1
fi
echo "  port ${PORT} is free."

if [ -n "${KILL_ONLY:-}" ]; then
    echo "Stopped. Not restarting (KILL_ONLY)."
    exit 0
fi

echo
exec ./scripts/run-dev.sh
