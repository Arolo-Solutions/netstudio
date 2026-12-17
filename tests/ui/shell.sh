#!/usr/bin/env bash
# Browser check of the shell feedback: a failed htmx request shows an error toast, whether the server
# answers with an error status or does not answer at all.
# Run by tests/ui/run.sh (`make ui-check scenario=shell`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

LAB=$(manage "
from apps.labs.models import Lab
print(Lab.objects.order_by('id').values_list('id', flat=True).first())")
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: no demo lab ($LAB)" >&2; exit 1; }

toasts='[...document.querySelectorAll("#notify-container .ns-toast__text")].map(e => e.textContent)'

login alice
ab open "$UI_BASE_URL/labs/$LAB/" >/dev/null

# An error status (404 here; 5xx goes through the same handler) is not swapped: a toast says so.
ab eval "htmx.ajax('GET', '/labs/999999999/', {target: '#tab-content'}).catch(() => 0)" >/dev/null
ab wait ".ar-toast .bad" >/dev/null
check "a 404 shows an error toast" "$toasts.some(t => t.startsWith('Not found'))"

# No answer at all: the tab request is aborted as if the server were down.
ab network route "**/labs/$LAB/?tab=nodes*" --abort >/dev/null
ab eval "document.querySelector('a.tab[href*=\"tab=nodes\"]').click()" >/dev/null
ab wait --text "Server unreachable" >/dev/null
check "an unreachable server shows an error toast" "$toasts.some(t => t.startsWith('Server unreachable'))"
ab eval "document.querySelector('a.tab[href*=\"tab=nodes\"]').click()" >/dev/null
check "the same failure is not stacked twice" "$toasts.filter(t => t.startsWith('Server unreachable')).length === 1"
ab network unroute >/dev/null

# A toast covers the action buttons of the last rows at the bottom right: clicks go through it.
ab eval "window.NetStudio.toast('ceos:4.34.1F: up to date', 'success')" >/dev/null
check "a click on a toast reaches the page below it" "(() => { const t = document.querySelector('#notify-container .ar-toast:last-child').getBoundingClientRect(); const hit = document.elementFromPoint(t.x + t.width / 2, t.y + t.height / 2); return hit && !hit.closest('#notify-container'); })()"

# A toast shown while a dialog is open is drawn above the blurred modal backdrop.
ab open "$UI_BASE_URL/teams/" >/dev/null
ab eval "document.querySelector('a[hx-get*=\"/edit\"]').click()" >/dev/null
ab wait ".ns-modal" >/dev/null
ab eval "window.NetStudio.toast('Server unreachable. Check your connection, then try again.', 'error')" >/dev/null
check "a toast is above an open dialog" "Number(getComputedStyle(document.getElementById('notify-container')).zIndex) > Number(getComputedStyle(document.querySelector('.ns-modal')).zIndex)"

# A long word (a team name without spaces) wraps inside the toast: the toast keeps its width
# and does not cover the rail or run off the right edge.
long=$(printf 'Network%.0s' $(seq 1 22))
ab eval "window.NetStudio.toast('Team $long created: add its members', 'success')" >/dev/null
check "a long word wraps inside its toast" "(() => { const t = [...document.querySelectorAll('#notify-container .ar-toast')].pop().getBoundingClientRect(); return t.width <= 520 && t.right <= window.innerWidth && document.documentElement.scrollWidth <= window.innerWidth; })()"
