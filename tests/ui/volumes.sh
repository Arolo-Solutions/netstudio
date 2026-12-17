#!/usr/bin/env bash
# Browser scenario of the volumes and the lab deletion: the Nodes tab, the Settings tab, the
# duplicate dialog and the host Volumes tab. A stopped lab with an
# app and two volumes on a host without daemon (the jobs stay queued): Clear from the Nodes tab,
# the Delete panel and dialog, the duplicate dialog, the host Volumes tab with an orphan.
# Run by tests/ui/run.sh (`make ui-check scenario=volumes`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-vol-$$"
read -r HOST LAB <<<"$(manage "
from django.utils import timezone
from apps.accounts.models import User
from apps.catalog.models import Template
from apps.hosts.models import Host, OrphanVolume
from apps.labs.models import Lab, Node, NodeVolume
host = Host.objects.create(name='$NAME', address='$NAME.example.com', port_range_start=42000, port_range_end=42999, mgmt_pool='172.30.0.0/16', status='online')
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=host, description='Collector with its database')
Lab.objects.filter(pk=lab.pk).update(state='stopped')
template = Template.objects.filter(kind=Template.Kind.LINUX, category='app').order_by('id').first()
app = Node.objects.create(lab=lab, template=template, name='app1', image_reference=template.default_image, cpu=template.cpu, memory_mb=template.memory_mb)
now = timezone.now()
NodeVolume.objects.create(node=app, name='data', path='/var/lib/collector', created_on_host_at=now, size_bytes=1503238553, size_seen_at=now)
NodeVolume.objects.create(node=app, name='config', path='/etc/collector', created_on_host_at=now, size_bytes=24576, size_seen_at=now)
OrphanVolume.objects.create(host=host, name='netstudio-9-17', lab_id=9, size_bytes=325058560, ref_count=0, seen_at=now)
print(host.pk, lab.pk)")"
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($HOST $LAB)" >&2; exit 1; }

cleanup_lab() {
  manage "
from apps.hosts.models import Host
from apps.labs.models import Lab
from apps.operations.models import Operation
Operation.objects.filter(host_id=$HOST).delete()
Lab.objects.filter(host_id=$HOST).delete()
Host.objects.filter(pk=$HOST).delete()" >/dev/null
}
trap cleanup_lab EXIT

LAB_URL="$UI_BASE_URL/labs/$LAB/"
login bob

# Nodes tab: sizes and the Clear button, then the Clear dialog.
ab open "${LAB_URL}?tab=nodes" >/dev/null
check "the Nodes tab shows the volume sizes" "/1\\.4\\sGB/.test(document.body.textContent) && /24\\.0\\sKB/.test(document.body.textContent)"
check "each volume has a Clear button" "document.querySelectorAll('[data-action=clear-volume]').length === 2"
screenshot "volumes-lab-nodes.png"
ab eval "document.querySelectorAll('[data-action=clear-volume]')[1].click()" >/dev/null
ab wait "#m-clear" >/dev/null
check "the Clear dialog names the volume and its size" "document.querySelector('#m-clear').textContent.includes('app1:config') && /24\\.0\\sKB/.test(document.querySelector('#m-clear').textContent)"
screenshot "volumes-clear.png"
ab click "#m-clear button[type=submit]" >/dev/null
ab wait --text "cleared, empty at next start" >/dev/null
check "the volume shows cleared, the other Clear waits for the operation" "document.body.textContent.includes('cleared, empty at next start') && document.querySelectorAll('[data-action=clear-volume]').length === 0"
check "the progress panel shows the clear" "document.body.textContent.includes('Clearing a volume')"

# The clear stays queued (no daemon): end it, so that the lab can be deleted below.
manage "
from apps.operations.models import Operation
for operation in Operation.objects.filter(lab_id=$LAB, status='queued'):
    operation.finish('cancelled', 'UI check')" >/dev/null

# Duplicate dialog from the More menu.
ab open "$LAB_URL" >/dev/null
ab click "#lab-more summary" >/dev/null
ab click "[data-action=duplicate]" >/dev/null
ab wait "#m-duplicate" >/dev/null
check "the duplicate dialog proposes a name and the same host" "document.querySelector('#m-duplicate input[name=name]').value === '$NAME-copy' && document.querySelector('#m-duplicate').textContent.includes('(same host)')"
check "the duplicate dialog says the volume data is not copied" "document.querySelector('#m-duplicate').textContent.includes('Volume data is not copied')"
screenshot "volumes-duplicate.png"
ab click "#m-duplicate button[type=submit]" >/dev/null
ab wait --text "Lab duplicated as $NAME-copy" >/dev/null
check "the copy opens as a draft" "location.pathname !== '/labs/$LAB/' && document.body.textContent.includes('$NAME-copy')"

# Settings tab: the danger panel and the delete dialog.
ab open "${LAB_URL}?tab=settings" >/dev/null
check "the Settings tab has the Delete panel naming the volumes" "document.querySelector('.lab-danger').textContent.includes('app1:data') && /1\\.4\\sGB/.test(document.querySelector('.lab-danger').textContent)"
screenshot --full "volumes-lab-settings.png"
ab click ".lab-danger [data-action=delete]" >/dev/null
ab wait "#m-delete" >/dev/null
check "the delete dialog names the volumes" "document.querySelector('#m-delete').textContent.includes('app1:data')"
screenshot "volumes-delete.png"
ab click "#m-delete button[type=submit]" >/dev/null
ab wait --text "Deletion of $NAME queued" >/dev/null
check "the lab list opens with the deletion queued" "location.pathname === '/' && document.body.textContent.includes('Deletion of $NAME queued')"

# Host page, Volumes tab (administrator).
ab close >/dev/null 2>&1 || true
login alice
ab open "$UI_BASE_URL/hosts/$HOST/?tab=volumes" >/dev/null
check "the Volumes tab lists the lab volumes and the orphan" "document.body.textContent.includes('/var/lib/collector') && document.body.textContent.includes('Orphan') && /310\\.0\\sMB/.test(document.body.textContent)"
check "the orphan has a Remove button" "!!document.querySelector('[data-action=remove-volume]')"
screenshot --full "volumes-host-volumes.png"
ab click "[data-action=remove-volume]" >/dev/null
ab wait "#m-volume-remove" >/dev/null
ab click "#m-volume-remove button[type=submit]" >/dev/null
ab wait --text "Removal queued" >/dev/null
check "the orphan removal is queued" "document.body.textContent.includes('Removal queued for netstudio-9-17')"
