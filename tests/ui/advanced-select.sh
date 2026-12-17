#!/usr/bin/env bash
# Browser checks of the advanced select (static/js/advanced-select.js; the server renders the lists, JavaScript only drives them):
#   - a single list in a modal loaded by htmx: Escape closes the list and keeps the modal, a
#     second Escape closes the modal; picking a node swaps the modal (hx-get) and the new list
#     is set up again, showing the node picked;
#   - a multiple list (stacks of a new pack): Down opens it, typing filters, Enter adds a chip
#     and keeps it open, Backspace in the empty search removes the last chip; the posted select
#     holds the values;
#   - the steps editor of a pack: the Pack and File lists of a request come from the server
#     (pack/partials/step_file.html); picking a file updates the step and its content type.
# A pack with three files, deleted at the end. Run by tests/ui/run.sh
# (`make ui-check scenario=advanced-select`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-as-$$"
PACK="$(manage "
from apps.catalog.models import Pack, Stack
from apps.catalog.services import packs
pack = packs.save_pack(Pack(name='$NAME'))
pack.for_stacks.set(Stack.objects.all()[:1])
for name in ('a-model.json', 'b-model.json', 'mib.txt'):
    packs.put_file(pack, name, b'{}')
print(pack.pk)")"
[[ "$PACK" =~ ^[0-9]+$ ]] || { echo "  FAIL: pack not created ($PACK)" >&2; exit 1; }
LAB="$(manage "
from apps.labs.models import Lab
print(Lab.objects.filter(state='running').order_by('pk').values_list('pk', flat=True).first())")"
cleanup_pack() { manage "from apps.catalog.models import Pack; Pack.objects.filter(pk=$PACK).delete()" >/dev/null; }
trap cleanup_pack EXIT

login alice

echo "-- a list in a modal loaded by htmx"
ab open "$UI_BASE_URL/labs/$LAB/" >/dev/null
ab wait --load networkidle >/dev/null 2>&1 || true
js "htmx.ajax('GET', '/labs/$LAB/restart-node', {target: '#modal-container'})" >/dev/null
ab wait 1500 >/dev/null
check "the node list is an advanced select" "document.querySelector('#modal-container .advanced-select .as-trigger')"
ab click "#modal-container .as-trigger" >/dev/null
check "it opens with the focus in its search box" "document.querySelector('#modal-container .advanced-select.is-open') && document.activeElement.type === 'search'"
escape
check "Escape closes the list, not the modal" "!document.querySelector('#modal-container .is-open') && document.querySelector('#modal-container .ns-modal')"
js "(() => { const w = document.querySelector('#modal-container .advanced-select'); w.querySelector('.as-trigger').click(); window.__picked = [...w.querySelectorAll('.as-item')].filter(i => i.dataset.value)[1]; window.__pickedText = window.__picked.textContent; window.__picked.click(); return 1; })()" >/dev/null
ab wait 1500 >/dev/null
check "the swapped modal shows the node picked" "document.querySelector('#modal-container .as-trigger').textContent === window.__pickedText"
escape
check "a second Escape closes the modal" "!document.querySelector('#modal-container .ns-modal')"
check "the page stays visible after Escape (lib.sh escape)" "document.visibilityState === 'visible'"

echo "-- a multiple list with the keyboard"
ab open "$UI_BASE_URL/packs/new" >/dev/null
ab wait --load networkidle >/dev/null 2>&1 || true
js "document.querySelector('[name=for_stacks]').closest('.advanced-select').querySelector('.as-trigger').focus()" >/dev/null
ab press ArrowDown >/dev/null
ab keyboard type "maes" >/dev/null
ab press Enter >/dev/null
check "Enter adds the stack typed as a chip, the list stays open" "document.querySelectorAll('.as-chip:not([hidden])').length === 1 && document.querySelector('.advanced-select.is-open')"
check "the select posts it" "[...document.querySelector('[name=for_stacks]').selectedOptions].map(o => o.text).join() === 'Prelude Maestro'"
for _ in 1 2 3 4 5; do ab press Backspace >/dev/null; done
check "Backspace in the empty search removes the last chip" "document.querySelectorAll('.as-chip:not([hidden])').length === 0"
escape

echo "-- the Pack and File lists of a request come from the server"
ab open "$UI_BASE_URL/packs/$PACK/" >/dev/null
ab wait --load networkidle >/dev/null 2>&1 || true
js "document.querySelector('[data-action=create-step]').click()" >/dev/null
ab wait 1500 >/dev/null
check "the server partial is set up as two advanced selects" "document.querySelectorAll('.se-file-pick .advanced-select').length === 2"
js "(() => { const w = document.querySelector('.se-file-pick [name=file]').closest('.advanced-select'); w.querySelector('.as-trigger').click(); [...w.querySelectorAll('.as-item')].find(i => i.dataset.value === 'b-model.json').click(); return 1; })()" >/dev/null
ab wait 1500 >/dev/null
check "picking a file updates the step" "JSON.parse(document.getElementById('id_steps').value)[0].file === 'b-model.json' || JSON.stringify(JSON.parse(document.getElementById('id_steps').value)).includes('b-model.json')"
check "the content type follows the file" "document.querySelector('input[aria-label=\"Content type\"]').value === 'application/json'"
check "the File list shows it after the redraw" "document.querySelector('.se-file-pick [name=file]').value === 'b-model.json'"
