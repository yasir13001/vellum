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

# The app reads .env itself, so a key defined there is valid — only complain
# when there is no key in either place.
if [ -z "${COLLAB_SECRET_KEY:-}" ] && ! grep -qE '^[[:space:]]*COLLAB_SECRET_KEY[[:space:]]*=[[:space:]]*\S' .env 2>/dev/null; then
    echo "No COLLAB_SECRET_KEY found in the environment or .env. Generate one with:" >&2
    echo "  export COLLAB_SECRET_KEY=\$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')" >&2
    exit 1
fi

if [ -z "${NO_EDITING:-}" ]; then
    echo "Checking Collabora..."
    docker info >/dev/null 2>&1 || { echo "Docker is not running (or set NO_EDITING=1)." >&2; exit 1; }

    # Collabora runs in a container, where 127.0.0.1 is the container itself.
    # The callback address must be one the CONTAINER can route to, which is a
    # different question from the address the browser uses. When serving on
    # loopback we hand Collabora the Docker host alias instead.
    case "$SERVER_HOST" in
        127.0.0.1|localhost|::1) WOPI_HOST_NAME="host.docker.internal" ;;
        *)                       WOPI_HOST_NAME="$SERVER_HOST" ;;
    esac
    # Collabora only accepts WOPI requests from hosts named here, so this must
    # match COLLAB_WOPI_HOST_URL exactly.
    want_alias="http://${WOPI_HOST_NAME}:${PORT}"
    status="$(docker ps -a --filter 'name=^collabora$' --format '{{.Status}}')"

    if [ -n "$status" ]; then
        # Collabora only accepts WOPI requests from hosts named in aliasgroup1,
        # which is baked in at container creation. Reusing a container built for
        # a different address silently rejects every request from this server.
        current_alias="$(docker inspect collabora \
            --format '{{range .Config.Env}}{{println .}}{{end}}' |
            sed -n 's/^aliasgroup1=//p')"
        if [ -n "$current_alias" ] && [ "$current_alias" != "$want_alias" ]; then
            echo "  existing container trusts '$current_alias' but this server is '$want_alias' — recreating it..."
            docker rm -f collabora >/dev/null
            status=""
        fi
    fi

    if [ -z "$status" ]; then
        echo "  starting the Collabora container..."
        # SYS_ADMIN is required: Collabora bind-mounts a jail per open document,
        # and without it the editor hangs on "Connecting... 0%" forever.
        docker run -d --name collabora \
            -p "${COLLABORA_PORT}:9980" \
            --add-host=host.docker.internal:host-gateway \
            --cap-add MKNOD --cap-add SYS_ADMIN \
            -e "aliasgroup1=${want_alias}" \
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
    # 5 minutes: a cold Collabora unpacks its LibreOffice runtime, and on a
    # memory-tight machine that can take minutes before it answers.
    for _ in $(seq 1 100); do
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
    export COLLAB_WOPI_HOST_URL="$want_alias"
else
    echo "Editing disabled: the editor page will say so."
fi

echo
echo "  Open:  http://${SERVER_HOST}:${PORT}"
if [ -z "${NO_EDITING:-}" ]; then
    echo "  Editor at http://${SERVER_HOST}:${COLLABORA_PORT} (must be reachable from your browser)"
    echo "  Collabora calls back to ${want_alias} (must be reachable from the container)"
fi
echo
# 0.0.0.0 so other machines on the LAN can reach it.
UVICORN_ARGS="--host 0.0.0.0 --port $PORT"

if [ -z "${NO_RELOAD:-}" ]; then
    # Pick up code changes without a restart. Without this a long-running server
    # quietly serves whatever it was started with, and a feature added since
    # looks broken - a new route answers 404 rather than doing nothing visible.
    #
    # Scoped to app/ deliberately: watching the working directory would also
    # watch the SQLite database and the blob store, so every commit a user makes
    # would restart the server underneath them.
    UVICORN_ARGS="$UVICORN_ARGS --reload --reload-dir app"
    echo "  Watching app/ for changes (set NO_RELOAD=1 to disable)"
    echo
fi

# shellcheck disable=SC2086  # deliberate word splitting of the argument list
exec "$PYTHON" -m uvicorn app.main:app $UVICORN_ARGS
