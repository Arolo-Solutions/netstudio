#!/usr/bin/env bash
# Browser checks of studio regressions: each block checks one fixed issue in the browser.
# Run by tests/ui/run.sh (`make ui-check scenario=studio-journeys`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-journeys-$$"
LAB=$(manage "
from apps.accounts.models import User
from apps.hosts.models import Host
from apps.labs.models import Lab
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=Host.objects.order_by('id').first())
print(lab.pk)")
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($LAB)" >&2; exit 1; }
trap 'manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).delete()" >/dev/null' EXIT
STUDIO="$UI_BASE_URL/labs/$LAB/studio"
wait_validated() { ab wait --fn "!studio.validating" >/dev/null; }
open_studio() {
  ab open "$STUDIO" >/dev/null
  ab wait --fn "window.studio !== undefined" >/dev/null
}
sel() { js "studio.select([[...studio.model.nodes.values()].find((n) => n.name === '$1').uid])" >/dev/null; }
# check_box: Validate, then wait for its box.
check_box() {
  ab click "#st-validate" >/dev/null
  ab wait --fn "!document.getElementById('st-check').hidden && !document.getElementById('st-validate').disabled" >/dev/null
}
save() {
  ab press Control+s >/dev/null
  ab wait --fn "!studio.dirty && !studio.saving" >/dev/null
}

login bob
# The browser profile outlives a run: take the studio files as they are now, not from its cache.
js "Promise.all(['js/studio/model.js', 'js/studio/panel.js', 'js/studio/editor.js', 'js/studio/api.js', 'js/studio/main.js', 'js/mapfit.js', 'css/studio.css', 'css/labs.css'].map((f) => fetch('/static/' + f, {cache: 'reload'}))).then(() => true)" >/dev/null
open_studio
APP=$(js "document.querySelector('.st-pal-group[data-group=app] [data-template]').dataset.template" | tr -d '"')
# A lab without node: Start disabled, as on the lab page; it turns on with the first node.
check "no node: Start disabled with the reason" "document.getElementById('st-start').disabled && document.getElementById('st-start').title.includes('Add nodes first')"
js "studio.addNode('$APP', {x: 0, y: 0}); true" >/dev/null
check "a node added: Start enabled" "!document.getElementById('st-start').disabled"
save
sel app1

# Environment variables: a name set twice is an error of the server counted everywhere, and
# the save is refused while it is left; a name a shell refuses is stored and
# reported by the server.
js "document.querySelector('#st-props .st-more').open = true" >/dev/null
ab fill "#st-props [data-f=env]" "FOO=1
FOO=2
GOOD_VAR=hello world" >/dev/null
ab press Tab >/dev/null
wait_validated
check_box
check "env set twice: the server error, counted in the validation and the header chip" "document.querySelector('#st-check').textContent.includes('1 error') && document.querySelector('#st-check').textContent.includes('FOO is set twice') && document.querySelector('#st-props .st-ins-issues.is-error')"
ab press Control+s >/dev/null
ab wait --fn "!studio.saving" >/dev/null
check "the save is refused while the name is set twice" "studio.dirty && [...document.querySelectorAll('#notify-container > *')].some((t) => t.textContent.includes('Not saved'))"
js "document.querySelector('#st-props .st-more').open = true" >/dev/null
ab fill "#st-props [data-f=env]" "1BAD=x
GOOD_VAR=hello world" >/dev/null
ab press Tab >/dev/null
wait_validated
check "an invalid name goes to the server, its error under the field" "document.querySelector('#st-props [data-issues=env]').textContent.includes('1BAD')"
save
DB=$(manage "from apps.labs.models import Lab; print(sorted(Lab.objects.get(pk=$LAB).nodes.get(name='app1').env))")
if [ "$DB" = "['1BAD', 'GOOD_VAR']" ]; then echo "  pass: env stored: $DB"; else echo "  FAIL: env stored: $DB" >&2; exit 1; fi

