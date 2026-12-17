#!/usr/bin/env bash
# Browser checks of the shell fixes that live in static/js/main.js and app.css only:
#   - a role made Viewer while the lab page is open: the refused action (403, HX-Trigger
#     lab-access from apps/core/views/errors.py) reloads the lab head, which then says
#     "Read-only access" and drops the write actions;
#   - a share removed while the lab page is open: the next tab gives a 404 toast that says the
#     access may be gone;
#   - a 1024 px window: the Hosts, Images, Templates and Activity tables fit without horizontal
#     scroll, row actions in view, and Activity rows stay short;
#   - a radio group with none checked (Git pull dialog back with a missing choice) shows
#     clean unchecked radios, not the checkbox dash arolo-ui gives :indeterminate; picking one
#     clears the rose border and the error of the group;
#   - a lab deleted while the list is open: the reloaded rows bring the rail and tab counts down.
# A stopped lab of the scenario's own lab user (created and deleted here, so that a demo account
# made superuser by hand does not change the role checks), shared read-write with sarah, on a
# host without daemon.
# Run by tests/ui/run.sh (`make ui-check scenario=core`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-core-$$"
OWNER="ui-core-$$"
read -r HOST LAB <<<"$(manage "
from apps.accounts.models import User
from apps.accounts.services import set_role
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare
from apps.seed.data import DEMO_PASSWORD
owner = User.objects.create_user('$OWNER', password=DEMO_PASSWORD)
set_role(owner, 'lab_user')
host = Host.objects.create(name='$NAME', address='$NAME.example.com', port_range_start=43000, port_range_end=43999, mgmt_pool='172.31.0.0/16', status='online')
lab = Lab.objects.create(name='$NAME', owner=owner, host=host)
Lab.objects.filter(pk=lab.pk).update(state='stopped')
LabShare.objects.create(lab=lab, user=User.objects.get(username='sarah'), access=LabShare.Access.WRITE)
print(host.pk, lab.pk)")"
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($HOST $LAB)" >&2; exit 1; }

cleanup() {
  manage "
from apps.accounts.models import User
from apps.hosts.models import Host
from apps.labs.models import Lab
from apps.operations.models import Operation
Operation.objects.filter(host_id=$HOST).delete()
Lab.objects.filter(host_id=$HOST).delete()
Host.objects.filter(pk=$HOST).delete()
User.objects.filter(username='$OWNER').delete()" >/dev/null
}
trap cleanup EXIT

LAB_URL="$UI_BASE_URL/labs/$LAB/"
toasts='[...document.querySelectorAll("#notify-container .ns-toast__text")].map(e => e.textContent)'
head='document.querySelector("#lab-live")'

# 1. Role downgrade: the owner opens the lab, an administrator makes the owner Viewer, the next action
#    is refused and the head reloads without the write actions.
login "$OWNER"
ab open "$LAB_URL" >/dev/null
check "the owner sees Refresh state" "!!$head.querySelector('[data-action=refresh]')"
check "no Read-only chip yet" "!$head.textContent.includes('Read-only access')"
manage "
from apps.accounts.models import User
from apps.accounts.services import set_role
set_role(User.objects.get(username='$OWNER'), 'viewer')" >/dev/null
ab eval "document.querySelector('#lab-more').open = true; document.querySelector('[data-action=refresh]').click()" >/dev/null
ab wait --text "Read-only access" >/dev/null
check "the head says Read-only access after the 403" "$head.textContent.includes('Read-only access')"
check "the head no longer offers Refresh state" "!$head.querySelector('[data-action=refresh]')"
screenshot "core-role-downgrade.png"

# 2. Lost share: sarah opens the lab, the share goes, her next tab answers 404.
login sarah
ab open "$LAB_URL" >/dev/null
check "sarah sees the shared lab" "document.querySelector('.lab-title').textContent === '$NAME'"
manage "
from apps.labs.models import LabShare
LabShare.objects.filter(lab_id=$LAB).delete()" >/dev/null
ab eval "document.querySelector('#lab-tab-nodes').click()" >/dev/null
ab wait ".ar-toast .bad" >/dev/null
check "the 404 toast says the access may be gone" "$toasts.some(t => t.startsWith('Not found. It may have been deleted, or you no longer have access to it.'))"
screenshot "core-lost-share.png"

