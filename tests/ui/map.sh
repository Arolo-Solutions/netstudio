#!/usr/bin/env bash
# Browser check of the lab map after the move of its rules to the server: the
# node menu is the `menu` of map.json / map-state.json, the legend item and the open
# side panel draw themselves again from the server when the poll sees the lab change
# (lab-state) or after an action (lab-action). No lab host needed: the lab, its state and its
# operation are set in the database. Run by tests/ui/run.sh (`make ui-check scenario=map`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-map-$$"
read -r LAB R1 _ < <(manage "
from apps.accounts.models import User
from apps.catalog.models import Template
from apps.hosts.models import Host
from apps.labs.models import Lab, Node
host = Host.objects.filter(status='online').order_by('id').first()
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=host, state='running')
router = Template.objects.filter(config_extraction=True, category='router').order_by('id').first()
nodes = [Node.objects.create(lab=lab, template=router, name=n, image_reference=router.default_image, cpu=1, memory_mb=1024, x=x, y=0, runtime_state='running') for n, x in (('r1', 0), ('r2', 300))]
print(lab.pk, nodes[0].pk, nodes[1].pk)")
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($LAB)" >&2; exit 1; }
trap 'manage "from apps.labs.models import Lab; from apps.operations.models import Operation; Operation.objects.filter(lab_id=$LAB).delete(); Lab.objects.filter(pk=$LAB).delete()" >/dev/null' EXIT
MAP="document.querySelector('[data-lab-map]').labMap"
menu() { echo "$MAP.deviceMenu({id: 'node-$R1', name: 'r1'}).map((i) => i.label || i.type).join('|')"; }
busy() { manage "from apps.labs.models import Lab; from apps.operations.models import Operation; lab = Lab.objects.get(pk=$LAB); Operation.objects.create(kind='node_restart', lab=lab, host=lab.host, options={'node': 'r2'})" >/dev/null; }
idle() { manage "from apps.operations.models import Operation; Operation.objects.filter(lab_id=$LAB).delete()" >/dev/null; }

login bob
ab open "$UI_BASE_URL/labs/$LAB/" >/dev/null
ab wait --fn "!!$MAP && Object.keys($MAP.devices).length === 2" >/dev/null
check "the legend is the server's, with the dot of the lab status" "document.querySelector('[data-map-lab-state]').textContent === 'Lab running' && !!document.querySelector('[data-map-lab-state] .dot-green')"
check "the node menu lists the actions the server sends" "$(menu) === 'r1|Details|divider|Stop…|Restart…|Extract configuration…'"
js "(() => { const d = document.querySelector('.netmap-device'); const r = d.getBoundingClientRect(); d.dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, cancelable: true, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2})); return true; })()" >/dev/null
ab wait ".netmap-contextmenu" >/dev/null 2>&1 || true
check "a right-click draws that menu (NetMap)" "[...document.querySelectorAll('.netmap-contextmenu-item')].map((i) => i.textContent.trim()).join('|').includes('Restart…')"
# Closed by a click elsewhere. (Never `ab press Escape`: it leaves the page hidden, see `escape`
# in lib.sh; a hidden page does not poll, labmap.js, and runs its timers late.)
js "document.body.dispatchEvent(new MouseEvent('click', {bubbles: true})); true" >/dev/null

echo "-- the side panel follows an operation"
js "htmx.ajax('GET', $MAP.config.panelUrl + '?device=node-$R1', {target: '#map-side'}); true" >/dev/null
ab wait --fn "!document.getElementById('map-side').hidden && !!document.querySelector('#map-side [data-action=map-restart]')" >/dev/null
busy
js "document.body.dispatchEvent(new CustomEvent('lab-action')); true" >/dev/null
ab wait --fn "!!document.querySelector('#map-side button[disabled][title=\"An operation is running on this lab\"]')" >/dev/null 2>&1 || true
check "an action: the panel draws itself again, Restart disabled with the reason" "!document.querySelector('#map-side [data-action=map-restart]') && !!document.querySelector('#map-side button[disabled][title=\"An operation is running on this lab\"]')"
ab wait --fn "$(menu).includes('Restart (an operation is in progress)')" >/dev/null 2>&1 || true
check "the poll brings the menu of the server: disabled while busy" "$(menu).includes('Restart (an operation is in progress)')"
manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).update(state='degraded')" >/dev/null
ab wait --fn "document.querySelector('[data-map-lab-state]').textContent === 'Lab degraded'" >/dev/null 2>&1 || true
check "a state changed elsewhere: the legend item is drawn again by the server" "document.querySelector('[data-map-lab-state]').textContent === 'Lab degraded' && !!document.querySelector('[data-map-lab-state] .dot-amber')"
ab wait --fn "document.getElementById('lab-state-badge').textContent.includes('Degraded')" >/dev/null 2>&1 || true
check "the badge of the page head follows (live.html)" "document.getElementById('lab-state-badge').textContent.includes('Degraded')"
idle
ab wait --fn "!!document.querySelector('#map-side [data-action=map-restart]')" >/dev/null 2>&1 || true
check "the operation ended: Restart is back in the panel" "!!document.querySelector('#map-side [data-action=map-restart]')"
check "and in the menu" "$(menu).includes('Restart…')"

echo "-- a closed panel stays closed when it draws itself again"
js "window.uiSwapped = false; document.getElementById('map-side').addEventListener('htmx:afterSwap', () => { window.uiSwapped = true; }); document.getElementById('map-side').hidden = true; document.body.dispatchEvent(new CustomEvent('lab-action')); true" >/dev/null
ab wait --fn "window.uiSwapped === true" >/dev/null
check "the hidden panel is still hidden" "document.getElementById('map-side').hidden"
screenshot "map.png"