# A draft restored after a reload is announced, and can be discarded.
N=$(js "studio.model.nodes.size")
js "studio.addNode('$APP', {x: 300, y: 0}); studio.keepDraft = true; studio.writeDraft(); studio.dirty = false; true" >/dev/null
open_studio
check "the draft is back and announced" "studio.model.nodes.size === $N + 1 && !document.getElementById('st-draft').hidden && document.getElementById('st-draft-title').textContent.includes('restored')"
ab click "#st-draft-discard" >/dev/null
ab wait --fn "window.studio !== undefined && studio.model.nodes.size === $N" >/dev/null
check "Discard loads the saved topology" "studio.model.nodes.size === $N && document.getElementById('st-draft').hidden && !studio.dirty"

# A save refused because someone saved first keeps the edits: after the reload the user puts
# them back over the other version, or discards them.
open_studio
sel app1
ab fill "#st-props [data-f=label]" "collector-v2" >/dev/null
ab press Tab >/dev/null
manage "from django.db.models import F; from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).update(topology_version=F('topology_version') + 1)" >/dev/null
ab press Control+s >/dev/null
ab wait --fn "!studio.saving" >/dev/null
check "conflict: the toast says the changes are kept" "studio.dirty && [...document.querySelectorAll('#notify-container > *')].some((t) => t.textContent.includes('your changes are kept'))"
open_studio
check "after the reload: the other version, and the offer to put the changes back" "!document.getElementById('st-draft').hidden && !document.getElementById('st-draft-apply').hidden && ![...studio.model.nodes.values()].some((n) => n.label === 'collector-v2')"
ab click "#st-draft-apply" >/dev/null
ab wait --fn "window.studio !== undefined && [...studio.model.nodes.values()].some((n) => n.label === 'collector-v2')" >/dev/null
save
DB=$(manage "from apps.labs.models import Lab; print(Lab.objects.get(pk=$LAB).nodes.get(name='app1').label)")
if [ "$DB" = "collector-v2" ]; then echo "  pass: put back and saved: $DB"; else echo "  FAIL: label stored: $DB" >&2; exit 1; fi

# A running lab: Apply now only once a forward change is saved, and the dialog of the Access
# tab.
manage "from apps.labs.models import Lab, PortForward; Lab.objects.filter(pk=$LAB).update(state='running'); PortForward.objects.filter(lab_id=$LAB).update(status='deployed')" >/dev/null
open_studio
check "no pending change: no Apply now" "document.getElementById('st-apply').hidden"
sel app1
ab click "#st-props [data-itab=access]" >/dev/null
ab fill "#st-fw-port" "9443" >/dev/null
ab click "#st-fw-add" >/dev/null
save
check "a pending change saved: Apply now offered" "!document.getElementById('st-apply').hidden"
ab click "#st-apply" >/dev/null
ab wait "#m-apply" >/dev/null
check "the Apply now dialog has the layout of the lab page" "getComputedStyle(document.querySelector('#m-apply .lab-risks')).display === 'grid' && document.querySelector('#m-apply .modal-title').textContent.includes('1 port forward change')"
escape
manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).update(state='stopped')" >/dev/null

# A port forward name over the limit is added, and the server error shows on its row with the
# limit ("add then flag": the studio adds what is typed, the server flags it).
open_studio
sel app1
ab click "#st-props [data-itab=access]" >/dev/null
ROWS=$(js "document.querySelectorAll('#st-props [data-forward]').length")
ab fill "#st-fw-port" "8081" >/dev/null
ab fill "#st-fw-desc" "$(printf 'x%.0s' $(seq 1 200))" >/dev/null
ab click "#st-fw-add" >/dev/null
ab wait --fn "!studio.validating && !!document.querySelector('#st-props [data-forward]:last-of-type [data-issues^=forwards]')" >/dev/null 2>&1 || true
check "too long a name: added, the server error with the limit on its row" "document.querySelectorAll('#st-props [data-forward]').length === $ROWS + 1 && document.querySelector('#st-props [data-forward]:last-of-type [data-issues^=forwards]').textContent.includes('at most 100')"
ab click "#st-props [data-forward]:last-of-type [data-fw-del]" >/dev/null

# A volume on a relative mount path is added; the server error says why, on its row.
ab click "#st-props [data-itab=volumes]" >/dev/null
ab fill "#st-vol-name" "data" >/dev/null
ab fill "#st-vol-path" "data" >/dev/null
ab click "#st-vol-add" >/dev/null
ab wait --fn "!studio.validating && !!document.querySelector('#st-props [data-volume]:last-of-type [data-issues^=volumes]')" >/dev/null 2>&1 || true
check "a bad mount path: the server error on the row of the volume" "document.querySelector('#st-props [data-volume]:last-of-type [data-issues^=volumes]').textContent.includes('absolute mount path')"
ab click "#st-props [data-volume]:last-of-type [data-vol-del]" >/dev/null

