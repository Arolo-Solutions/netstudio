#!/usr/bin/env bash
# Browser check of the resource charts after the move of their rules to the server:
# the server sends each chart ready (lines and roles, limit band,
# empty text) and checks a custom period; usage-charts.js draws them and keeps the time zone
# and the default values of the period form. Samples are written in the database
# for a lab of its own and taken away at the end. Run by tests/ui/run.sh
# (`make ui-check scenario=charts`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-charts-$$"
read -r LAB HOST SAMPLES < <(manage "
from datetime import timedelta
from django.utils import timezone
from apps.accounts.models import User
from apps.catalog.models import Template
from apps.hosts.models import Host
from apps.labs.models import Lab, Node
from apps.hosts.models import HostSample, NodeSample
host = Host.objects.filter(status='online').order_by('id').first()
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=host, state='running')
app = Template.objects.filter(category='app').order_by('id').first()
now = timezone.now()
ids = []
for name in ('leaf1', 'leaf2'):
    node = Node.objects.create(lab=lab, template=app, name=name, image_reference=app.default_image, cpu=1, memory_mb=1024, runtime_state='running')
    for minutes in range(5, 0, -1):
        NodeSample.objects.create(host=host, lab=lab, node=node, lab_name='$NAME', node_name=name, sampled_at=now - timedelta(minutes=minutes), cpu_percent=10.0 + minutes, memory_used_bytes=200 * 1024**2, memory_limit_bytes=1024**3)
for minutes in range(5, 0, -1):
    ids.append(HostSample.objects.create(host=host, sampled_at=now - timedelta(minutes=minutes), cpu_percent=20.0, memory_used_bytes=4 * 1024**3, memory_total_bytes=16 * 1024**3, disk_used_bytes=10 * 1024**3, disk_total_bytes=100 * 1024**3).pk)
print(lab.pk, host.pk, ','.join(map(str, ids)))")
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($LAB)" >&2; exit 1; }
trap 'manage "from apps.labs.models import Lab; from apps.hosts.models import HostSample; HostSample.objects.filter(pk__in=[$SAMPLES]).delete(); Lab.objects.filter(pk=$LAB).delete()" >/dev/null' EXIT
LEGEND() { echo "[...document.querySelectorAll('[data-chart=$1] .apexcharts-legend-text')].map((e) => e.textContent).join('|')"; }

login bob
echo "-- the Nodes tab of a lab: the stacks the server sends"
ab open "$UI_BASE_URL/labs/$LAB/?tab=nodes" >/dev/null
ab wait --fn "!!document.querySelector('[data-chart=lab-memory] svg')" >/dev/null
check "CPU stacks the two nodes" "$(LEGEND lab-cpu) === 'leaf1|leaf2'"
check "memory adds the limit of the server" "$(LEGEND lab-memory) === 'leaf1|leaf2|Memory limit'"

echo "-- a custom period is checked by the server"
ab click "#lab-usage button[data-range=custom]" >/dev/null
check "the form gets its default values in the browser" "!!document.querySelector('#lab-usage [data-usage-custom] [name=from]').value"
js "document.querySelector('#lab-usage [data-usage-custom] [name=from]').value = ''; true" >/dev/null
ab click "#lab-usage [data-usage-custom] button[type=submit]" >/dev/null
ab wait --fn "document.querySelector('[data-chart=lab-cpu]').textContent.includes('needs a start')" >/dev/null 2>&1 || true
check "no start: the 400 message of the server" "document.querySelector('[data-chart=lab-cpu]').textContent === 'A custom range needs a start and an end.'"
js "(() => { const f = document.querySelector('#lab-usage [data-usage-custom]'); const ago = (h) => { const d = new Date(Date.now() - h * 3600e3); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); }; f.querySelector('[name=from]').value = ago(100); f.querySelector('[name=to]').value = ago(99); return true; })()" >/dev/null
ab click "#lab-usage [data-usage-custom] button[type=submit]" >/dev/null
ab wait --fn "document.querySelector('[data-chart=lab-cpu]').textContent.includes('this period')" >/dev/null 2>&1 || true
check "a period without sample: the empty text of the server" "document.querySelector('[data-chart=lab-cpu]').textContent === 'No sample in this period.'"

echo "-- the Overview of the host: the machine, then each lab"
login alice
ab open "$UI_BASE_URL/hosts/$HOST/" >/dev/null
ab wait --fn "!!document.querySelector('[data-chart=cpu] svg')" >/dev/null
check "CPU: the machine, then the lab" "$(LEGEND cpu).startsWith('Machine|') && $(LEGEND cpu).includes('$NAME')"
check "disk: one line, no legend" "!!document.querySelector('[data-chart=disk] svg') && $(LEGEND disk) === ''"
screenshot "charts.png"
