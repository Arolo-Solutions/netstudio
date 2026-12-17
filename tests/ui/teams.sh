#!/usr/bin/env bash
# Browser scenario of the Teams and users page: the rail entry,
# the Teams tab, a member picked then removed in the team dialog, and the
# role of a user changed from the Users tab. seed_demo (run by tests/ui/run.sh) puts the demo
# teams and roles back at the next run; the scenario also puts them back at its end.
# Run by tests/ui/run.sh (`make ui-check scenario=teams`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

restore() {
  manage "
from apps.accounts.models import TeamMembership, User
from apps.accounts.services import set_role
amine = User.objects.get(username='amine')
TeamMembership.objects.filter(team__name='Network team', user=amine).delete()
set_role(amine, 'lab_user')
from apps.accounts.models import Team
Team.objects.filter(name__startswith='Long-team-name-').delete()" >/dev/null
}
trap restore EXIT

toasts='[...document.querySelectorAll("#notify-container .ns-toast__text")].map(e => e.textContent)'

login alice
ab open "$UI_BASE_URL/" >/dev/null
check "the Teams rail entry is a link" "document.querySelector('.ar-rail__link[href=\"/teams/\"]') && !document.querySelector('.ar-rail__link.is-disabled')"
ab click ".ar-rail__link[href=\"/teams/\"]" >/dev/null
ab wait "#teams-pane" >/dev/null
check "the Teams tab lists the demo teams and their labs" "['Network team', 'Prelude dev', 'Trainees', 'bgp-peering'].every(t => document.querySelector('#teams-pane').textContent.includes(t))"
screenshot "teams.png"

# Pick Amine K. in the Network team dialog (it has no members panel),
# then remove him.
AMINE=$(manage "from apps.accounts.models import User; print(User.objects.get(username='amine').pk)")
TEAM=$(manage "from apps.accounts.models import Team; print(Team.objects.get(name='Network team').pk)")
check "no members panel" "!document.querySelector('#team-members')"
ab click "#team-$TEAM .p2-model" >/dev/null
ab wait "#team-modal" >/dev/null
# Members is an advanced select (static/js/advanced-select.js): pick the item, a chip shows.
js "(() => { const w = document.querySelector('#team-modal [name=members]').closest('.advanced-select'); w.querySelector('.as-trigger').click(); w.querySelector('.as-item[data-value=\"$AMINE\"]').click(); return 1; })()" >/dev/null
check "the member is picked and posted" "[...document.querySelector('#team-modal [name=members]').selectedOptions].some(o => o.value === '$AMINE') && !document.querySelector('#team-modal .as-chip[data-value=\"$AMINE\"]').hidden"
js "document.querySelector('#team-modal button[type=submit]').click()" >/dev/null
ab wait --text "Team Network team saved" >/dev/null
check "the member count follows" "document.querySelector('#team-$TEAM .p2-num').textContent.trim() === '5'"
ab click "#team-$TEAM .p2-model" >/dev/null
ab wait "#team-modal" >/dev/null
js "document.querySelector('#team-modal .as-chip[data-value=\"$AMINE\"] .as-chip-remove').click()" >/dev/null
check "removing the chip unpicks the member" "![...document.querySelector('#team-modal [name=members]').selectedOptions].some(o => o.value === '$AMINE')"
js "document.querySelector('#team-modal button[type=submit]').click()" >/dev/null
ab wait --fn "document.querySelector('#team-$TEAM .p2-num').textContent.trim() === '4'" >/dev/null
check "the member is gone" "!document.querySelector('#team-$TEAM .p2-num').title.includes('Amine K.')"

# Users tab: Amine K. becomes a viewer; the own role cannot be changed.
ab click "#team-tabs .tab:nth-child(2)" >/dev/null
ab wait "#users-pane" >/dev/null
ab select "#user-$AMINE select" "viewer" >/dev/null
ab wait --text "is now Viewer" >/dev/null
check "the role is saved" "$(manage "from apps.accounts.models import User; from apps.accounts.services import get_role; print(str(get_role(User.objects.get(username='amine'))) == 'viewer')" | tr 'TF' 'tf')"
check "the own role select is disabled" "[...document.querySelectorAll('#users-pane select:disabled')].length === 1"
check "toasts were shown" "$toasts.length >= 1"

# A 150-character team name without spaces wraps: Members, Labs and the actions stay on screen.
LONG=$(manage "
from apps.accounts.models import Team
print(Team.objects.create(name='Long-team-name-' + 'x' * 135).pk)")
ab open "$UI_BASE_URL/teams/?tab=teams" >/dev/null
check "a long team name does not widen the page" "document.documentElement.scrollWidth <= window.innerWidth"
check "the actions of its row stay visible" "document.querySelector('#team-$LONG .p2-actions').getBoundingClientRect().right <= document.querySelector('.tm-layout .p2-scroll-x').getBoundingClientRect().right"
