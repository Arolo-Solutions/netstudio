#!/usr/bin/env bash
# Browser scenario of the studio canvas: add 2 nodes (a palette drag and the + button), cable them with
# Shift + click and the preview, move one, save with Ctrl+S, reload: still there. Then the locked
# mode of a deployed lab. Run by tests/ui/run.sh (`make ui-check scenario=studio`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-studio-$$"
LAB=$(manage "
from apps.accounts.models import User
from apps.hosts.models import Host
from apps.labs.models import Lab
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=Host.objects.order_by('id').first())
print(lab.pk)")
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($LAB)" >&2; exit 1; }
trap 'manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).delete()" >/dev/null' EXIT
STUDIO="$UI_BASE_URL/labs/$LAB/studio"

# point <js expression giving a node uid>: screen point "x y" of the node center.
point() {
  js "(() => { const n = studio.model.node($1); const p = studio.map.graphToScreen({x: n.x, y: n.y}); return Math.round(p.x) + ' ' + Math.round(p.y); })()" | tr -d '"'
}

login bob
ab open "$STUDIO" >/dev/null
ab wait --fn "window.studio !== undefined" >/dev/null
check "the studio of an empty draft lab opens unlocked" "!studio.locked && studio.model.nodes.size === 0 && studio.map.isDraggable()"
check "the palette lists the routers" "document.querySelectorAll('.st-pal-group[data-group=router] [data-template]').length > 0"

ROUTER=$(js "document.querySelector('.st-pal-group[data-group=router] [data-template]').dataset.template" | tr -d '"')

# Node 1: a real HTML5 drag from the palette onto the canvas.
ab drag ".st-pal-item[data-template=\"$ROUTER\"]" "#st-canvas" >/dev/null
check "a palette drag adds r1" "studio.model.nodes.size === 1 && [...studio.model.nodes.values()][0].name === 'r1'"
check "r1 is drawn and selected" "document.querySelectorAll('#st-canvas .netmap-device').length === 1 && studio.map.getSelection().devices.length === 1"

# Node 2: the + button of the same template, away from r1.
ab hover ".st-pal-item[data-template=\"$ROUTER\"]" >/dev/null
ab click ".st-pal-item[data-template=\"$ROUTER\"] [data-add]" >/dev/null
check "the + button adds r2 elsewhere" "studio.model.nodes.size === 2 && (() => { const [a, b] = [...studio.model.nodes.values()]; return b.name === 'r2' && (a.x !== b.x || a.y !== b.y); })()"
check "unsaved changes are shown" "!document.getElementById('st-dirty').hidden"

U1="[...studio.model.nodes.keys()][0]"
U2="[...studio.model.nodes.keys()][1]"

# shift_click <x> <y>: a Shift + click at viewport coordinates (agent-browser holds no modifier
# for the mouse).
shift_click() {
  js "(() => { document.elementFromPoint($1, $2).dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, shiftKey: true, clientX: $1, clientY: $2 })); return true; })()" >/dev/null
}

# Shift + click r1 (nothing else selected), the preview follows the pointer and snaps on r2,
# click r2. No mode: the nodes stay draggable.
ab wait 600 >/dev/null # the fit after the +
read -r X1 Y1 <<<"$(point "$U1")"
read -r X2 Y2 <<<"$(point "$U2")"
click_at "$X1" "$Y1"
shift_click "$X1" "$Y1"
check "the preview starts on r1, the hint shown, nodes still draggable" "studio.map.getLinkPreview() && studio.map.getLinkPreview().from === $U1 && !document.getElementById('st-hint').hidden && document.getElementById('st-canvas').classList.contains('is-linking') && studio.map.isDraggable()"
ab mouse move "$(( (X1 + X2) / 2 ))" "$(( (Y1 + Y2) / 2 + 40 ))" >/dev/null
check "between the nodes it ends on the pointer" "studio.map.getLinkPreview().to === null && studio.map.getLinkPreview().point !== null"
ab mouse move "$X1" "$Y1" >/dev/null
check "on r1 itself it is refused" "studio.map.getLinkPreview().valid === false"
ab mouse move "$X2" "$Y2" >/dev/null
check "on r2 it snaps, valid" "studio.map.getLinkPreview().to === $U2 && studio.map.getLinkPreview().valid === true"
click_at "$X2" "$Y2"
check "the link r1 to r2 is added on the first free interfaces" "studio.model.links.size === 1 && (() => { const l = [...studio.model.links.values()][0]; return l.a === $U1 && l.b === $U2 && l.a_interface === l.b_interface; })()"
check "the link is drawn and selected, the preview gone" "document.querySelectorAll('#st-canvas .netmap-link').length >= 1 && studio.map.getSelection().links.length === 1 && studio.map.getLinkPreview() === null"
check "one link, then no link in progress" "document.getElementById('st-hint').hidden && !document.getElementById('st-canvas').classList.contains('is-linking')"
click_at "$X1" "$Y1"
shift_click "$X1" "$Y1"
click_at "$X1" "$Y1"
check "r1 then r1 again: no link, nothing in progress" "studio.model.links.size === 1 && studio.map.getLinkPreview() === null"
shift_click "$X1" "$Y1"
escape
check "Esc cancels the link in progress" "studio.map.getLinkPreview() === null && document.getElementById('st-hint').hidden"

