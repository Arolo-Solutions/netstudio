#!/usr/bin/env bash
# Browser check of the studio rules the server alone checks:
# the studio applies the edit or adds the row as typed, and the error of the server validation
# shows on the field or on the row it concerns; a text the server cannot read stays as typed
# and the save is refused until it is fixed. Run by tests/ui/run.sh
# (`make ui-check scenario=studio-rules`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-rules-$$"
LAB=$(manage "
from apps.accounts.models import User
from apps.hosts.models import Host
from apps.labs.models import Lab
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=Host.objects.order_by('id').first())
print(lab.pk)")
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($LAB)" >&2; exit 1; }
trap 'manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).delete()" >/dev/null' EXIT
STUDIO="$UI_BASE_URL/labs/$LAB/studio"
# shot <file>: a screenshot without the toasts, only when UI_SCREENSHOT_DIR is set.
shot() {
  if [ -z "${UI_SCREENSHOT_DIR:-}" ]; then return; fi
  js "document.querySelectorAll('#notify-container > *').forEach((t) => t.remove())" >/dev/null
  screenshot "$1"
}
# shows <selector>: waits until the validation has answered and <selector> is in the inspector.
shows() {
  ab wait --fn "!studio.validating && !!document.querySelector('#st-props $1')" >/dev/null 2>&1 || true
}
sel() { js "studio.select([[...studio.model.nodes.values()].find((n) => n.name === '$1').uid])" >/dev/null; }
node_of() { echo "studio.model.node([...studio.selection.nodes][0])"; }

login bob
# The browser profile outlives a run: take the studio files as they are now, not from its cache.
js "Promise.all(['js/studio/model.js', 'js/studio/panel.js', 'js/studio/editor.js'].map((f) => fetch('/static/' + f, {cache: 'reload'}))).then(() => true)" >/dev/null
ab open "$STUDIO" >/dev/null
ab wait --fn "window.studio !== undefined" >/dev/null
ROUTER=$(js "document.querySelector('.st-pal-group[data-group=router] [data-template]').dataset.template" | tr -d '"')
APP=$(js "document.querySelector('.st-pal-group[data-group=app] [data-template]').dataset.template" | tr -d '"')
js "studio.addNode('$ROUTER', {x: 0, y: 0}); studio.addNode('$ROUTER', {x: 200, y: 0}); studio.addNode('$APP', {x: 100, y: 160}); true" >/dev/null

echo "-- a node renamed to a taken name: the server error under the name"
sel r2
ab fill "#st-props [data-f=name]" "r1" >/dev/null
ab press Tab >/dev/null
shows "[data-issues=name]"
check "the rename is applied" "[...studio.model.nodes.values()].filter((n) => n.name === 'r1').length === 2"
check "the server error is under the name, the field invalid" "document.querySelector('#st-props [data-issues=name]').textContent.includes('Another node is named r1') && document.querySelector('#st-props [data-f=name]').classList.contains('is-invalid')"
shot "studio-rules-name-taken.png"
ab fill "#st-props [data-f=name]" "r2" >/dev/null
ab press Tab >/dev/null

echo "-- a CPU of 0: applied, the server error under the CPU"
ab fill "#st-props [data-f=cpu]" "0" >/dev/null
ab press Tab >/dev/null
shows "[data-issues=cpu]"
check "CPU 0 is applied and the server error is under it" "$(node_of).cpu === '0' && document.querySelector('#st-props [data-issues=cpu]').textContent.includes('0.01 to 999.99')"
ab fill "#st-props [data-f=cpu]" "1" >/dev/null
ab press Tab >/dev/null

echo "-- a port forward on port 70000: the row is added and shows the server error"
sel app1
ab click "#st-props [data-itab=access]" >/dev/null
ROWS=$(js "document.querySelectorAll('#st-props [data-forward]').length")
ab fill "#st-fw-port" "70000" >/dev/null
ab click "#st-fw-add" >/dev/null
shows "[data-forward]:last-of-type [data-issues^=forwards]"
check "the rule is added" "document.querySelectorAll('#st-props [data-forward]').length === $ROWS + 1 && $(node_of).forwards.some((f) => f.node_port === '70000')"
check "the server error is on its row" "document.querySelector('#st-props [data-forward]:last-of-type [data-issues^=forwards]').textContent.includes('70000 is not a port (1-65535)')"
check "the Access tab is marked in error" "document.querySelector('#st-props [data-itab=access] .st-tab-mark--error') !== null"
shot "studio-rules-forward-port.png"
ab click "#st-props [data-forward]:last-of-type [data-fw-del]" >/dev/null

echo "-- a volume on a relative path: the row is added and shows the server error"
ab click "#st-props [data-itab=volumes]" >/dev/null
VOLS=$(js "document.querySelectorAll('#st-props [data-volume]').length")
ab fill "#st-vol-name" "logs" >/dev/null
ab fill "#st-vol-path" "var/log" >/dev/null
ab click "#st-vol-add" >/dev/null
shows "[data-volume]:last-of-type [data-issues^=volumes]"
check "the volume is added" "document.querySelectorAll('#st-props [data-volume]').length === $VOLS + 1"
check "the server error is on its row" "document.querySelector('#st-props [data-volume]:last-of-type [data-issues^=volumes]').textContent.includes('absolute mount path')"
shot "studio-rules-volume-path.png"

