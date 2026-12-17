#!/usr/bin/env bash
# Browser scenario of the studio inspector in its states: the lab summary,
# a node (General, Network with the faceplate, Access, Volumes for an app), a link, the
# validation of the server shown on the elements, and the locked studio of a running lab where
# only the port forwards change. Run by tests/ui/run.sh (`make ui-check scenario=inspector`).
# The canvas gestures themselves are tests/ui/studio.sh: nodes are added here with the
# editor API.
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-inspector-$$"
LAB=$(manage "
from apps.accounts.models import User
from apps.hosts.models import Host
from apps.labs.models import Lab
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=Host.objects.order_by('id').first())
print(lab.pk)")
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($LAB)" >&2; exit 1; }
trap 'manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).delete()" >/dev/null' EXIT
STUDIO="$UI_BASE_URL/labs/$LAB/studio"
# shot <file>: a screenshot without the toasts of the earlier steps, when UI_SCREENSHOT_DIR is set.
shot() {
  if [ -z "${UI_SCREENSHOT_DIR:-}" ]; then return; fi
  js "document.querySelectorAll('#notify-container > *').forEach((t) => t.remove())" >/dev/null
  screenshot "$1"
}
# wait_validated: the server validation asked after an edit has answered.
wait_validated() { ab wait --fn "!studio.validating" >/dev/null; }
open_studio() {
  ab open "$STUDIO" >/dev/null
  ab wait --fn "window.studio !== undefined" >/dev/null
}
# sel <node name>: select that node with the editor.
sel() { js "studio.select([[...studio.model.nodes.values()].find((n) => n.name === '$1').uid])" >/dev/null; }

login bob
open_studio
ROUTER=$(js "document.querySelector('.st-pal-group[data-group=router] [data-template]').dataset.template" | tr -d '"')
APP=$(js "document.querySelector('.st-pal-group[data-group=app] [data-template]').dataset.template" | tr -d '"')

# Two routers and an app, r1 cabled to r2 (Shift + click r1, then r2).
js "studio.addNode('$ROUTER', {x: 0, y: 0}); studio.addNode('$ROUTER', {x: 200, y: 0}); studio.addNode('$APP', {x: 100, y: 160}); true" >/dev/null
js "(() => { const [a, b] = [...studio.model.nodes.keys()]; studio.startLink(a); studio.linkClick(b); return true; })()" >/dev/null
js "studio.select(); studio.map.fitToView({animate: false}); true" >/dev/null
wait_validated

# Lab summary (nothing selected).
check "summary: counts, validation, memory and management network" "document.querySelectorAll('#st-props .st-stat').length === 4 && [...document.querySelectorAll('#st-props .st-group-head h3')].map((h) => h.textContent).join() === 'Validation,Memory,Management network'"
check "summary: the 3 nodes on the management network, addresses at start" "document.querySelectorAll('#st-props .st-iplist li').length === 3 && document.querySelector('#st-props .st-iplist .st-ip').textContent === 'at start'"
check "summary: the server warns that app1 has no link" "[...document.querySelectorAll('#st-props .st-issue--warning')].some((b) => b.textContent.includes('app1') && b.textContent.includes('no link'))"
check "app1 is drawn amber on the canvas (warning)" "studio.drawnStatus.get('n:' + [...studio.model.nodes.values()].find((n) => n.name === 'app1').uid) === 'degraded'"
js "[...document.querySelectorAll('#st-props .st-issue--warning')].find((b) => b.textContent.includes('app1') && b.textContent.includes('no link')).click()" >/dev/null
check "a click on the issue selects app1" "document.querySelector('#st-props [data-f=name]').value === 'app1'"
js "studio.select()" >/dev/null
ab click "#st-props [data-lab=mgmt_outbound]" >/dev/null
check "outbound access switched off" "studio.model.lab.mgmt_outbound === false && studio.dirty"
shot "inspector-summary.png"

