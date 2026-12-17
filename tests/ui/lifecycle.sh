#!/usr/bin/env bash
# Browser scenario of the operation log: start a lab on a fake host from its page; the progress panel
# shows the steps and the log moving, the end comes as a toast, then the Activity tab and the
# admin Activity page show the operation with its full log. The host is played by
# apps/daemonapi/tests/fakedaemon.py with tests/fakedaemon/ui-lifecycle.yaml (each job takes a few
# seconds). Run by tests/ui/run.sh (`make ui-check scenario=lifecycle`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-life-$$"
read -r HOST LAB TOKEN <<<"$(manage "
from apps.accounts.models import User
from apps.catalog.models import Template
from apps.hosts.models import Host
from apps.hosts.services import issue_enrollment_token
from apps.labs.models import Lab, Node
host = Host(name='$NAME', address='$NAME.example.com', port_range_start=41000, port_range_end=41999, mgmt_pool='172.31.0.0/16')
# Saved here, not with create_host: the demo host takes the only place of Core.
host.save()
token, _ = issue_enrollment_token(host)
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=host)
template = Template.objects.filter(kind=Template.Kind.LINUX).order_by('id').first()
for name in ('leaf1', 'spine1'):
    Node.objects.create(lab=lab, template=template, name=name, image_reference=template.default_image, cpu=template.cpu, memory_mb=template.memory_mb)
# The image is already loaded on the fake host: the start dialog asks no pull of it, whatever
# the demo library holds (no archive, a newer tag in its registry).
from apps.hosts.models import HostImage
from apps.catalog.models import Image
image = Image.objects.live().get(reference=template.default_image)
HostImage.objects.create(host=host, image=image, present=True)
print(host.pk, lab.pk, token)")"
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($HOST $LAB)" >&2; exit 1; }

mkdir -p var
uv run python apps/daemonapi/tests/fakedaemon.py --server "$UI_BASE_URL" --token "$TOKEN" \
  --heartbeat 1 tests/fakedaemon/ui-lifecycle.yaml >var/ui-fakedaemon.log 2>&1 &
DAEMON=$!
cleanup_lab() {
  kill "$DAEMON" 2>/dev/null || true
  manage "
from apps.hosts.models import Host
from apps.labs.models import Lab
from apps.operations.models import Operation
Operation.objects.filter(host_id=$HOST).delete()
Lab.objects.filter(pk=$LAB).delete()
Host.objects.filter(pk=$HOST).delete()" >/dev/null
}
trap cleanup_lab EXIT

for _ in $(seq 1 30); do
  [ "$(manage "from apps.hosts.models import Host; print(Host.objects.get(pk=$HOST).status)")" = "online" ] && break
  sleep 1
done
check_host=$(manage "from apps.hosts.models import Host; print(Host.objects.get(pk=$HOST).status)")
[ "$check_host" = "online" ] || { echo "  FAIL: the fake host is $check_host, see var/ui-fakedaemon.log" >&2; exit 1; }
echo "  pass: the fake host is online"

LAB_URL="$UI_BASE_URL/labs/$LAB/"
login bob
ab open "$LAB_URL" >/dev/null
check "a draft lab offers Start, no progress panel" "document.querySelector('[data-action=start]') && !document.getElementById('op-panel')"

# Start dialog, then the progress panel.
ab click "[data-action=start]" >/dev/null
ab wait "#m-start" >/dev/null
check "the start dialog lists both nodes" "document.querySelector('#m-start').textContent.includes('leaf1') && document.querySelector('#m-start').textContent.includes('spine1')"
ab click "#m-start button[type=submit]" >/dev/null
ab wait "#op-panel" >/dev/null
# The lab uses registry images: the Celery task check_image_updates creates the jobs of the
# start. No worker runs here, so the scenario plays it.
manage "
from apps.operations.models import Operation
from apps.operations.services.labs import continue_start
continue_start(Operation.objects.filter(lab_id=$LAB, kind='lab_start').latest('id').pk)" >/dev/null
ab wait --fn "document.querySelectorAll('#op-panel .step').length >= 4" >/dev/null
check "the dialog closed and a toast confirms" "!document.getElementById('m-start') && document.getElementById('notify-container').textContent.includes('Start requested')"
check "the panel is the start, with its steps" "document.querySelector('#op-panel h2').textContent.includes('Starting the lab') && document.querySelectorAll('#op-panel .step').length >= 4"
check "Checks done, the buttons disabled" "document.querySelector('#op-panel .step').dataset.stepState === 'done' && !document.querySelector('[data-action=start]')"
check "the state is Deploying" "document.getElementById('lab-state-badge').textContent.includes('Deploying')"

