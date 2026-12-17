#!/usr/bin/env bash
# Browser check of the folders of a pack source page: the caret reads what a folder holds by htmx
# (`hx-get`, `click once`, pack/partials/source_preview.html), its steps are shown read only by
# the server (pack/partials/steps_readonly.html, no editor), a second click closes without reading
# again, the folder named in the address (#folder-x) opens by itself, and a read that fails
# (request aborted) shows a "Try again" line that reads it again. A local repository (file://) with two packs, under
# var/, deleted at the end. Run by tests/ui/run.sh (`make ui-check scenario=pack-folders`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="ui-pack-folders-$$"
ROOT="$PWD/var/$NAME"
mkdir -p "$ROOT"
SOURCE=$(manage "
from pathlib import Path
from apps.catalog.models import PackSource
from apps.catalog.tests.test_pack_git import STEP, Repo
repo = Repo(Path('$ROOT'))
repo.pack('a', 'Alpha', steps=[STEP, STEP], files={'m.json': '1'})
repo.pack('b', 'Beta')
repo.commit()
print(PackSource.objects.create(name='$NAME', url=repo.url, auth=PackSource.Auth.NONE).pk)")
[[ "$SOURCE" =~ ^[0-9]+$ ]] || { echo "  FAIL: source not created ($SOURCE)" >&2; exit 1; }
cleanup() {
  manage "from apps.catalog.models import PackSource; PackSource.objects.filter(pk=$SOURCE).delete()" >/dev/null
  rm -rf "$ROOT"
}
trap cleanup EXIT
PAGE="$UI_BASE_URL/packs/sources/$SOURCE"

# The body of folder <name> and its toggle.
body() { echo "document.querySelector('#folder-$1 .pk__body')"; }
toggle() { echo "#folder-$1 [data-folder-toggle]"; }

login alice

echo "-- the caret reads the folder once"
ab open "$PAGE" >/dev/null
ab wait --load networkidle >/dev/null 2>&1 || true
js "window.reads = 0; document.body.addEventListener('htmx:beforeRequest', (e) => { if (e.detail.requestConfig.path.includes('/preview')) window.reads++; }); 1" >/dev/null
check "the folders are closed" "$(body a).hidden && $(body b).hidden"
ab click "$(toggle a)" >/dev/null
ab wait --fn "!!$(body a).querySelector('.se-list')" >/dev/null 2>&1 || true
check "folder a opens with the preview of the server" \
  "!$(body a).hidden && $(body a).textContent.includes('Passes the checks')"
check "the server shows its two steps read only, without the editor" \
  "$(body a).querySelectorAll('.se--ro .se-card--ro').length === 2 && !window.StepsEditorApi"
ab click "#folder-a .se-card--ro summary" >/dev/null
check "a line opens to show what the step does" \
  "$(body a).querySelector('.se-card--ro').open && $(body a).querySelector('.se-ro-fields').textContent.includes('Container')"
check "the caret and aria follow" \
  "document.querySelector('$(toggle a)').getAttribute('aria-expanded') === 'true' && document.querySelector('$(toggle a) .pv-caret').textContent === '▾'"
ab click "$(toggle a)" >/dev/null
check "a second click closes it" "$(body a).hidden"
ab click "$(toggle a)" >/dev/null
check "a third click opens it again" "!$(body a).hidden"
check "without reading the repository again" "window.reads === 1"
check "with one list of steps" "$(body a).querySelectorAll('.se--ro').length === 1"

echo "-- the folder of the address opens by itself"
ab open "$PAGE#folder-b" >/dev/null
ab wait --fn "!!$(body b).querySelector('.pv-meta')" >/dev/null 2>&1 || true
check "folder b is open and read" "!$(body b).hidden && $(body b).textContent.includes('Beta')"
check "folder a stays closed" "$(body a).hidden"
echo "-- a folder NetStudio did not read can be read again"
ab open "$PAGE" >/dev/null
ab wait --load networkidle >/dev/null 2>&1 || true
ab network route "**/preview*" --abort >/dev/null
ab click "$(toggle b)" >/dev/null
ab wait --fn "!$(body b).querySelector('.pv-failed').hidden" >/dev/null 2>&1 || true
check "the read fails: the server's Try again line shows, the wait text hides" \
  "!$(body b).querySelector('.pv-failed').hidden && $(body b).querySelector('.pv-wait').hidden"
ab network unroute "**/preview*" >/dev/null
ab click "#folder-b [data-action=folder-retry]" >/dev/null
ab wait --fn "!!$(body b).querySelector('.pv-meta')" >/dev/null 2>&1 || true
check "Try again reads the folder, the line hides" \
  "$(body b).textContent.includes('Beta') && $(body b).querySelector('.pv-failed').hidden"

screenshot "pack-folders.png"
