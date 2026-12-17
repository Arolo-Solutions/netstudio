#!/usr/bin/env bash
# Browser scenario of Apply now: a running lab on a fake host with a pending port forward;
# the Access tab opens the Apply now dialog with every loss it warns about; the redeploy extracts
# the configurations, leaf1 fails (tests/fakedaemon/lab-redeploy.yaml), the progress panel asks
# to go on or cancel; going on redeploys the lab and the rule is deployed. The library images
# of seed_demo have no archive to send, so they are marked present on the fake host (as in
# studio-start); a refused start stops the scenario with its reason. Run by tests/ui/run.sh
# (`make ui-check scenario=apply`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-apply-$$"
read -r HOST LAB TOKEN <<<"$(manage "
from apps.accounts.models import Team, User
from apps.catalog.models import Template
from apps.hosts.models import Host, HostImage
from apps.hosts.services import issue_enrollment_token
from apps.catalog.models import Image
from apps.labs.models import Lab, LabShare, Node
host = Host(name='$NAME', address='$NAME.example.com', port_range_start=42000, port_range_end=42999, mgmt_pool='172.30.0.0/16')
# Saved here, not with create_host: the demo host takes the only place of Core.
host.save()
token, _ = issue_enrollment_token(host)
# The library images of seed_demo have no archive: the start sends none, so they are on the host.
HostImage.objects.bulk_create(HostImage(host=host, image=image, present=True) for image in Image.objects.live().filter(status=Image.Status.READY))
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=host)
template = Template.objects.get(kind=Template.Kind.NOKIA_SRLINUX)
for name in ('leaf1', 'spine1'):
    Node.objects.create(lab=lab, template=template, name=name, image_reference=template.default_image, cpu=template.cpu, memory_mb=template.memory_mb)
LabShare.objects.create(lab=lab, user=User.objects.get(username='sarah'), access='read')
LabShare.objects.create(lab=lab, team=Team.objects.get(name='Network team'), access='write')
print(host.pk, lab.pk, token)")"
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($HOST $LAB)" >&2; exit 1; }

mkdir -p var
uv run python apps/daemonapi/tests/fakedaemon.py --server "$UI_BASE_URL" --token "$TOKEN" \
  --heartbeat 1 tests/fakedaemon/lab-redeploy.yaml >var/ui-fakedaemon-apply.log 2>&1 &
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

state() { manage "from apps.labs.models import Lab; print(Lab.objects.get(pk=$LAB).state)"; }
for _ in $(seq 1 30); do
  [ "$(manage "from apps.hosts.models import Host; print(Host.objects.get(pk=$HOST).status)")" = "online" ] && break
  sleep 1
done

# Start the lab (no Celery worker here: the scenario plays the image update step), then add
# an SSH rule on spine1: pending.
STARTED=$(manage "
from apps.accounts.models import User
from apps.labs.models import Lab
from apps.operations.services import LabActionRefused
from apps.operations.services.labs import continue_start, start_lab
lab = Lab.objects.get(pk=$LAB)
try:
    operation = start_lab(lab, User.objects.get(username='bob'))
except LabActionRefused as exc:
    print('refused: ' + ' '.join(str(exc).split()))
else:
    continue_start(operation.pk)
    print('started')")
[ "$STARTED" = "started" ] || { echo "  FAIL: start_lab: ${STARTED:-no answer (see manage.py shell)}" >&2; exit 1; }
for _ in $(seq 1 40); do [ "$(state)" = "running" ] && break; sleep 0.5; done
[ "$(state)" = "running" ] || { echo "  FAIL: the lab is $(state), see var/ui-fakedaemon-apply.log" >&2; exit 1; }
manage "
from apps.accounts.models import User
from apps.labs.models import Lab
from apps.labs.services.forwards import NewForward, change_forwards
lab = Lab.objects.get(pk=$LAB)
change_forwards(lab, [NewForward(lab.nodes.get(name='spine1'), 22, description='SSH')], user=User.objects.get(username='bob'))" >/dev/null
echo "  pass: the lab runs with a pending rule"

LAB_URL="$UI_BASE_URL/labs/$LAB/"
login bob
ab open "${LAB_URL}?tab=access" >/dev/null
check "the Access tab offers Apply now" "[...document.querySelectorAll('.lab-pending button')].some((b) => b.textContent.includes('Apply now') && !b.disabled)"
js "[...document.querySelectorAll('.lab-pending button')].find((b) => b.textContent.includes('Apply now')).click()" >/dev/null
ab wait "#m-apply" >/dev/null
check "the dialog title counts the change" "document.getElementById('m-apply-title').textContent.includes('Redeploy $NAME to apply 1 port forward change?')"
check "the change with its access address" "document.getElementById('apply-list').textContent.includes('spine1:22/tcp') && document.getElementById('apply-list').textContent.includes('$NAME.example.com:42000')"
check "every loss of a redeploy is listed" "['Every node restarts', 'Open sessions are cut', 'Running state is lost', 'Other people lose their sessions too', 'No image update'].every((t) => document.getElementById('m-apply').textContent.includes(t))"
check "the shares are named" "document.getElementById('m-apply').textContent.includes('shared with Network team and Sarah M. They get')"
check "the extraction is checked, the button names the lab" "document.querySelector('#m-apply input[name=extract_configs]').checked && document.querySelector('#m-apply button[type=submit]').textContent.includes('Redeploy $NAME')"
screenshot "apply-dialog.png"

ab click "#m-apply button[type=submit]" >/dev/null
ab wait --fn "document.getElementById('redeploy-waiting') !== null" >/dev/null
check "the redeploy waits: leaf1 failed, nothing stopped" "document.getElementById('redeploy-waiting').textContent.includes('leaf1') && document.getElementById('redeploy-waiting').textContent.includes('nothing is stopped yet')"
check "the panel title, no status badge while it waits" "document.querySelector('#op-panel h2').textContent.includes('Applying the port forward changes') && !document.querySelector('#op-panel .phead .badge--amber')"
check "the lab still runs" "document.getElementById('lab-state-badge').textContent.includes('Running')"
screenshot "apply-waiting.png"

js "[...document.querySelectorAll('#redeploy-waiting button')].find((b) => b.textContent.includes('Go on without')).click()" >/dev/null
ab wait --fn "!document.getElementById('op-panel')" >/dev/null
check "the end toast says Apply now is done" "document.getElementById('notify-container').textContent.includes('$NAME: Apply now done, no configuration from leaf1')"
check "the lab runs again, no pending change" "document.getElementById('lab-state-badge').textContent.includes('Running') && !document.querySelector('.lab-pending-chip')"
ab open "${LAB_URL}?tab=access" >/dev/null
check "the rule is deployed: its ssh command is shown" "document.body.textContent.includes('ssh admin@$NAME.example.com -p 42000') && !document.querySelector('.lab-pending')"
