#!/usr/bin/env bash
# Browser check of the hint under "Authentication" of the pack source form: the server renders it
# (pack/partials/source_auth_hint.html, GET /packs/sources/auth-hint) and the form swaps it in
# when the Repository URL or the authentication changes (no hint
# built in JavaScript). Nothing is saved. Run by tests/ui/run.sh
# (`make ui-check scenario=pack-source-hint`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

# hint_is <description> <js boolean on the hint element h>: waits for the swap.
hint_is() {
  local expr="(() => { const h = document.querySelector('#source-auth-hint'); return !!h && ($2); })()"
  ab wait --fn "$expr" >/dev/null 2>&1 || true
  check "$1" "$expr"
}

login alice

echo "-- the hint follows the URL and the authentication"
ab open "$UI_BASE_URL/packs/sources/new" >/dev/null
ab wait --load networkidle >/dev/null 2>&1 || true
hint_is "the first hint is rendered by the server" "h.textContent.includes('read-only token')"
ab fill "#id_url" "git@git.example.com:group/repo.git" >/dev/null
hint_is "a GitLab URL links to its deploy tokens" \
  "h.querySelector('a')?.href === 'https://git.example.com/group/repo/-/settings/repository#js-deploy-tokens'"
ab click "input[name=auth][value=ssh_key]" >/dev/null
hint_is "SSH links to its deploy keys" \
  "!!h.querySelector('a')?.href.endsWith('#js-deploy-keys-settings')"
ab fill "#id_url" "https://github.com/me/repo" >/dev/null
hint_is "a GitHub URL links to its own deploy key page" \
  "h.querySelector('a')?.href === 'https://github.com/me/repo/settings/keys/new'"
check "the hint is swapped again after a swap" \
  "document.querySelectorAll('#source-auth-hint').length === 1"
ab click "input[name=auth][value=none]" >/dev/null
hint_is "a public repository needs nothing" \
  "h.textContent.includes('nothing to create')"
screenshot pack-source-hint.png
