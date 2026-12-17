#!/usr/bin/env bash
# Browser check of the steps editor (static/js/steps-editor.js) and what the server does for it:
# - the live check (POST /packs/steps-check, views/steps_check.py): a step that the save would
#   refuse shows the server's problem on its card, and the problem goes once it is fixed;
# - the arguments of a command, the content type of a pack file and the values to insert are the
#   server's;
# - the settings of a stack are rows of a Django formset (stack/partials/settings_rows.html):
#   added and removed in the page (form-rows.js), saved by the server;
# - the files no step sends (pack page) and the "Values for the steps" panel (stack page) are
#   server partials posted again after each change;
# A pack (with one file) and a stack are made for the run and deleted at the end. Run by
# tests/ui/run.sh (`make ui-check scenario=steps-editor`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-steps-editor-$$"
PACK=$(manage "
from apps.catalog.models import Pack, Stack
from apps.catalog.services import packs
pack = packs.save_pack(Pack(name='$NAME'))
pack.for_stacks.set(Stack.objects.all()[:1])
packs.put_file(pack, 'models/demo.tar.gz', b'x')
print(pack.pk)")
[[ "$PACK" =~ ^[0-9]+$ ]] || { echo "  FAIL: pack not created ($PACK)" >&2; exit 1; }
STACK=$(manage "
from apps.catalog.tests.test_stacks import make_stack
print(make_stack('$NAME').pk)")
[[ "$STACK" =~ ^[0-9]+$ ]] || { echo "  FAIL: stack not created ($STACK)" >&2; exit 1; }
cleanup() {
  manage "from apps.catalog.models import Pack, Stack; Pack.objects.filter(pk=$PACK).delete(); Stack.objects.filter(name='$NAME').delete()" >/dev/null
}
trap cleanup EXIT

until_true() { ab wait --fn "$1" >/dev/null 2>&1 || true; }
# save_stack: submits the stack form and waits for the page the save sends back.
save_stack() {
  js "window.seBefore = true; 1" >/dev/null
  press '#stack-form button[type=submit]'
  until_true "!window.seBefore && document.readyState === 'complete'"
}
# press <selector>: clicks it from the page (a line under the sticky top bar cannot take a real
# click without a scroll first).
press() { js "document.querySelector('$1').click(); 1" >/dev/null; }
# card <n>: the card of the top-level step number <n> (1-based).
card() { echo "document.querySelector('.se-list > [data-step-path=\"steps[$(( $1 - 1 ))]\"]')"; }
problems() { echo "(($(card "$1") || {}).querySelector ? ($(card "$1").querySelector('.se-problems') || {}).textContent || '' : '')"; }

login alice

echo "-- the pack page: add a command and an API request"
ab open "$UI_BASE_URL/packs/$PACK/" >/dev/null
until_true "!!document.querySelector('.se-add [data-add=exec]') && !!document.querySelector('#steps-files [data-steps-import]')"
check "the server lists the file no step sends" \
  "!!document.querySelector('#steps-files [data-steps-import=\"models/demo.tar.gz\"][data-content-type=\"application/gzip\"]')"
ab click ".se-add [data-add=exec]" >/dev/null
check "a command card is added, open" "$(card 1).classList.contains('se-open') && $(card 1).dataset.stepType === 'exec'"
until_true "$(problems 1).includes('exec needs a command')"
check "the empty command shows the server's problem on its card" \
  "$(problems 1).includes('exec needs a command') && $(card 1).classList.contains('se-card--bad')"
ab fill '.se-list > [data-step-path="steps[0]"] .se-term-input' "tool user create -p \${secret:pw}" >/dev/null
until_true "($(card 1).querySelector('.se-term-foot') || {}).textContent.includes('5 arguments')"
check "the server cuts the command: 5 arguments, the secret as dots" \
  "$(card 1).querySelector('.se-term-foot').textContent.includes('The container gets 5 arguments') && $(card 1).querySelector('.se-arg--secret').textContent === '••••••••'"
until_true "$(problems 1).includes('exec needs a container')"
check "with a command, the server names the missing container" "$(problems 1).includes('exec needs a container')"
ab fill '.se-list > [data-step-path="steps[0]"] .se-host' "\${node:app}" >/dev/null
until_true "$(problems 1) === ''"
check "fixed, the problem is gone" "$(problems 1) === '' && !$(card 1).classList.contains('se-card--bad')"

ab click ".se-add [data-add=http]" >/dev/null
check "an API request card is added" "$(card 2).dataset.stepType === 'http'"
ab fill ".se-list > [data-step-path=\"steps[1]\"] input[aria-label=Path]" "api/v1/x" >/dev/null
until_true "$(problems 2).includes('starting with /')"
check "a path without / is refused on its card, by the server" "$(problems 2).includes('http needs a path starting with /')"
check "the first card has no problem" "$(problems 1) === ''"
ab fill ".se-list > [data-step-path=\"steps[1]\"] input[aria-label=Path]" "/api/v1/x" >/dev/null
until_true "$(problems 2) === ''"
check "fixed, the problem is gone" "$(problems 2) === ''"
screenshot "steps-check.png"

echo "-- the file of a request takes the content type the server gives it"
ab click '.se-list > [data-step-path="steps[1]"] [data-body-mode=file]' >/dev/null
until_true "!!document.querySelector('.se-file-pick select[name=file] option[value=\"models/demo.tar.gz\"]')"
js "const s = document.querySelector('.se-file-pick select[name=file]'); s.value = 'models/demo.tar.gz'; s.dispatchEvent(new Event('change', { bubbles: true })); 1" >/dev/null
until_true "(document.querySelector('.se-file-pick input[aria-label=\"Content type\"]') || {}).value === 'application/gzip'"
check "the block shows the type of the file" \
  "document.querySelector('.se-file-pick input[aria-label=\"Content type\"]').value === 'application/gzip'"
check "the step stores it" \
  "JSON.parse(document.getElementById('id_steps').value)[1].content_type === 'application/gzip'"
until_true "!document.querySelector('#steps-files [data-steps-import]')"
check "the file is sent by a step: the server lists it no more" "!document.querySelector('#steps-files table')"

echo "-- the values to insert come from the server"
check "the command card is still open" "$(card 1).classList.contains('se-open')"
press '.se-list > [data-step-path="steps[0]"] .se-ins-btn'
check "the menu offers the file of the pack" \
  "[...document.querySelectorAll('.se-pop-i .ns-mono')].some((n) => n.textContent === '\${file:models/demo.tar.gz}')"
check "the fields of a router only show inside a loop" \
  "![...document.querySelectorAll('.se-pop-i .ns-mono')].some((n) => n.textContent.startsWith('\${router:'))"
press '.se-list > [data-step-path="steps[0]"] .se-ins-btn'

echo "-- the settings of a stack: rows added, saved, removed"
settings_of() { manage "from apps.catalog.models import Stack; print(Stack.objects.get(pk=$STACK).instance_settings)"; }
ab open "$UI_BASE_URL/stacks/$STACK/#provisioning" >/dev/null
until_true "!!document.querySelector('[data-row-add=setting-template]') && !document.getElementById('stack-provisioning').hidden"
check "no setting yet" "document.querySelectorAll('[data-setting-row]').length === 0"
press '[data-row-add=setting-template]'
check "a row is added" "document.querySelectorAll('#sf-settings [data-setting-row]').length === 1"
ab fill '#sf-settings [data-setting-row] input[aria-label=Name]' "bgp_as" >/dev/null
ab fill '#sf-settings [data-setting-row] input[aria-label=Default]' "65000" >/dev/null
ab fill '#sf-settings [data-setting-row] input[aria-label=Label]' "AS number" >/dev/null
until_true "!!document.querySelector('#steps-values [data-copy=\"\${setting:bgp_as}\"]')"
check "the values panel of the server shows the setting typed" \
  "!!document.querySelector('#steps-values [data-copy=\"\${setting:bgp_as}\"]')"
check "and the members of the stack" "!!document.querySelector('#steps-values [data-copy=\"\${node:db}\"]')"
save_stack
check "saved, the row comes back from the server" \
  "document.querySelector('[data-setting-row] input[aria-label=Label]').value === 'AS number'"
SAVED=$(settings_of)
if [[ "$SAVED" == *"'bgp_as'"*"'65000'"* ]]; then echo "  pass: the stack stores the setting"; else echo "  FAIL: stored $SAVED" >&2; exit 1; fi
press '[data-setting-row] [data-row-remove]'
check "the row is removed" "document.querySelectorAll('[data-setting-row]').length === 0"
save_stack
check "saved, no row" "!!document.querySelector('[data-row-add=setting-template]') && !document.querySelector('[data-setting-row]')"
SAVED=$(settings_of)
if [ "$SAVED" = "[]" ]; then echo "  pass: removed and saved, the stack declares none"; else echo "  FAIL: stored $SAVED" >&2; exit 1; fi
