#!/bin/sh
# Entrypoint of the NetStudio image: wait for PostgreSQL, then, unless
# NETSTUDIO_SETUP=false, apply the migrations and collect the static files, then run the
# command (gunicorn by default; celery for the celery and celery-beat services).
#
# Only the web service does the setup: celery and celery-beat set NETSTUDIO_SETUP=false and
# start once web is healthy, so two containers never migrate at the same time.
set -eu

DB_WAIT_SECONDS="${DB_WAIT_SECONDS:-60}"
export DB_WAIT_SECONDS

echo "entrypoint: waiting for PostgreSQL at ${DB_HOST:?}:${DB_PORT:?} (${DB_WAIT_SECONDS} s max)"
python - <<'EOF'
import os
import sys
import time

import psycopg

deadline = time.monotonic() + int(os.environ["DB_WAIT_SECONDS"])
while True:
    try:
        psycopg.connect(
            dbname=os.environ["DB_NAME"],
            user=os.environ["DB_USER"],
            password=os.environ["DB_PASSWORD"],
            host=os.environ["DB_HOST"],
            port=os.environ["DB_PORT"],
            connect_timeout=3,
        ).close()
        break
    except psycopg.OperationalError as exc:
        if time.monotonic() > deadline:
            sys.exit(f"entrypoint: PostgreSQL unreachable: {exc}")
        time.sleep(1)
EOF

case "${NETSTUDIO_SETUP:-true}" in
    false | 0 | no | off) ;;
    *)
        python manage.py migrate --noinput
        python manage.py collectstatic --noinput --verbosity 0
        # Archives of the image volume that no image names (a database recreated): back in the
        # library instead of pulled again.
        python manage.py adopt_image_archives
        ;;
esac

exec "$@"
