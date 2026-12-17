#!/usr/bin/env bash
# Smoke test of the production image and stack: build the image, start
# docker-compose.yml under its own project, check it through Caddy, then remove it all
# (stack, volumes and the smoke image).
#
#   tests/deploy/smoke.sh          (or: make prod-smoke)
#   KEEP=1 tests/deploy/smoke.sh   keeps the stack running for a look; remove it with
#                                  docker compose -p netstudio-s<slot>-prod down -v
#                                  and docker image rm netstudio-s<slot>:smoke
#
# Project netstudio-s<DEV_SLOT>-prod, Caddy on 127.0.0.1:808<slot> (HTTP) and
# 127.0.0.1:844<slot> (HTTPS, unused), image netstudio-s<slot>:smoke: nothing is shared with
# another slot (one slot per clone, DEV_SLOT 0-9). Throwaway secrets, generated for each run.
set -euo pipefail

cd "$(dirname "$0")/../.."
# Compose prefers the shell environment to --env-file for the ${...} of docker-compose.yml:
# drop what `make` exports from the dev .env (DB_PASSWORD...), the env file below decides.
unset DB_NAME DB_USER DB_PASSWORD NETSTUDIO_IMAGE NETSTUDIO_ENV_FILE NETSTUDIO_SITE_ADDRESS \
    NETSTUDIO_HTTP_PUBLISH NETSTUDIO_HTTPS_PUBLISH
# The slot comes from the environment (make exports it) or from .env; never guessed, so that
# a run never takes another clone's project name.
slot="${DEV_SLOT:-$(sed -n 's/^DEV_SLOT=\([0-9]\)$/\1/p' .env 2>/dev/null | tail -1)}"
case "$slot" in [0-9]) ;; *) echo "DEV_SLOT unknown: set it in .env (0-9)" >&2; exit 2 ;; esac
project="netstudio-s${slot}-prod"
image="netstudio-s${slot}:smoke"
port="808${slot}"
base="http://127.0.0.1:${port}"
work="$(mktemp -d)"
env_file="${work}/netstudio.env"
version="$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -1)"
compose=(docker compose -f docker-compose.yml -p "$project" --env-file "$env_file")

