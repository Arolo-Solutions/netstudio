#!/usr/bin/env bash
# Browser check of the New template form filled from the kind and the category: the page
# posts the form to templates:refill, which fills the fields on the server
# (apps/catalog/services/template_refill.py) and swaps them back out of band; template-form.js
# only notes the fields the user changed. The template saved at the end is deleted. Run by
# tests/ui/run.sh (`make ui-check scenario=template-form`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-template-form-$$"
cleanup_template() {
  manage "from apps.catalog.models import Template; Template.objects.filter(name='$NAME').delete()" >/dev/null
}
trap cleanup_template EXIT

# until <js boolean>: waits for the swap that makes it true.
until_true() { ab wait --fn "$1" >/dev/null 2>&1 || true; }
value() { echo "document.querySelector('[name=$1]').value"; }
marked() { echo "!!document.querySelector('label[for=id_$1] .ct-kind-mark')"; }
note() { echo "(document.getElementById('kind-note').textContent || '')"; }

login alice

# tab <name>: opens a tab of the page (the fields are in tabs).
tab() { ab click "[data-tab-target=$1]" >/dev/null; }

echo "-- a kind fills the fields, with marks and a note"
ab open "$UI_BASE_URL/templates/new" >/dev/null
ab wait --load networkidle >/dev/null 2>&1 || true
check "no note on a new form" "$(note) === ''"
ab select "#id_kind" "nokia_srlinux" >/dev/null
until_true "$(note).includes('filled from nokia_srlinux')"
check "the note counts the values filled" "/^\\d+ values filled from nokia_srlinux/.test($(note).trim())"
check "the vendor is filled" "$(value vendor) === 'Nokia'"
check "the category is filled" "$(value category) === 'router'"
check "the type is filled" "$(value clab_type) === 'ixr-d2l'"
check "the filled vendor shows the kind mark" "$(marked vendor)"
check "the name has no mark" "!$(marked name)"
tab image
ab click "#f-default_image .as-trigger" >/dev/null
check "the swapped image list opens (set up again on htmx:load)" \
  "document.querySelector('#f-default_image .advanced-select').classList.contains('is-open')"
escape

echo "-- a value the user changed is kept on another kind"
tab general
ab fill "#id_vendor" "My vendor" >/dev/null
check "the vendor is noted as touched" "$(value touched).split(',').includes('vendor')"
check "its mark is gone at once" "!$(marked vendor)"
ab select "#id_kind" "arista_ceos" >/dev/null
until_true "$(note).includes('filled from arista_ceos')"
check "the vendor typed is kept" "$(value vendor) === 'My vendor'"
check "the interface pattern follows the kind" "$(value if_pattern) === 'eth{n}'"
check "the type of the previous kind is emptied" "$(value clab_type) === ''"
check "only one note" "document.querySelectorAll('#kind-note').length === 1"

echo "-- the category moves the icon, the services and the extraction"
check "SSH on 22/tcp is proposed" "$(value svc_service) === 'ssh' && $(value svc_port) === '22'"
ab select "#id_category" "app" >/dev/null
until_true "$(value netmap_type) === 'server'"
check "App takes the server icon" "$(value netmap_type) === 'server'"
check "App drops SSH" "document.querySelectorAll('#svc-rows .ns-row').length === 0"
check "App turns extraction off and locks it" \
  "!document.getElementById('id_config_extraction').checked && document.getElementById('id_config_extraction').disabled"
check "the note of the kind stays" "$(note).includes('filled from arista_ceos')"
ab select "#id_category" "router" >/dev/null
until_true "$(value netmap_type) === 'router'"
check "Router takes the router icon back" "$(value netmap_type) === 'router'"
check "Router proposes SSH again" "$(value svc_service) === 'ssh' && $(value svc_port) === '22'"
check "extraction is on again" \
  "document.getElementById('id_config_extraction').checked && !document.getElementById('id_config_extraction').disabled"
screenshot "template-form.png"

echo "-- the filled form saves"
tab general
ab fill "#id_name" "$NAME" >/dev/null
js "(() => { const s = document.getElementById('id_default_image'); s.value = [...s.options].find((o) => o.value).value; s.dispatchEvent(new Event('change', { bubbles: true })); return s.value; })()" >/dev/null
tab image
ab fill "#id_if_max" "8" >/dev/null
ab fill "#id_cpu" "1" >/dev/null
ab fill "#id_memory_gb" "1" >/dev/null
ab click "#template-form button[type=submit]" >/dev/null
until_true "/^\\/templates\\/\\d+\\/$/.test(location.pathname)"
check "the template page opens after the save" "/^\\/templates\\/\\d+\\/$/.test(location.pathname)"
SAVED=$(manage "from apps.catalog.models import Template; t = Template.objects.get(name='$NAME'); print(t.kind, t.vendor, t.category, list(t.services.values_list('service', flat=True)), t.port_forwards.count(), sep='|')")
if [ "$SAVED" = "arista_ceos|My vendor|router|['ssh']|0" ]; then
  echo "  pass: saved with the kind, the vendor typed, the category and the SSH service"
else
  echo "  FAIL: saved as $SAVED" >&2
  exit 1
fi
check "the saved page marks the fields equal to the kind" "$(marked if_pattern) && !$(marked vendor)"

echo "-- on a saved template only the values of the previous kind move"
tab general
ab select "#id_kind" "cisco_xrd" >/dev/null
until_true "$(note).includes('filled from cisco_xrd')"
check "the vendor typed is kept" "$(value vendor) === 'My vendor'"
check "the pattern of the previous kind moves" "$(value if_pattern) === 'Gi0-0-0-{n}'"
check "XRd keeps extraction on (7c415f2)" "!document.getElementById('id_config_extraction').disabled && document.getElementById('id_config_extraction').checked"
ab select "#id_kind" "linux" >/dev/null
until_true "$(note).includes('filled from linux')"
check "linux locks extraction off" "document.getElementById('id_config_extraction').disabled"