# Drag r2 to move it: the position snaps to the 10 px grid.
read -r X2 Y2 <<<"$(point "$U2")"
BEFORE=$(js "(() => { const n = studio.model.node($U2); return n.x + ',' + n.y; })()" | tr -d '"')
check "r2 has a position before the drag" "/^-?[0-9.]+,-?[0-9.]+\$/.test('$BEFORE')"
drag_to "$X2" "$Y2" "$(( X2 + 73 ))" "$(( Y2 + 41 ))"
check "a drag moves r2, snapped to the grid" "(() => { const n = studio.model.node($U2); return n.x + ',' + n.y !== '$BEFORE' && n.x % 10 === 0 && n.y % 10 === 0; })()"
MOVED=$(js "(() => { const n = studio.model.node($U2); return n.x + ',' + n.y; })()" | tr -d '"')

# A click on the empty canvas (its bottom left corner) clears the selection.
read -r CX CY <<<"$(js "(() => { const r = document.getElementById('st-canvas').getBoundingClientRect(); return Math.round(r.left + 30) + ' ' + Math.round(r.bottom - 30); })()" | tr -d '"')"
click_at "$CX" "$CY"
check "nothing selected" "studio.map.getSelection().devices.length === 0 && studio.map.getSelection().links.length === 0"
check "the panel shows the lab summary" "document.querySelector('#st-props .st-stats') !== null"

# Save with Ctrl+S.
ab press Control+s >/dev/null
ab wait --fn "document.getElementById('st-dirty').hidden" >/dev/null
check "Ctrl+S saves: no unsaved change, version 1" "studio.model.expectedVersion === 1 && !studio.dirty"
check "the client ids became row ids" "[...studio.model.nodes.values()].every((n) => typeof n.id === 'number') && typeof [...studio.model.links.values()][0].id === 'number'"

# Reload: still there.
ab open "$STUDIO" >/dev/null
ab wait --fn "window.studio !== undefined" >/dev/null
check "after a reload: 2 nodes and 1 link" "studio.model.nodes.size === 2 && studio.model.links.size === 1"
check "drawn: 2 devices, 1 link with its interface names" "document.querySelectorAll('#st-canvas .netmap-device').length === 2 && document.querySelectorAll('#st-canvas .netmap-link').length >= 1"
check "r2 kept its moved position" "(() => { const n = [...studio.model.nodes.values()].find((x) => x.name === 'r2'); return n.x + ',' + n.y === '$MOVED'; })()"
DB=$(manage "from apps.labs.models import Lab; lab = Lab.objects.get(pk=$LAB); print(lab.nodes.count(), lab.links.count(), lab.topology_version)")
if [ "$DB" = "2 1 1" ]; then echo "  pass: stored: 2 nodes, 1 link, version 1"; else echo "  FAIL: stored: $DB" >&2; exit 1; fi

screenshot "studio.png"

# Locked: a running lab opens read-only.
manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).update(state='running')" >/dev/null
ab open "$STUDIO" >/dev/null
ab wait --fn "window.studio !== undefined" >/dev/null
check "a running lab opens locked, Save off until a forward changes" "studio.locked && studio.forwardsOnly && !studio.map.isDraggable() && document.getElementById('st-save').disabled && !studio.canLink"
check "the palette is off and the callout shown" "document.querySelector('[data-add]').disabled && document.querySelector('[data-template]').getAttribute('draggable') === 'false' && document.getElementById('st-locked') !== null"
check "no instruction for what cannot be done" "!document.getElementById('st-palette').textContent.includes('Drag a template') && !document.querySelector('#st-props .st-keys').textContent.includes('Add a node')"
read -r X1 Y1 <<<"$(point "$U1")"
drag_to "$X1" "$Y1" "$(( X1 + 80 ))" "$(( Y1 + 80 ))"
check "a drag moves nothing and changes nothing" "!studio.dirty && (() => { const p = studio.map.getPositions()[$U1]; const n = studio.model.node($U1); return p.x === n.x && p.y === n.y; })()"
screenshot "studio-locked.png"

# Back to stopped: select r2 with a click, Delete asks first, then r2 and its link go.
manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).update(state='stopped')" >/dev/null
ab open "$STUDIO" >/dev/null
ab wait --fn "window.studio !== undefined" >/dev/null
check "a stopped lab opens unlocked" "!studio.locked && studio.map.isDraggable()"
read -r X2 Y2 <<<"$(point "$U2")"
click_at "$X2" "$Y2"
check "a click selects r2" "studio.map.getSelection().devices.length === 1 && document.querySelector('#st-props .st-ins-title [data-f=name]').value === 'r2'"
ab press Delete >/dev/null
check "Delete asks first, naming the link" "!document.getElementById('st-delete').hidden && document.getElementById('st-del-title').textContent === 'Delete r2' && document.getElementById('st-del-sub').textContent.includes('1 link')"
ab click "#st-del-ok" >/dev/null
check "r2 and its link are gone" "studio.model.nodes.size === 1 && studio.model.links.size === 0 && document.querySelectorAll('#st-canvas .netmap-device').length === 1 && studio.dirty"
ab click "#st-save" >/dev/null
ab wait --fn "!studio.dirty && !studio.saving" >/dev/null
DB=$(manage "from apps.labs.models import Lab; lab = Lab.objects.get(pk=$LAB); print(lab.nodes.count(), lab.links.count(), lab.topology_version)")
if [ "$DB" = "1 0 2" ]; then echo "  pass: stored: 1 node, 0 link, version 2"; else echo "  FAIL: stored: $DB" >&2; exit 1; fi
