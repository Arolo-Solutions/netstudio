"""Data of the X-Accel check of ``tests/deploy/smoke.sh``, run in the web container.

    python manage.py shell -c "$(cat tests/deploy/xaccel_fixture.py)"

Creates (or reuses) a host with a fresh daemon credential and a ready image whose archive is a
file of random bytes in ``IMAGE_STORE``, then prints one JSON line: the ``Authorization`` value,
the image id, the archive size and its SHA-256. The smoke script downloads the archive through
Caddy with it. Only for the throwaway stack of the smoke test.
"""

import hashlib
import json
import os
import secrets
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from apps.catalog.models import Image
from apps.hosts.models import DaemonCredential, Host
from apps.hosts.services import hash_secret

SIZE = 3 * 1024 * 1024 + 123
NAME = "sha256:smoke-xaccel.tar"


def build() -> dict:
    """Create the host, its credential, the image and its archive; return what curl needs."""
    host, _ = Host.objects.get_or_create(
        name="smoke-xaccel",
        defaults={
            "address": "192.0.2.10",
            "port_range_start": 20000,
            "port_range_end": 29999,
            "mgmt_pool": "172.31.0.0/16",
        },
    )
    secret = secrets.token_urlsafe(32)
    DaemonCredential.objects.update_or_create(
        host=host,
        defaults={"secret_hash": hash_secret(secret), "issued_at": timezone.now()},
    )
    data = os.urandom(SIZE)
    Path(settings.IMAGE_STORE, NAME).write_bytes(data)
    image, _ = Image.objects.update_or_create(
        repository="smoke/xaccel",
        tag="1",
        defaults={
            "source": Image.Source.UPLOAD,
            "status": Image.Status.READY,
            "archive_path": NAME,
            "size_bytes": SIZE,
        },
    )
    return {
        "authorization": f"Bearer {host.pk}.{secret}",
        "image": image.pk,
        "size": SIZE,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


print(json.dumps(build()))