ab wait --fn "[...document.querySelectorAll('#op-panel .step.current')].some((s) => s.textContent.includes('Deploy'))" >/dev/null
check "Deploy becomes the current step" "[...document.querySelectorAll('#op-panel .step.current')].some((s) => s.textContent.includes('Deploy'))"
ab wait --fn "document.querySelector('#op-panel .ns-log') && document.querySelector('#op-panel .ns-log').textContent.includes('containerlab deploy')" >/dev/null
check "the log shows the daemon lines with their time" "/\\d\\d:\\d\\d:\\d\\d containerlab deploy -t $NAME.clab.yml/.test(document.querySelector('#op-panel .ns-log').textContent)"
check "the claim line is there too" "document.querySelector('#op-panel .ns-log').textContent.includes('claimed by the daemon of $NAME')"
screenshot "lifecycle-progress.png"

# The end: the panel goes, the state is Running, a toast says so.
ab wait --fn "!document.getElementById('op-panel')" >/dev/null
check "the panel is gone, the lab is running" "document.getElementById('lab-state-badge').textContent.includes('Running')"
check "the end toast says the start is done" "document.getElementById('notify-container').textContent.includes('$NAME: Start lab done')"
check "Stop is offered now" "document.querySelector('[data-action=stop]') !== null"

# Activity tab: the start, expanded to its log.
ab click "a.tab[href='?tab=activity']" >/dev/null
ab wait "#lab-activity" >/dev/null
check "the Activity tab lists the start, a success" "document.querySelector('#lab-activity .p2-row').textContent.includes('Start lab') && document.querySelector('#lab-activity .p2-row .badge--green')"
ab click "#lab-activity .p2-row" >/dev/null
ab wait "#lab-activity .p2-detail .ns-log" >/dev/null
check "the row opens on the full log" "document.querySelector('#lab-activity .p2-row').classList.contains('open') && document.querySelector('#lab-activity .p2-detail .ns-log').textContent.includes('inspect: 2 containers running')"
check "success lines are green" "document.querySelector('#lab-activity .p2-detail .ns-log .ok') !== null"
screenshot "lifecycle-activity-tab.png"
ab click "#lab-activity .p2-row" >/dev/null
check "a second click folds it" "document.querySelector('#lab-activity .p2-detail').hidden"

# Admin Activity page.
ab cookies clear >/dev/null
login alice
ab open "$UI_BASE_URL/activity/" >/dev/null
check "the admin page lists the start of the lab" "[...document.querySelectorAll('#activity-rows .p2-row')].some((r) => r.textContent.includes('$NAME') && r.textContent.includes('Start lab'))"
ab fill "#activity-filters input[name=q]" "$NAME" >/dev/null
ab wait --fn "[...document.querySelectorAll('#activity-rows .p2-row')].every((r) => r.textContent.includes('$NAME'))" >/dev/null
check "the search keeps only this lab, the export follows" "document.getElementById('activity-export').getAttribute('href').includes('q=$NAME')"
js "[...document.querySelectorAll('#activity-rows .p2-row')].find((r) => r.textContent.includes('Start lab')).click()" >/dev/null
ab wait "#activity-rows .p2-detail .ns-log" >/dev/null
check "the row opens on its log" "document.querySelector('#activity-rows .p2-detail .ns-log').textContent.includes('Start lab of $NAME asked by bob')"
screenshot "lifecycle-activity.png"
