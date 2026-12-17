# shellcheck shell=bash
# Helpers of the UI scenarios, sourced by tests/ui/<scenario>.sh.
# UI_BASE_URL and AGENT_BROWSER_SESSION are set by tests/ui/run.sh.

ab() { agent-browser "$@"; }

# js <expr>: evaluates <expr> in the page and prints the last line of the result.
js() { agent-browser eval "$1" 2>&1 | tail -1; }

# check <description> <js boolean expression>: prints pass, or FAIL and returns 1.
check() {
  local out
  out=$(agent-browser eval "!!($2)" 2>&1 | tail -1)
  if [ "$out" = "true" ]; then
    echo "  pass: $1"
  else
    echo "  FAIL: $1 (got: $out)" >&2
    return 1
  fi
}

# manage <python>: runs <python> in `manage.py shell` and prints its output.
manage() { uv run python manage.py shell -c "$1" 2>/dev/null | tail -1; }

# login <username>: signs in with the demo password of seed_demo (ModelBackend).
login() {
  ab set viewport 1440 900 >/dev/null
  # A scenario run after another starts signed out: /login/ sends a signed-in user on.
  ab cookies clear >/dev/null 2>&1 || true
  ab open "$UI_BASE_URL/login/" >/dev/null
  ab fill "#id_username" "$1" >/dev/null
  ab fill "#id_password" "netstudio-demo" >/dev/null
  ab click "button[type=submit]" >/dev/null
  ab wait --load networkidle >/dev/null 2>&1 || true
  check "signed in as $1" "!location.pathname.startsWith('/login/')"
}

# escape: presses Escape. Not `ab press Escape`: in agent-browser 0.28 it leaves the page
# hidden (document.visibilityState "hidden": its timers run late, polling stops); a keydown and
# a keyup send the same key event and keep the page visible.
escape() {
  ab keydown Escape >/dev/null
  ab keyup Escape >/dev/null
}

# screenshot [--full] <file>: saves the page to $UI_SCREENSHOT_DIR/<file> (--full: the whole
# page), only when UI_SCREENSHOT_DIR is set. A screenshot never fails nor blocks a scenario: agent-browser can hang on it ("os error
# 35"), so each try is cut after 20 s, a second try follows, then a note and the scenario goes on.
screenshot() {
  if [ -z "${UI_SCREENSHOT_DIR:-}" ]; then return 0; fi
  # Arrays that may be empty, read with ${a[@]+...}: the bash 3.2 of macOS calls them unbound.
  local flags=() limit=() _
  if [ "$1" = "--full" ]; then flags=(--full); shift; fi
  if command -v timeout >/dev/null; then limit=(timeout 20); fi
  for _ in 1 2; do
    if ${limit[@]+"${limit[@]}"} agent-browser screenshot ${flags[@]+"${flags[@]}"} \
      "$UI_SCREENSHOT_DIR/$1" >/dev/null 2>&1; then
      return 0
    fi
  done
  echo "  note: screenshot $1 not taken" >&2
}

# click_at <x> <y>: a real mouse click at viewport coordinates.
click_at() {
  ab mouse move "$1" "$2" >/dev/null
  ab mouse down left >/dev/null
  ab mouse up left >/dev/null
}

# drag_to <x1> <y1> <x2> <y2>: a real mouse drag, in a few steps.
drag_to() {
  ab mouse move "$1" "$2" >/dev/null
  ab mouse down left >/dev/null
  local i
  for i in 1 2 3 4; do
    ab mouse move "$(( $1 + ($3 - $1) * i / 4 ))" "$(( $2 + ($4 - $2) * i / 4 ))" >/dev/null
  done
  ab mouse up left >/dev/null
}
