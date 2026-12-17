#!/usr/bin/env bash
# Browser check of the built-in stack icons: the server sends them in the JSON script
# `template-icons` ({% template_icons %}, SVG files of static/img/netmap/) and template-icons.js
# registers them in NetMap on the lab page and in the studio; no icon is written in JavaScript.
# Run by tests/ui/run.sh (`make ui-check scenario=stack-icons`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-stack-icons-$$"
LAB=$(manage "
from apps.accounts.models import User
from apps.hosts.models import Host
from apps.labs.models import Lab
lab = Lab.objects.create(name='$NAME', owner=User.objects.get(username='bob'), host=Host.objects.order_by('id').first())
print(lab.pk)")
[[ "$LAB" =~ ^[0-9]+$ ]] || { echo "  FAIL: lab not created ($LAB)" >&2; exit 1; }
trap 'manage "from apps.labs.models import Lab; Lab.objects.filter(pk=$LAB).delete()" >/dev/null' EXIT

ICONS="['stack-prelude', 'stack-arolo', 'stack-database', 'stack-pc'].every((n) => NetMap.hasIcon(n))"

login bob

for page in "" "/studio"; do
  echo "-- /labs/<id>$page"
  ab open "$UI_BASE_URL/labs/$LAB$page" >/dev/null
  ab wait --fn "!!window.NetMap && $ICONS" >/dev/null 2>&1 || true
  check "the four stack icons are registered in NetMap" "!!window.NetMap && $ICONS"
  check "the icons come from the server" \
    "'stack-pc' in JSON.parse(document.getElementById('template-icons').textContent)"
  check "no stack-icons.js" "!document.querySelector('script[src*=\"stack-icons\"]')"
done
screenshot "stack-icons-studio.png"