echo "-- the lab summary and the validation box show the server summary"
js "studio.select(); true" >/dev/null
shows ".st-mem"
check "the node counts are the server's" "studio.panel.overview.counts.router === 2 && studio.panel.overview.counts.app === 1 && document.querySelector('#st-props .st-stats').textContent.includes('2routers')"
check "the memory estimate is the server's, every node counted" "studio.panel.overview.memory.estimate_mb === [...studio.model.nodes.values()].reduce((sum, n) => sum + n.memory_mb, 0) && document.querySelector('#st-props .st-mem-txt').textContent.includes('GB estimated')"
ab click "#st-validate" >/dev/null
ab wait --fn "!studio.validating && !!document.querySelector('#st-check [data-check]')" >/dev/null 2>&1 || true
check "the start verdict is the server's: an error to fix before starting" "document.querySelector('#st-check [data-check]').dataset.check === studio.panel.overview.verdict.check && studio.panel.overview.verdict.check === 'errors' && document.querySelector('#st-check .callout b').textContent.includes('to fix before starting')"
check "the counts of the box are the server's" "document.querySelector('#st-check .st-check-counts').textContent.startsWith(studio.panel.overview.errors + ' error')"
shot "studio-rules-verdict.png"
ab click "#st-check [data-check-close]" >/dev/null

echo "-- the Image and Boots with lists of a node are the server's"
sel r1
ab click "#st-props [data-itab=general]" >/dev/null
shows "[data-f=startup]"
check "the image choices are those the server lists for this node" "(() => { const n = $(node_of); const own = studio.panel.overview.image_choices['node:' + n.id]; const shown = [...document.querySelectorAll('#st-props [data-f=image_reference] option')].map((o) => o.value); return !!own && own.length > 0 && own.includes(n.image_reference) && JSON.stringify(shown) === JSON.stringify(own); })()"
check "Boots with shows the choices of the server, with their labels" "(() => { const t = studio.model.template($(node_of).template); const shown = [...document.querySelectorAll('#st-props [data-f=startup] option')].map((o) => o.textContent); return JSON.stringify(shown) === JSON.stringify(t.startup.options.map((o) => o.label)) && shown.includes('Template default'); })()"
ab click "#st-props [data-itab=network]" >/dev/null
check "the faceplate has one port per interface the server names" "document.querySelectorAll('#st-props .st-port').length === studio.model.template($(node_of).template).interfaces.length"
shot "studio-rules-lists.png"

echo "-- text the server cannot read: kept as typed, the error on its field, the save refused"
sel r1
ab click "#st-props [data-itab=general]" >/dev/null
ab fill "#st-props [data-f=cpu]" "abc" >/dev/null
ab press Tab >/dev/null
shows "[data-issues=cpu]"
check "CPU abc: the server error under the CPU, the value kept" "document.querySelector('#st-props [data-issues=cpu]').textContent.includes('CPU: enter a number') && document.querySelector('#st-props [data-f=cpu]').value === 'abc' && document.querySelector('#st-props [data-f=cpu]').classList.contains('is-invalid')"
js "document.querySelector('#st-props [data-f=env]').closest('details').open = true" >/dev/null
ab fill "#st-props [data-f=env]" "GOOD=1
noequals" >/dev/null
ab press Tab >/dev/null
shows "[data-issues=env]"
check "an env line without = : the server error under the environment, the lines kept" "document.querySelector('#st-props [data-issues=env]').textContent.includes('\"noequals\" is not KEY=value') && document.querySelector('#st-props [data-f=env]').value.includes('noequals')"
js "document.querySelector('#st-props [data-section=advanced]').open = true" >/dev/null
ab fill "#st-props [data-f=stages]" "r2" >/dev/null
ab press Tab >/dev/null
shows "[data-issues=stages]"
check "a wait-for line that is not node:stage: the server error under Wait for" "document.querySelector('#st-props [data-issues=stages]').textContent.includes('is not node:stage') && document.querySelector('#st-props [data-f=stages]').value === 'r2'"
shot "studio-rules-text-fields.png"
ab press Control+s >/dev/null
ab wait --fn "!studio.saving" >/dev/null
check "the save is refused (422) while a text cannot be read, nothing stored" "studio.dirty && document.getElementById('notify-container').textContent.includes('Not saved') && document.querySelector('#st-props [data-f=cpu]').value === 'abc'"
STORED=$(manage "from apps.labs.models import Lab; print(Lab.objects.get(pk=$LAB).nodes.count())")
if [ "$STORED" = "0" ]; then echo "  pass: nothing stored"; else echo "  FAIL: $STORED nodes stored" >&2; exit 1; fi
ab fill "#st-props [data-f=cpu]" "1,5" >/dev/null
ab press Tab >/dev/null
ab fill "#st-props [data-f=env]" "GOOD=1
OTHER=2" >/dev/null
ab press Tab >/dev/null
ab fill "#st-props [data-f=stages]" "r2:healthy" >/dev/null
ab press Tab >/dev/null
ab wait --fn "!studio.validating" >/dev/null
check "fixed: the errors are gone" "!document.querySelector('#st-props [data-issues=cpu]') && !document.querySelector('#st-props [data-issues=env]') && ![...document.querySelectorAll('#st-props [data-issues=stages]')].some((e) => e.textContent.includes('node:stage'))"
ab press Control+s >/dev/null
ab wait --fn "!studio.dirty && !studio.saving" >/dev/null
DB=$(manage "from apps.labs.models import Lab; n = Lab.objects.get(pk=$LAB).nodes.get(name='r1'); print(n.cpu, sorted(n.env.items()), n.stages)")
if [ "$DB" = "1.50 [('GOOD', '1'), ('OTHER', '2')] {'create': {'wait-for': [{'node': 'r2', 'stage': 'healthy'}]}}" ]; then
  echo "  pass: saved as read by the server: $DB"
else
  echo "  FAIL: stored: $DB" >&2; exit 1
fi