step() { printf '\n== %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
ok() { printf 'ok   %s\n' "$*"; }

cleanup() {
    status=$?
    if [ "$status" -ne 0 ] && [ -f "$env_file" ]; then
        "${compose[@]}" ps -a || true
        "${compose[@]}" logs --tail 40 web celery celery-beat caddy || true
    fi
    if [ "${KEEP:-0}" = 1 ]; then
        echo "KEEP=1: stack $project left running on $base (env file $env_file)"
    elif [ -f "$env_file" ]; then
        "${compose[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
    fi
    if [ "${KEEP:-0}" != 1 ]; then
        docker image rm "$image" >/dev/null 2>&1 || true
        rm -rf "$work"
    fi
    exit "$status"
}
trap cleanup EXIT

step "build $image (NetStudio $version)"
docker build -t "$image" .

secret_key="$(python3 -c 'import secrets; print(secrets.token_urlsafe(50))')"
fernet_key="$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
db_password="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
cat >"$env_file" <<EOF
NETSTUDIO_IMAGE=$image
NETSTUDIO_ENV_FILE=$env_file
NETSTUDIO_SITE_ADDRESS=:80
NETSTUDIO_HTTP_PUBLISH=127.0.0.1:$port
NETSTUDIO_HTTPS_PUBLISH=127.0.0.1:844${slot}
SECRET_KEY=$secret_key
DEBUG=false
ALLOWED_HOSTS=127.0.0.1,localhost
NETSTUDIO_PUBLIC_URL=$base
FIELD_ENCRYPTION_KEY=$fernet_key
DB_NAME=netstudio
DB_USER=netstudio
DB_PASSWORD=$db_password
GUNICORN_WORKERS=2
EOF

step "start $project"
"${compose[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
"${compose[@]}" up -d --wait --wait-timeout 240 --pull never
"${compose[@]}" ps --format '{{.Service}} {{.State}} {{.Health}}'
for service in db redis web celery celery-beat caddy; do
    "${compose[@]}" ps --status running --services | grep -qx "$service" ||
        fail "$service is not running"
done
ok "db, redis, web, celery, celery-beat and caddy running"

step "checks through Caddy on $base"
code="$(curl -s -o "$work/health" -w '%{http_code}' "$base/health/")"
[ "$code" = 200 ] || fail "/health/ answered $code: $(cat "$work/health")"
grep -q '"status": "ok"' "$work/health" || fail "/health/ body: $(cat "$work/health")"
ok "/health/ 200 $(cat "$work/health")"

curl -s -D "$work/static.h" -o /dev/null "$base/static/css/bootstrap.css"
head -1 "$work/static.h" | grep -q ' 200' || fail "static file: $(head -1 "$work/static.h")"
grep -qi '^x-frame-options' "$work/static.h" && fail "static file answered by Django"
ok "/static/css/bootstrap.css 200, served by Caddy"

code="$(curl -s -o "$work/protected" -w '%{http_code}' "$base/_protected/images/x.tar")"
[ "$code" = 404 ] && [ ! -s "$work/protected" ] ||
    fail "/_protected/ answered $code with $(wc -c <"$work/protected") bytes"
ok "/_protected/images/x.tar 404 from Caddy (empty body, never proxied)"

curl -sf -o "$work/daemon.sh" "$base/install/daemon.sh" || fail "/install/daemon.sh"
grep -q "$base" "$work/daemon.sh" || fail "daemon.sh does not point at $base"
ok "/install/daemon.sh 200, points at $base"

for arch in amd64 arm64; do
    curl -sf -o "$work/sum" "$base/install/netstudio-daemon-linux-$arch.sha256" ||
        fail "/install/netstudio-daemon-linux-$arch.sha256"
    curl -sf -o "$work/netstudio-daemon-linux-$arch" "$base/install/netstudio-daemon-linux-$arch" ||
        fail "/install/netstudio-daemon-linux-$arch"
    (cd "$work" && shasum -a 256 -c sum >/dev/null) || fail "checksum of the $arch daemon"
    ok "daemon linux/$arch: $(wc -c <"$work/netstudio-daemon-linux-$arch" | tr -d ' ') bytes, checksum ok"
done

step "X-Accel image download (daemon credential, Range)"
fixture="$("${compose[@]}" exec -T web python manage.py shell -c "$(cat tests/deploy/xaccel_fixture.py)" | tail -1)"
# The fixture prints one JSON line: one value per line for read.
{ read -r auth; read -r image_id; read -r size; read -r sha; } < <(python3 -c '
import json, sys
d = json.loads(sys.argv[1])
print(d["authorization"], d["image"], d["size"], d["sha256"], sep="\n")' "$fixture")
url="$base/daemon/v1/images/$image_id/archive"
code="$(curl -s -o /dev/null -w '%{http_code}' "$url")"
[ "$code" = 401 ] || fail "archive without a credential answered $code"
ok "archive without a credential: 401"
curl -s -D "$work/full.h" -o "$work/archive" -H "Authorization: $auth" "$url"
head -1 "$work/full.h" | grep -q ' 200' || fail "archive: $(head -1 "$work/full.h")"
[ "$(shasum -a 256 "$work/archive" | cut -d' ' -f1)" = "$sha" ] || fail "archive checksum"
grep -qi '^etag' "$work/full.h" || fail "archive answer has no ETag (not Caddy file_server)"
grep -qi '^x-accel-redirect' "$work/full.h" && fail "X-Accel-Redirect leaked to the client"
ok "archive 200, $size bytes, sha256 ok, ETag from Caddy, no X-Accel-Redirect header"
curl -s -D "$work/range.h" -o "$work/part" -H "Authorization: $auth" -H "Range: bytes=1000-1999" "$url"
head -1 "$work/range.h" | grep -q ' 206' || fail "range: $(head -1 "$work/range.h")"
cmp -s "$work/part" <(tail -c +1001 "$work/archive" | head -c 1000) || fail "range bytes"
ok "Range bytes=1000-1999: 206, 1000 bytes match"

step "inside the image"
uid="$("${compose[@]}" exec -T web id -u)"
[ "$uid" != 0 ] || fail "web runs as root"
ok "web runs as uid $uid"
for tool in "skopeo --version" "git --version" "ssh -V"; do
    # shellcheck disable=SC2086 # the tool and its flag, split on purpose
    out="$("${compose[@]}" exec -T web $tool 2>&1)" || fail "$tool"
    ok "$out"
done
machine="$("${compose[@]}" exec -T web uname -m)"
case "$machine" in x86_64) arch=amd64 ;; aarch64) arch=arm64 ;; *) fail "arch $machine" ;; esac
daemon_version="$("${compose[@]}" exec -T web /srv/daemon/netstudio-daemon-linux-$arch version)"
echo "$daemon_version" | grep -q "$version" || fail "daemon version: $daemon_version"
ok "netstudio-daemon version: $daemon_version"
pong="$("${compose[@]}" exec -T celery celery -A config inspect ping --timeout 10 2>&1)" ||
    fail "celery ping: $pong"
ok "celery worker answers ping"

printf '\nprod-smoke: OK\n'