# A fixed address typed in: the error about the old value goes at once, the server's answer on
# the new value follows.
ab click "#st-props [data-itab=network]" >/dev/null
ab click "#st-props [data-mgmode=fixed]" >/dev/null
wait_validated
check "Fixed with no address: asked for" "document.querySelector('#st-props [data-issues=mgmt_ipv4]').textContent.includes('Enter the fixed address')"
ab fill "#st-props [data-f=mgmt_ipv4]" "abc" >/dev/null
ab press Tab >/dev/null
ab wait --fn "studio.model.node([...studio.selection.nodes][0]).mgmt_ipv4 === 'abc'" >/dev/null
# The inspector is drawn again just after the change (a deferred redraw keeps the focus on the
# next field): wait for that redraw, then check the server has not answered yet.
ab wait --fn "!(document.querySelector('#st-props [data-issues=mgmt_ipv4]') || {textContent: ''}).textContent.includes('Enter the fixed address')" >/dev/null 2>&1 || true
check "typed in: the old message is gone at once" "studio.validating && !studio.panel.issues.errors.some((i) => i.field === 'mgmt_ipv4') && (!document.querySelector('#st-props [data-issues=mgmt_ipv4]') || !document.querySelector('#st-props [data-issues=mgmt_ipv4]').textContent.includes('Enter the fixed address'))"
wait_validated
check "then the reason of the new value" "document.querySelector('#st-props [data-issues=mgmt_ipv4]').textContent.includes('abc is not an IPv4 address')"
ab click "#st-props [data-mgmode=auto]" >/dev/null

# Management network view: no address and no "auto" on the links, over the data interface
# labels; the address of a node follows its name, and goes when the view is hidden. Hiding it
# fits the data topology again when showing it had to fit.
js "[...studio.model.nodes.values()].find((n) => n.name === 'app1').mgmt_ipv4 = '172.20.9.10'; true" >/dev/null
ab click "#st-mgmt" >/dev/null
check "management network shown without labels on its links" "studio.map.getPositions().mgmt !== undefined && ![...document.querySelectorAll('#st-canvas text')].some((t) => ['auto', '172.20.9.10'].includes(t.textContent.trim()))"
check "the address follows the node name" "[...document.querySelectorAll('#st-canvas .netmap-device-label')].some((t) => t.textContent.startsWith('app1') && t.textContent.endsWith(' · 172.20.9.10'))"
js "studio.mgmtFitted = true; studio.map.fitToView = ((fit) => function (o) { window.refitted = true; return fit.call(this, o); })(studio.map.fitToView); true" >/dev/null
ab click "#st-mgmt" >/dev/null
check "hidden: the data topology is fitted again" "window.refitted === true && studio.map.getPositions().mgmt === undefined"
check "hidden: the node name without the address" "![...document.querySelectorAll('#st-canvas .netmap-device-label')].some((t) => t.textContent.includes('172.20.9.10'))"
js "[...studio.model.nodes.values()].find((n) => n.name === 'app1').mgmt_ipv4 = null; true" >/dev/null

# Adding nodes and links shows them selected in the inspector, with no toast stacking over it.
js "document.querySelectorAll('#notify-container > *').forEach((t) => t.remove()); true" >/dev/null
js "studio.addAtCenter('$APP'); studio.addAtCenter('$APP'); const [a, b] = [...studio.model.nodes.keys()].slice(-2); studio.startLink(a); studio.linkClick(b); true" >/dev/null
check "no toast for added nodes and links" "document.querySelectorAll('#notify-container > *').length === 0"

# A long image reference is readable whole: tooltip and the line under the select.
js "studio.select([[...studio.model.nodes.values()].find((n) => n.image_reference.length > 32).uid]); true" >/dev/null
ab click "#st-props [data-itab=general]" >/dev/null
check "the whole image reference under its select" "(() => { const ref = studio.model.node([...studio.selection.nodes][0]).image_reference; return document.querySelector('#st-props [data-f=image_reference]').title === ref && document.querySelector('#st-props .st-image-full').textContent === ref; })()"

