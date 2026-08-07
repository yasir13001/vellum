#!/usr/bin/env bash
# Start Collaborator with in-browser editing on Linux/macOS.
#
# Collabora is a SEPARATE server. This app embeds it in an iframe, so nothing
# renders in the editor unless the Collabora container is running AND the
# browser can reach it. This script starts both and prints the URL to open.
#
#   ./scripts/run-dev.sh                  # auto-detect the LAN address
#   SERVER_HOST=192.168.1.50 ./scripts/run-dev.sh
#   NO_EDITING=1 ./scripts/run-dev.sh     # skip Collabora entirely
set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${PORT:-8000}"
COLLABORA_PORT="${COLLABORA_PORT:-9980}"

lan_address() {
    if command -v ip >/dev/null 2>&1; then
        ip -4 route get 1.1.1.1 2>/dev/null | awk '{print $7; exit}' && return
    fi
    if command -v ipconfig >/dev/null 2>&1; then
        ipconfig getifaddr en0 2>/dev/null && return
    fi
    hostname -I 2>/dev/null | awk '{print $1}'
}

SERVER_HOST="${SERVER_HOST:-$(lan_address)}"
SERVER_HOST="${SERVER_HOST:-127.0.0.1}"

PYTHON=".venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

if [ -z "${COLLAB_SECRET_KEY:-}" ] && ! grep -q '^COLLAB_SECRET_KEY=' .env 2>/dev/null; then
    echo "COLLAB_SECRET_KEY is not set. Put it in .env or export it." >&2
    exit 1
fi

if [ -z "${NO_EDITING:-}" ]; then
    echo "Checking Collabora..."
    docker info >/dev/null 2>&1 || { echo "Docker is not running (or set NO_EDITING=1)." >&2; exit 1; }

    status="$(docker ps -a --filter 'name=^collabora$' --format '{{.Status}}')"
    if [ -z "$status" ]; then
        echo "  starting the Collabora container..."
        # SYS_ADMIN is required: Collabora bind-mounts a jail per open document,
        # and without it the editor hangs on "Connecting... 0%" forever.
        docker run -d --name collabora \
            -p "${COLLABORA_PORT}:9980" \
            --add-host=host.docker.internal:host-gateway \
            --cap-add MKNOD --cap-add SYS_ADMIN \
            -e "aliasgroup1=http://${SERVER_HOST}:${PORT}" \
            -e "extra_params=--o:ssl.enable=false --o:ssl.termination=false" \
            -e "DONT_GEN_SSL_CERT=true" \
            collabora/code:latest >/dev/null
    elif [ "${status#Up}" = "$status" ]; then
        echo "  restarting the existing container..."
        docker start collabora >/dev/null
    else
        echo "  already running."
    fi

    printf "  waiting for it to accept connections (first start takes a minute)"
    ready=""
    for _ in $(seq 1 60); do
        if curl -fsS -o /dev/null --max-time 4 \
             "http://127.0.0.1:${COLLABORA_PORT}/hosting/discovery"; then
            ready=1
            break
        fi
        printf "."
        sleep 3
    done
    echo
    [ -n "$ready" ] || { echo "Collabora never became ready. Check: docker logs collabora" >&2; exit 1; }
    echo "  ready."

    # PUBLIC is what the browser loads; WOPI_HOST is what Collabora calls back.
    # Neither may be localhost unless everything runs on this one machine.
    export COLLAB_COLLABORA_PUBLIC_URL="http://${SERVER_HOST}:${COLLABORA_PORT}"
    export COLLAB_COLLABORA_INTERNAL_URL="http://127.0.0.1:${COLLABORA_PORT}"
    export COLLAB_WOPI_HOST_URL="http://${SERVER_HOST}:${PORT}"
else
    echo "Editing disabled: the editor page will say so."
fi

echo
echo "  Open:  http://${SERVER_HOST}:${PORT}"
echo
# 0.0.0.0 so other machines on the LAN can reach it.
exec "$PYTHON" -m uvicorn app.main:app --host 0.0.0.0 --port "$PORT"
