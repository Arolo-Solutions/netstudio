#!/usr/bin/env bash
# Browser check of the image upload dialog after the move of its statuses to the
# server: the file is still sent in chunks by upload.js, then the status
# box is the server's (GET /images/uploads/<id>/status), which asks for itself while the file is
# verified; its last answer sends the toast and image-added (the library table reloads).
# "Discard" of an unfinished upload is an hx-delete. No Celery worker needed: the verification
# result is written in the database. Run by tests/ui/run.sh (`make ui-check scenario=upload`).
set -euo pipefail
source "$(dirname "$0")/lib.sh"

DIR=$(mktemp -d)
FILE="$DIR/ui-upload-$$.tar"
head -c 4096 /dev/urandom >"$FILE"
cleanup() {
  rm -rf "$DIR"
  manage "
from apps.catalog.models import ImageUpload
from apps.catalog.images.services import upload as service
for upload in ImageUpload.objects.filter(filename__startswith='ui-upload-$$'):
    service.temp_file(upload).unlink(missing_ok=True)
    upload.delete()" >/dev/null
}
trap cleanup EXIT
TOASTS="[...document.querySelectorAll('#notify-container .ns-toast__text')].map((e) => e.textContent).join('|')"
STATUS="document.querySelector('#upload-modal [data-upload-status]')"

login alice
echo "-- an archive sent, then verified by the server"
ab open "$UI_BASE_URL/images/" >/dev/null
ab wait --load networkidle >/dev/null 2>&1 || true
ab click "a[hx-get='/images/uploads/']" >/dev/null
ab wait "#upload-modal [data-upload-file]" >/dev/null
ab upload "#upload-modal [data-upload-file]" "$FILE" >/dev/null
ab wait --fn "!$STATUS.hidden && $STATUS.textContent.includes('Archive received')" >/dev/null 2>&1 || true
check "the whole file received: the status box of the server, verifying" "!$STATUS.hidden && $STATUS.textContent.includes('Archive received. Reading its name and tag') && document.querySelector('#upload-modal [data-upload-progress]').hidden"
check "a hidden copy in the page asks for the status every 2 s" "!!document.querySelector('[data-upload-follow] [hx-trigger=\"every 2s\"]')"
check "nothing is left to cancel: the dialog offers Close" "document.querySelector('#upload-modal [data-upload-cancel]').textContent === 'Close'"
js "window.uiTable = false; document.body.addEventListener('htmx:afterSwap', (e) => { if (e.detail.target.id === 'image-table') window.uiTable = true; }); true" >/dev/null
manage "
from apps.catalog.models import Image, ImageUpload
image = Image.objects.order_by('id').first()
ImageUpload.objects.filter(filename='ui-upload-$$.tar').update(status='done', image=image)" >/dev/null
ab wait --fn "($TOASTS).includes('is already in the library')" >/dev/null 2>&1 || true
check "verified: the toast of the server" "($TOASTS).includes('is already in the library: nothing was added')"
check "the dialog box says it" "$STATUS.textContent.includes('is already in the library (same tag and image id)')"
ab wait --fn "window.uiTable === true" >/dev/null 2>&1 || true
check "image-added: the library table came back" "window.uiTable === true"
check "the hidden copy is gone" "!document.querySelector('[data-upload-follow]')"

echo "-- Discard of an unfinished upload"
manage "
from django.contrib.auth import get_user_model
from apps.catalog.models import ImageUpload
from apps.catalog.images.services import upload as service
upload = ImageUpload.objects.create(filename='ui-upload-$$-cut.tar', size_bytes=8192, received_bytes=4096, chunk_size=4096, temp_path='.uploads/ui-upload-$$-cut', uploaded_by=get_user_model().objects.get(username='alice'))
path = service.temp_file(upload)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_bytes(b'x' * 4096)" >/dev/null
ab open "$UI_BASE_URL/images/" >/dev/null
ab click "a[hx-get='/images/uploads/']" >/dev/null
ab wait "#upload-modal [data-unfinished-uploads]" >/dev/null
check "the cut upload is offered" "document.querySelector('#upload-modal [data-unfinished-uploads]').textContent.includes('ui-upload-$$-cut.tar')"
ab click "#upload-modal [data-upload-discard]" >/dev/null
ab wait --fn "!document.querySelector('#upload-modal [data-unfinished-uploads]') || !document.querySelector('#upload-modal [data-unfinished-uploads]').textContent.includes('ui-upload-$$-cut.tar')" >/dev/null 2>&1 || true
check "discarded by the server: gone from the dialog, a toast" "(!document.querySelector('#upload-modal [data-unfinished-uploads]') || !document.querySelector('#upload-modal [data-unfinished-uploads]').textContent.includes('ui-upload-$$-cut.tar')) && ($TOASTS).includes('Unfinished upload discarded')"
screenshot "upload.png"
