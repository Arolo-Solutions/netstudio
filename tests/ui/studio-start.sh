#!/usr/bin/env bash
# Browser scenario of the YAML preview, validation and start from the studio: on a draft lab
# of a fake host, add two nodes, Validate lists the result over the canvas, YAML shows
# the .clab.yml of the unsaved topology (nothing written), Start refuses a topology the save
# refuses, then saves the changes and opens the start dialog, whose start goes to the lab page.
# A deployed lab offers Stop. The host is played by apps/daemonapi/tests/fakedaemon.py (online
# only: no worker runs, so the start waits for its image check), with every library image
# already on it: the seed_demo copies have no archive to send, so the start would refuse them. Run by tests/ui/run.sh
# (`make ui-check scenario=studio-start`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-start-$$"
read -r HOST LAB TOKEN <<<"$(manage "
from apps.accounts.models import User
from apps.hosts.models import Host, HostImage
from apps.hosts.services import issue_enrollment_token
from apps.catalog.models import Image
from apps.labs.models import Lab
host = Host(name='$NAME', address='$NAME.example.com', port_range_start=42000, port_range_end=42999, mgmt_pool='172.30.0.0/16')
# Saved here, not with create_host: the demo host takes the only place of Core.
host.save()
token, _ = issue_enrollment_token(host)
# The library images of seed_demo have no archive: the start sends none, so they are on the host.
HostImage.objects.bulk_create(HostImage(host=host, image=image, present=True) for image in Image.objects.live().filter(status=Image.Status.READY))
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=host)
print(host.pk, lab.pk, token)")"
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($HOST $LAB)" >&2; exit 1; }

mkdir -p var
uv run python apps/daemonapi/tests/fakedaemon.py --server "$UI_BASE_URL" --token "$TOKEN" \
  --heartbeat 1 tests/fakedaemon/ui-lifecycle.yaml >var/ui-fakedaemon-start.log 2>&1 &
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
[ "$(manage "from apps.hosts.models import Host; print(Host.objects.get(pk=$HOST).status)")" = "online" ] || {
  echo "  FAIL: the fake host is not online, see var/ui-fakedaemon-start.log" >&2
  exit 1
}
echo "  pass: the fake host is online"

STUDIO="$UI_BASE_URL/labs/$LAB/studio"
stored() {
  manage "from apps.labs.models import Lab; lab = Lab.objects.get(pk=$LAB); print(lab.nodes.count(), lab.topology_version, lab.state)"
}

login bob
ab open "$STUDIO" >/dev/null
ab wait --fn "window.studio !== undefined" >/dev/null
check "the top bar has Validate, YAML, Start and Save" "['st-validate', 'st-yaml', 'st-start', 'st-save'].every((id) => document.getElementById(id))"
check "Start is disabled while the lab has no node" "document.getElementById('st-start').disabled"

# Two routers with the + button.
ROUTER=$(js "document.querySelector('.st-pal-group[data-group=router] [data-template]').dataset.template" | tr -d '"')
for _ in 1 2; do
  ab hover ".st-pal-item[data-template=\"$ROUTER\"]" >/dev/null
  ab click ".st-pal-item[data-template=\"$ROUTER\"] [data-add]" >/dev/null
done
check "r1 and r2 are added, not saved" "studio.model.nodes.size === 2 && studio.dirty"
check "Start is enabled once the lab has nodes" "!document.getElementById('st-start').disabled"

# Validate: the box over the canvas lists the result of the server.
ab click "#st-validate" >/dev/null
ab wait --fn "!document.getElementById('st-check').hidden" >/dev/null
check "Validate opens the validation box over the canvas" "document.querySelector('#st-canvas #st-check .st-check-head').textContent.includes('Validation')"
check "no error: the lab can be started, the warnings are listed" "/0 errors, [1-9]\\d* warnings? · memory/.test(document.querySelector('#st-check .st-check-counts').textContent) && document.querySelector('#st-check [data-check=warnings]') && document.querySelectorAll('#st-check .st-issue--warning').length > 0"
check "the node without links is one of them" "[...document.querySelectorAll('#st-check .st-issue')].some((b) => b.textContent.includes('r1') && b.textContent.includes('link'))"
js "[...document.querySelectorAll('#st-check .st-issue')].find((b) => b.textContent.includes('r2')).click()" >/dev/null
check "a click on an issue selects its node" "studio.selection.nodes.size === 1 && studio.model.node([...studio.selection.nodes][0]).name === 'r2'"
screenshot "studio-validate.png"
ab click "#st-check [data-check-close]" >/dev/null
check "the box closes" "document.getElementById('st-check').hidden"

