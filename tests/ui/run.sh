#!/usr/bin/env bash
# UI scenarios: runs tests/ui/<scenario>.sh with agent-browser against the dev
# server of this slot (`make ui-check`, or `make ui-check scenario=studio`).
#
# Uses the server already listening on WEB_PORT (`make run`), or starts `runserver` for the run
# and stops it at the end. Loads the demo data first (`seed_demo`, idempotent, DEBUG only): the
# scenarios sign in with its users. Each scenario creates and deletes its own lab.
set -euo pipefail

cd "$(dirname "$0")/../.."
PORT="${WEB_PORT:-800${DEV_SLOT:-0}}"
export UI_BASE_URL="http://127.0.0.1:${PORT}"
export AGENT_BROWSER_SESSION="netstudio-ui-s${DEV_SLOT:-0}"

server=""
cleanup() {
  agent-browser close >/dev/null 2>&1 || true
  if [ -n "$server" ]; then kill "$server" 2>/dev/null || true; fi
}
trap cleanup EXIT

if ! curl -fs -o /dev/null "$UI_BASE_URL/health/"; then
  mkdir -p var
  uv run python manage.py runserver "127.0.0.1:${PORT}" --noreload >var/ui-runserver.log 2>&1 &
  server=$!
  curl -fs -o /dev/null --retry 60 --retry-connrefused --retry-delay 1 "$UI_BASE_URL/health/" || {
    echo "runserver did not start, see var/ui-runserver.log" >&2
    exit 1
  }
fi

uv run python manage.py seed_demo >/dev/null

scenarios=()
if [ $# -gt 0 ]; then
  for name in "$@"; do scenarios+=("tests/ui/${name%.sh}.sh"); done
else
  for file in tests/ui/*.sh; do
    case "$(basename "$file")" in run.sh | lib.sh) ;; *) scenarios+=("$file") ;; esac
  done
fi

failed=0
for scenario in "${scenarios[@]}"; do
  echo "== $scenario"
  if bash "$scenario"; then echo "ok   $scenario"; else echo "FAIL $scenario"; failed=1; fi
done
exit "$failed"