# Node, General: rename r2 to r1, the server answers on the name and the canvas turns red.
sel r2
check "node: General, Network, Access tabs; a router has no Volumes tab" "[...document.querySelectorAll('#st-props [data-itab]')].map((b) => b.dataset.itab).join() === 'general,network,access'"
check "node: image and boot choice offered" "document.querySelector('#st-props [data-f=image_reference]').options.length >= 1 && document.querySelector('#st-props [data-f=startup]').value === 'latest'"
ab fill "#st-props [data-f=name]" "r1" >/dev/null
ab press Tab >/dev/null
wait_validated
check "duplicate name: the error under the name, the field invalid" "document.querySelector('#st-props [data-issues=name]').textContent.includes('Another node is named r1') && document.querySelector('#st-props [data-f=name]').classList.contains('is-invalid')"
check "both nodes named r1 are drawn red" "[...studio.model.nodes.values()].filter((n) => n.name === 'r1').every((n) => studio.drawnStatus.get('n:' + n.uid) === 'down')"
check "the canvas label follows the name" "[...document.querySelectorAll('#st-canvas .netmap-device text')].filter((t) => t.textContent === 'r1').length === 2"
shot "inspector-node-error.png"
ab fill "#st-props [data-f=name]" "r2" >/dev/null
ab press Tab >/dev/null
ab fill "#st-props [data-f=cpu]" "two" >/dev/null
ab press Tab >/dev/null
wait_validated
check "a CPU that is not a number is kept as typed, the server error under it" "studio.model.nodes.get([...studio.selection.nodes][0]).cpu === 'two' && document.querySelector('#st-props [data-issues=cpu]').textContent.includes('enter a number')"
ab fill "#st-props [data-f=cpu]" "2" >/dev/null
ab press Tab >/dev/null
ab fill "#st-props [data-f=memory_mb]" "2" >/dev/null
ab press Tab >/dev/null
check "memory typed in GB, stored in MB" "studio.model.nodes.get([...studio.selection.nodes][0]).memory_mb === 2048"
ab fill "#st-props [data-f=label]" "edge" >/dev/null
ab press Tab >/dev/null
check "the label shows on the canvas after the name" "[...document.querySelectorAll('#st-canvas .netmap-device text')].some((t) => t.textContent === 'r2 · edge')"
wait_validated
check "the error is gone with the rename" "!document.querySelector('#st-props [data-issues=name]') && studio.panel.issues.errors.length === 0"

# Node, Network: the faceplate, a cabled port opens its link.
ab click "#st-props [data-itab=network]" >/dev/null
check "faceplate: one port per interface, 1 cabled" "document.querySelectorAll('#st-props .st-port').length === studio.model.interfaces(studio.model.node([...studio.selection.nodes][0])).length && document.querySelectorAll('#st-props .st-port.is-used').length === 1"
check "routers stay on the management network" "!document.querySelector('#st-props [data-f=mgmt_on]') && document.querySelector('#st-props .st-ip--big').textContent === 'allocated at start'"
shot "inspector-node.png"
ab click "#st-props .st-port.is-used" >/dev/null
check "a cabled port selects its link" "studio.selection.links.size === 1 && document.querySelector('#st-props .st-cable') !== null"

# Link: change an interface, the MTU.
IF2=$(js "document.querySelectorAll('#st-props [data-lf=a_interface] option')[1].value" | tr -d '"')
ab select "#st-props [data-lf=a_interface]" "$IF2" >/dev/null
check "the interface changes in the model and on the canvas" "(() => { const l = studio.model.link([...studio.selection.links][0]); return l.a_interface === '$IF2' && [...document.querySelectorAll('#st-canvas .netmap-link text, #st-canvas text')].some((t) => t.textContent === '$IF2'); })()"
ab fill "#st-props [data-lf=mtu]" "abc" >/dev/null
ab press Tab >/dev/null
wait_validated
check "an MTU that is not a number is kept as typed, the server error under it" "studio.model.link([...studio.selection.links][0]).mtu === 'abc' && document.querySelector('#st-props [data-issues=mtu]').textContent.includes('enter a number')"
ab fill "#st-props [data-lf=mtu]" "100" >/dev/null
ab press Tab >/dev/null
wait_validated
check "an MTU out of range: the server error under the MTU" "document.querySelector('#st-props [data-issues=mtu]') && document.querySelector('#st-props [data-lf=mtu]').classList.contains('is-invalid')"
ab fill "#st-props [data-lf=mtu]" "9000" >/dev/null
ab press Tab >/dev/null
wait_validated
check "MTU 9000 accepted" "studio.model.link([...studio.selection.links][0]).mtu === '9000' && !document.querySelector('#st-props [data-issues=mtu]')"
shot "inspector-link.png"