# 3. 1024 px: the admin tables fit, with their last column (row actions) in view.
login alice
ab eval "localStorage.removeItem('ar-rail')" >/dev/null
ab set viewport 1024 768 >/dev/null
fits='document.documentElement.scrollWidth <= innerWidth && [...document.querySelectorAll("table")].every(t => t.getBoundingClientRect().right <= innerWidth + 1)'
for page in hosts images catalog activity; do
  ab open "$UI_BASE_URL/$page/" >/dev/null
  check "$page at 1024 px: the table fits, no horizontal scroll" "$fits"
  check "$page at 1024 px: the rail is collapsed" "document.body.classList.contains('rail-collapsed')"
done
# Activity: a "Topology saved: ..." summary beside a long target stays on two lines at most.
check "activity at 1024 px: the Target column is narrowed" "getComputedStyle(document.querySelector('.ns-target') || document.body).maxWidth === '160px' || !document.querySelector('.ns-target')"
check "activity at 1024 px: no row taller than two lines" "[...document.querySelectorAll('.p2-table tbody tr')].every(r => r.getBoundingClientRect().height <= 70)"
screenshot "core-activity-1024.png"
ab set viewport 1440 900 >/dev/null

# 4. Radios with none checked: the Git pull dialog (its template) sent back with a missing choice.
MODAL="$(manage "
import json
from types import SimpleNamespace as N
from django.template.loader import render_to_string
from apps.gitsync.services.pull import NETSTUDIO, REPOSITORY
from apps.labs.models import Lab
item = N(node=N(name='r1'), conflict=True, errors=['Choose the version of r1 to keep.'], choice='', badge=('badge', 'Conflict'), diff=[], local_commit='', remote_commit='abc1234', next_version=2, latest_version=1, refused='', comment='')
preview = N(remote_head='abc1234', commits=[], moved=True, can_pull=True, nodes=[item], ignored=[])
context = {'lab': Lab.objects.get(pk=$LAB), 'git_remote': N(url='git@example.com:r.git', branch='main'), 'preview': preview, 'git_op': None, 'NETSTUDIO': NETSTUDIO, 'REPOSITORY': REPOSITORY}
print(json.dumps(render_to_string('git_remote/pull_modal.html', context)))")"
ab eval "(() => { const t = document.createElement('template'); t.innerHTML = $MODAL; const node = t.content.querySelector('.lab-git-node'); node.id = 'ui-radios'; document.querySelector('main').prepend(node); _hyperscript.processNode(node); })()" >/dev/null
radios='[...document.querySelectorAll("#ui-radios input")]'
check "no radio checked: both carry the rose border" "$radios.length === 2 && $radios.every(r => r.getAttribute('aria-invalid') === 'true')"
check "no radio checked: both are indeterminate for the browser" "$radios.every(r => r.matches(':indeterminate') && !r.checked)"
card='(() => { const p = document.createElement("i"); p.style.background = "var(--card)"; document.body.append(p); const c = getComputedStyle(p).backgroundColor; p.remove(); return c; })()'
check "no radio checked: no dash, the unchecked circle" "$radios.every(r => getComputedStyle(r).backgroundImage === 'none' && getComputedStyle(r).backgroundColor === $card)"
ab eval "document.querySelector('#ui-radios input').click()" >/dev/null
check "a radio checked: its dot shows, the other is a clean circle" "getComputedStyle(${radios}[0]).backgroundImage.includes('circle') && getComputedStyle(${radios}[1]).backgroundImage === 'none'"
check "a radio checked: the rose border and the error are gone from both radios" "$radios.every(r => !r.hasAttribute('aria-invalid')) && !document.querySelector('#ui-radios .invalid-feedback')"

# 5. A lab deleted while the list is open: the reloaded rows also bring the rail "Labs" count
#    and the tab counts down, not only the row.
ab open "$UI_BASE_URL/" >/dev/null
count='(id) => Number(document.getElementById(id).textContent)'
rail=$(js "($count)('rail-count-labs')")
all=$(js "($count)('scope-count-all')")
mine=$(js "($count)('scope-count-mine')")
check "the list shows the lab, the rail and All counts agree" "!!document.querySelector('#labs a[href=\"/labs/$LAB/\"]') && $rail === $all"
manage "
from apps.labs.models import Lab
Lab.objects.filter(pk=$LAB).delete()" >/dev/null
ab eval "htmx.trigger(document.body, 'lab-action')" >/dev/null
ab wait --fn "!document.querySelector('#labs a[href=\"/labs/$LAB/\"]')" >/dev/null
check "rows reloaded: the rail Labs count is one less" "($count)('rail-count-labs') === $rail - 1"
check "rows reloaded: All is one less, Mine unchanged" "($count)('scope-count-all') === $all - 1 && ($count)('scope-count-mine') === $mine"
