#!/bin/sh
# Shared entrypoint for api / realtime / worker containers:
# run migrations before the process starts, so a fresh server or an
# upgraded image converges on the current schema automatically.
# `manage.py migrate` is the core-override command that serializes
# concurrent migrators with a PostgreSQL advisory lock, so api / realtime /
# worker starting at the same time cannot race on the schema.
set -e

echo "[entrypoint] running migrations..."
python manage.py migrate --noinput

echo "[entrypoint] collecting static files..."
python manage.py collectstatic --noinput >/dev/null 2>&1 || true

echo "[entrypoint] starting: $@"
exec "$@"
