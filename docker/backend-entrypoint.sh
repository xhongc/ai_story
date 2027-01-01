#!/bin/sh
set -e

# Migrations are run by the dedicated one-shot `migrate` service, not on every
# container start. Set RUN_MIGRATIONS=1 only for deliberate single-instance use.
if [ "${RUN_MIGRATIONS:-0}" = "1" ]; then
  python /app/backend/manage.py migrate --noinput
fi

exec "$@"
