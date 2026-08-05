#!/bin/sh
# Apply migrations before serving.
#
# SQLite pilots create their schema on startup, but a Postgres deployment must
# not: two workers racing to CREATE TABLE is exactly the kind of failure that
# only shows up in production. Alembic is the single source of truth there.
set -e

case "${COLLAB_DATABASE_URL}" in
  sqlite*|"")
    echo "SQLite database — schema is created on startup."
    ;;
  *)
    echo "Applying database migrations…"
    alembic upgrade head
    ;;
esac

exec uvicorn app.main:app \
  --host "${COLLAB_HOST:-0.0.0.0}" \
  --port "${COLLAB_PORT:-8000}" \
  --forwarded-allow-ips '*' \
  --proxy-headers