# App: management network off and on, a fixed address, volumes, a forward.
sel app1
check "an app has the Volumes tab" "document.querySelector('#st-props [data-itab=volumes]') !== null"
ab click "#st-props [data-itab=network]" >/dev/null
ab click "#st-props [data-f=mgmt_on]" >/dev/null
check "app1 off the management network" "studio.model.nodes.get([...studio.selection.nodes][0]).mgmt_on === false && !document.querySelector('#st-props .st-addr')"
ab click "#st-props [data-itab=access]" >/dev/null
check "Access: forwards cannot reach an app off the network" "document.querySelector('#st-props .callout--warning') !== null && document.getElementById('st-fw-add').disabled"
ab click "#st-props [data-itab=network]" >/dev/null
ab click "#st-props [data-f=mgmt_on]" >/dev/null
ab click "#st-props [data-mgmode=fixed]" >/dev/null
ab fill "#st-props [data-f=mgmt_ipv4]" "10.0.0.5" >/dev/null
ab press Tab >/dev/null
wait_validated
check "a fixed address outside the subnet: the server error under it, the tab marked" "document.querySelector('#st-props [data-issues=mgmt_ipv4]').textContent.includes('10.0.0.5') && document.querySelector('#st-props [data-itab=network] .st-tab-mark--error') !== null"
ab click "#st-props [data-mgmode=auto]" >/dev/null
wait_validated
check "back to Auto, no error" "studio.panel.issues.errors.length === 0"
ab click "#st-props [data-itab=volumes]" >/dev/null
VOLS=$(js "studio.model.nodes.get([...studio.selection.nodes][0]).volumes.length")
ab fill "#st-vol-name" "data" >/dev/null
ab fill "#st-vol-path" "/var/lib/data" >/dev/null
ab click "#st-vol-add" >/dev/null
ab fill "#st-vol-name" "data" >/dev/null
ab fill "#st-vol-path" "/srv" >/dev/null
ab click "#st-vol-add" >/dev/null
wait_validated
check "two volumes named data: one server error, on the row of the second" "document.querySelectorAll('#st-props [data-issues^=volumes]').length === 1 && document.querySelector('#st-props [data-volume]:last-of-type [data-issues^=volumes]').textContent.includes('already named data') && studio.model.nodes.get([...studio.selection.nodes][0]).volumes.length === $VOLS + 2"
ab click "#st-props [data-volume]:last-of-type [data-vol-del]" >/dev/null
wait_validated
check "removing one clears the error" "studio.model.nodes.get([...studio.selection.nodes][0]).volumes.length === $VOLS + 1 && !document.querySelector('#st-props [data-issues^=volumes]')"
shot "inspector-volumes.png"
ab click "#st-props [data-itab=access]" >/dev/null
ab fill "#st-fw-port" "8080" >/dev/null
ab fill "#st-fw-desc" "Web" >/dev/null
ab click "#st-fw-add" >/dev/null
check "a forward added, its host port allocated on save" "document.querySelector('#st-props [data-forward] .st-fw-to code').textContent === 'host port allocated on save'"
# Off the management network: no forward can be added, the existing one can still be removed.
ab click "#st-props [data-itab=network]" >/dev/null
ab click "#st-props [data-f=mgmt_on]" >/dev/null
ab click "#st-props [data-itab=access]" >/dev/null
check "off the network: Remove enabled, Add disabled" "!document.querySelector('#st-props [data-fw-del]').disabled && document.querySelector('#st-fw-add').disabled"
ab click "#st-props [data-itab=network]" >/dev/null
ab click "#st-props [data-f=mgmt_on]" >/dev/null
ab click "#st-props [data-itab=access]" >/dev/null