# YAML preview of the unsaved topology.
ab click "#st-yaml" >/dev/null
ab wait --fn "!document.getElementById('st-yaml-copy').disabled" >/dev/null
check "the preview shows the .clab.yml of the topology as edited" "(() => { const t = document.getElementById('st-yaml-body').textContent; return t.startsWith('# Generated by NetStudio') && t.includes('name: $NAME') && t.includes('    r1:') && t.includes('    r2:') && t.includes('kind: '); })()"
check "it says the unsaved changes are included" "document.getElementById('st-yaml-sub').textContent.includes('unsaved changes included')"
[ "$(stored)" = "0 0 draft" ] && echo "  pass: nothing written by the preview" || { echo "  FAIL: stored $(stored)" >&2; exit 1; }
screenshot "studio-yaml.png"
escape
check "Esc closes the preview" "document.getElementById('st-yaml-modal').hidden"

# A duplicate name blocks the save: Start saves nothing and opens no dialog.
ab fill "#st-props [data-f=name]" "r1" >/dev/null
ab press Tab >/dev/null
check "r2 is renamed r1 in memory" "[...studio.model.nodes.values()].filter((n) => n.name === 'r1').length === 2"
ab click "#st-start" >/dev/null
ab wait --fn "document.getElementById('notify-container').textContent.includes('Not saved')" >/dev/null
check "Start is refused: not saved, the errors shown" "document.getElementById('notify-container').textContent.includes('Not saved') && studio.panel.issues.errors.length > 0 && !document.getElementById('m-start')"
[ "$(stored)" = "0 0 draft" ] && echo "  pass: nothing written, the lab is still a draft" || { echo "  FAIL: stored $(stored)" >&2; exit 1; }

# Fixed: Start saves first, then opens the start dialog.
ab fill "#st-props [data-f=name]" "r2" >/dev/null
ab press Tab >/dev/null
ab click "#st-start" >/dev/null
ab wait "#m-start" >/dev/null
check "Start saved the changes, then opened the start dialog" "!studio.dirty && document.querySelector('#m-start').textContent.includes('r1') && document.querySelector('#m-start').textContent.includes('r2')"
[ "$(stored)" = "2 1 draft" ] && echo "  pass: stored: 2 nodes, version 1" || { echo "  FAIL: stored $(stored)" >&2; exit 1; }
screenshot "studio-start.png"
ab click "#m-start button[type=submit]" >/dev/null
ab wait --fn "location.pathname === '/labs/$LAB/'" >/dev/null
ab wait --load networkidle >/dev/null 2>&1 || true
check "the start goes to the lab page, which confirms it" "document.getElementById('notify-container').textContent.includes('Start requested')"
[ "$(stored)" = "2 1 deploying" ] && echo "  pass: the lab is deploying" || { echo "  FAIL: stored $(stored)" >&2; exit 1; }

# While the start runs, the studio is locked and its Stop disabled.
ab open "$STUDIO" >/dev/null
ab wait --fn "window.studio !== undefined" >/dev/null
check "deploying: locked, Stop disabled, no Start" "studio.locked && document.getElementById('st-stop').disabled && !document.getElementById('st-start')"

# Running: Stop opens the stop dialog of the lab page.
manage "
from apps.labs.models import Lab
from apps.operations.models import Operation
Operation.objects.filter(lab_id=$LAB).update(status=Operation.Status.SUCCEEDED)
Lab.objects.filter(pk=$LAB).update(state=Lab.State.RUNNING)" >/dev/null
ab open "$STUDIO" >/dev/null
ab wait --fn "window.studio !== undefined" >/dev/null
ab click "#st-stop" >/dev/null
ab wait "#m-stop" >/dev/null
check "running: Stop opens the stop dialog" "document.querySelector('#m-stop').textContent.includes('Stop $NAME')"
ab click "#m-stop [data-close]" >/dev/null

# The stored file, from a locked studio: the preview of the deployed topology.
ab click "#st-yaml" >/dev/null
ab wait --fn "!document.getElementById('st-yaml-copy').disabled" >/dev/null
check "the preview of a running lab is its stored file" "document.getElementById('st-yaml-body').textContent.includes('    r2:') && document.getElementById('st-yaml-sub').textContent.includes('saved topology')"