# The selection frame does not strike through the node name: the name has a halo over it.
check "node names have a halo of the canvas colour" "(() => { const t = getComputedStyle(document.querySelector('#st-canvas .netmap-device-label')); return t.paintOrder.startsWith('stroke') && parseFloat(t.strokeWidth) >= 4; })()"

# Dark theme: the router tiles of the palette are as visible as the firewall ones.
js "document.documentElement.setAttribute('data-bs-theme', 'dark'); true" >/dev/null
check "dark: router tiles in full blue, light icon" "(() => { const tile = document.querySelector('.st-pal--router .st-pal-ic'); const blue = getComputedStyle(document.documentElement).getPropertyValue('--blue').trim(); const c = document.createElement('i'); c.style.color = blue; document.body.append(c); const want = getComputedStyle(c).color; c.remove(); return getComputedStyle(tile).backgroundColor === want; })()"
js "document.documentElement.setAttribute('data-bs-theme', 'light'); true" >/dev/null

# "Unsaved changes" does not push the buttons to a second row (the canvas stays put), and it
# shows in full, not cut to its dot (1440 px with the sidebar open, then 1280 px).
for W in 1440 1280; do
  ab set viewport "$W" 900 >/dev/null
  open_studio
  TOP=$(js "Math.round(document.querySelector('.st-grid').getBoundingClientRect().top)")
  js "studio.setDirty(true); true" >/dev/null
  check "$W px dirty: one toolbar row, the canvas does not move" "Math.round(document.querySelector('.st-grid').getBoundingClientRect().top) === $TOP && document.querySelector('.st-actions').getBoundingClientRect().top < document.querySelector('.st-title').getBoundingClientRect().bottom"
  check "$W px dirty: the chip reads Unsaved changes in full" "(() => { const c = document.getElementById('st-dirty'); return c.textContent.trim() === 'Unsaved changes' && c.scrollWidth <= c.clientWidth && c.getBoundingClientRect().width > 120; })()"
  check "$W px: icon-only buttons are named" "['st-mgmt', 'st-validate', 'st-yaml'].every((id) => document.getElementById(id).getAttribute('aria-label') && document.getElementById(id).title)"
  js "studio.setDirty(false); true" >/dev/null
done
ab set viewport 1440 900 >/dev/null

# The session expires with unsaved changes: the Activity poll of every page (base.html) does not
# take the studio to the login page, the changes are kept in the tab; once signed in again (here
# by a sign-in request, as another tab would), the save goes through.
open_studio
N=$(js "studio.model.nodes.size")
js "studio.addNode('$APP', {x: 600, y: 0}); true" >/dev/null
manage "from django.contrib.sessions.models import Session; Session.objects.all().delete()" >/dev/null
js "htmx.trigger(document.body, 'lab-done'); true" >/dev/null
ab wait --fn "studio.expiryToast" >/dev/null
check "expired with unsaved changes: still in the studio, the changes kept" "location.pathname.endsWith('/studio') && studio.dirty && studio.model.nodes.size === $N + 1 && !!sessionStorage.getItem(studio.draftKey)"
js "fetch('/login/').then((r) => r.text()).then((html) => { const token = html.match(/name=\"csrfmiddlewaretoken\" value=\"([^\"]+)\"/)[1]; return fetch('/login/', {method: 'POST', body: new URLSearchParams({csrfmiddlewaretoken: token, username: 'bob', password: 'netstudio-demo'})}); }).then(() => true)" >/dev/null
save
DB=$(manage "from apps.labs.models import Lab; print(Lab.objects.get(pk=$LAB).nodes.count())")
if [ "$DB" = "$((N + 1))" ]; then echo "  pass: signed in again, the kept changes saved"; else echo "  FAIL: nodes stored: $DB, expected $((N + 1))" >&2; exit 1; fi
js "studio.dirty = false; true" >/dev/null
manage "from django.contrib.sessions.models import Session; Session.objects.all().delete()" >/dev/null
js "htmx.trigger(document.body, 'lab-done'); true" >/dev/null
ab wait --fn "location.pathname.startsWith('/login/')" >/dev/null
check "expired with nothing unsaved: the login page, as on any page" "location.search.includes('expired=1')"