# Save, then reload: everything stored.
ab press Control+s >/dev/null
ab wait --fn "!studio.dirty && !studio.saving" >/dev/null
check "saved: the host port the server allocated is shown" "/:[0-9]+$/.test(document.querySelector('#st-props [data-forward] .st-fw-to code').textContent)"
DB=$(manage "
from apps.labs.models import Lab
lab = Lab.objects.get(pk=$LAB)
link = lab.links.get()
app = lab.nodes.get(name='app1')
r2 = lab.nodes.get(name='r2')
print(lab.mgmt_outbound, link.a_interface, link.mtu, r2.label, r2.memory_mb, app.volumes.count(), app.port_forwards.get(node_port=8080).host_port > 0)")
EXPECTED="False $IF2 9000 edge 2048 $(( VOLS + 1 )) True"
if [ "$DB" = "$EXPECTED" ]; then echo "  pass: stored: $DB"; else echo "  FAIL: stored: $DB, expected $EXPECTED" >&2; exit 1; fi
open_studio
check "after a reload: the edits are there" "!studio.model.lab.mgmt_outbound && [...studio.model.links.values()][0].mtu === 9000"

# A volume created on the host: its removal asks first, naming it. A volume never created goes at once.
manage "from django.utils import timezone; from apps.labs.models import NodeVolume; NodeVolume.objects.filter(lab_id=$LAB, node__name='app1').update(created_on_host_at=timezone.now())" >/dev/null
open_studio
sel app1
ab click "#st-props [data-itab=volumes]" >/dev/null
ab click "#st-props [data-volume]:last-of-type [data-vol-del]" >/dev/null
check "removing a stored volume asks first, naming it" "!document.getElementById('st-delete').hidden && document.getElementById('st-del-title').textContent === 'Remove volume data' && document.getElementById('st-del-sub').textContent.includes('app1:data') && document.getElementById('st-del-ok').textContent.trim() === 'Remove'"
ab click "#st-delete [data-st-close]" >/dev/null
check "Cancel keeps it" "document.getElementById('st-delete').hidden && studio.model.nodes.get([...studio.selection.nodes][0]).volumes.length === $VOLS + 1 && !studio.dirty"
ab click "#st-props [data-volume]:last-of-type [data-vol-del]" >/dev/null
ab click "#st-del-ok" >/dev/null
check "Remove takes it out, to save" "studio.model.nodes.get([...studio.selection.nodes][0]).volumes.length === $VOLS && studio.dirty"
ab press Control+s >/dev/null
ab wait --fn "!studio.dirty && !studio.saving" >/dev/null
DB=$(manage "from apps.labs.models import Lab; print(Lab.objects.get(pk=$LAB).nodes.get(name='app1').volumes.count())")
if [ "$DB" = "$VOLS" ]; then echo "  pass: stored: $DB volume(s)"; else echo "  FAIL: stored: $DB volume(s), expected $VOLS" >&2; exit 1; fi

# Management network toggle: one device linked to the 3 nodes.
ab click "#st-mgmt" >/dev/null
check "the management network is drawn, linked to every node" "studio.map.getPositions().mgmt !== undefined && document.querySelectorAll('#st-canvas .netmap-device').length === 4 && document.getElementById('st-mgmt').getAttribute('aria-pressed') === 'true'"
ab click "#st-mgmt" >/dev/null
check "and hidden again" "studio.map.getPositions().mgmt === undefined"

# Running: locked, only the forwards change, as pending.
manage "from apps.labs.models import Lab, PortForward; Lab.objects.filter(pk=$LAB).update(state='running'); PortForward.objects.filter(lab_id=$LAB).update(status='deployed')" >/dev/null
open_studio
sel app1
check "locked: the fields are read-only" "document.querySelector('#st-props [data-f=name]').disabled && document.querySelector('#st-props [data-f=image_reference]').disabled"
ab click "#st-props [data-itab=access]" >/dev/null
check "locked: the forwards can still change" "!document.getElementById('st-fw-add').disabled && !document.querySelector('#st-props [data-fw-del]').disabled"
ab click "#st-props [data-fw-del]" >/dev/null
check "a deployed forward removed shows as pending removal" "document.querySelector('#st-props .badge--rose').textContent === 'Pending removal'"
ab fill "#st-fw-port" "443" >/dev/null
ab click "#st-fw-add" >/dev/null
check "a new one shows as pending" "document.querySelector('#st-props .badge--amber').textContent === 'Pending'"
ab click "#st-save" >/dev/null
ab wait --fn "!studio.dirty && !studio.saving" >/dev/null
DB=$(manage "from apps.labs.models import PortForward; print(sorted((f.node_port, f.status) for f in PortForward.objects.filter(lab_id=$LAB, node__name='app1')))")
if [ "$DB" = "[(443, 'pending_add'), (8080, 'pending_remove')]" ]; then echo "  pass: stored: $DB"; else echo "  FAIL: stored: $DB" >&2; exit 1; fi
shot "inspector-locked.png"
