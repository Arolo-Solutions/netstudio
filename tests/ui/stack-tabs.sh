#!/usr/bin/env bash
# Browser check of the tabs of the stack page: after a refused save (422) the server marks the tabs
# that hold an error (`.has-error`) and names the first one (`data-first-tab`,
# StackForm.error_tabs), which opens; stack-tabs.js only switches the tabs. Nothing is saved
# (no vendor). Run by tests/ui/run.sh (`make ui-check scenario=stack-tabs`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

# shown <tab>: the panels of <tab> show, the others are hidden, its button is on.
shown() {
  echo "[...document.querySelectorAll('[data-tab]')].every((p) => p.hidden === (p.dataset.tab !== '$1')) && document.querySelector('[data-tab-target=$1]').classList.contains('on')"
}
marked() { echo "[...document.querySelectorAll('.sf-tab.has-error')].map((b) => b.dataset.tabTarget).join(' ')"; }

login alice

echo "-- a new stack: no tab marked, Identity first"
ab open "$UI_BASE_URL/stacks/new" >/dev/null
ab wait --fn "!document.getElementById('stack-tabs').hidden" >/dev/null 2>&1 || true
check "no tab is marked" "$(marked) === ''"
check "Identity shows" "$(shown identity)"

echo "-- a refused save opens the first tab with an error"
ab fill "#id_name" "ui-stack-tabs-$$" >/dev/null
ab fill "#id_vendor" "" >/dev/null
ab click "#stack-form button[type=submit]" >/dev/null
ab wait --fn "!!document.querySelector('#stack-form .callout--danger') && !document.getElementById('stack-tabs').hidden" >/dev/null 2>&1 || true
check "the page says the stack was not saved" \
  "document.querySelector('#stack-form .callout--danger').textContent.includes('not saved')"
check "Identity (no vendor) and Members (no key) are marked" "$(marked) === 'identity members'"
check "the first one, Identity, shows" "$(shown identity)"
ab click "[data-tab-target=members]" >/dev/null
check "a click on Members shows it (tabs switch in the page)" "$(shown members)"
check "the marks stay" "$(marked) === 'identity members'"
screenshot "stack-tabs.png"
SAVED=$(manage "from apps.catalog.models import Stack; print(Stack.objects.filter(name='ui-stack-tabs-$$').count())")
if [ "$SAVED" = "0" ]; then echo "  pass: nothing was saved"; else echo "  FAIL: the stack was saved" >&2; exit 1; fi
