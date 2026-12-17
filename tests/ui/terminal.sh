#!/usr/bin/env bash
# Browser check of the end of a web terminal after the move of its texts to the server:
# the badge of the bar is the server's, and the box of an ended session
# is a partial (GET /terminals/<token>/ended) that, for a capture, asks for itself every 3 s
# until the pcap or its error is known. No lab host needed: the sessions are written ended in
# the database, never opened. Run by tests/ui/run.sh (`make ui-check scenario=terminal`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-term-$$"
read -r LAB CAPTURE SSH < <(manage "
from django.utils import timezone
from apps.accounts.models import User
from apps.catalog.models import Template
from apps.hosts.models import Host
from apps.labs.models import Lab, Node
from apps.terminals.models import TerminalSession
user = User.objects.get(username='bob')
host = Host.objects.filter(status='online').order_by('id').first()
lab = Lab.objects.create(name='$NAME', owner=user, host=host, state='running')
router = Template.objects.filter(category='router').order_by('id').first()
node = Node.objects.create(lab=lab, template=router, name='r1', image_reference=router.default_image, cpu=1, memory_mb=1024, runtime_state='running')
now = timezone.now()
common = dict(lab=lab, node=node, host=host, user=user, status='ended', end_reason='closed by the user', browser_seen_at=now, last_input_at=now, ended_at=now)
capture = TerminalSession.objects.create(method='capture', target='r1 e1-1', capture_interface='e1-1', **common)
ssh = TerminalSession.objects.create(method='ssh', target='admin@r1', **common)
print(lab.pk, capture.token, ssh.token)")
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($LAB)" >&2; exit 1; }
trap 'manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).delete()" >/dev/null' EXIT
BOX="document.querySelector('[data-term-ended] .ns-term__ended-box')"

login bob
echo "-- an ended capture waits for its pcap"
ab open "$UI_BASE_URL/terminals/$CAPTURE/" >/dev/null
ab wait --fn "!!$BOX" >/dev/null
check "the badge of the bar is the server's" "document.querySelector('[data-term-state]').textContent === 'Ended' && document.querySelector('[data-term-state]').className === 'badge--rose'"
check "the box says why it ended and that the pcap comes" "$BOX.textContent.includes('Capture ended') && $BOX.textContent.includes('Closed by the user.') && $BOX.textContent.includes('The pcap arrives in a moment') && $BOX.getAttribute('hx-trigger') === 'every 3s'"
manage "from apps.terminals.models import TerminalSession; TerminalSession.objects.filter(token='$CAPTURE').update(pcap_error='tcpdump wrote nothing', packets=3)" >/dev/null
ab wait --fn "$BOX.textContent.includes('No pcap')" >/dev/null
check "the next poll says why there is no pcap, and stops" "$BOX.textContent.includes('No pcap: tcpdump wrote nothing.') && !$BOX.hasAttribute('hx-trigger')"
check "the count of tcpdump is in the bar" "document.querySelector('[data-term-count]').textContent === '3 packets'"

echo "-- an ended terminal offers Reconnect"
ab open "$UI_BASE_URL/terminals/$SSH/" >/dev/null
ab wait --fn "!!$BOX" >/dev/null
check "Session ended, the reason, Reconnect posted by htmx" "$BOX.textContent.includes('Session ended') && $BOX.textContent.includes('Closed by the user.') && !!$BOX.querySelector('[data-term-reconnect][hx-post]')"
screenshot "terminal.png"
