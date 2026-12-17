"""Helpers for the daemon API tests."""

import io
import json
import tarfile
from pathlib import Path
from typing import Any

from django.test import Client

from apps.catalog.models import Image
from apps.hosts.models import Host
from apps.hosts.tests.helpers import FACTS

REPORT = {
    "daemon_version": "0.1.0",
    "docker_version": "29.0.2",
    "clab_version": "0.81.1",
    "facts": FACTS,
}


def bearer(host: Host) -> dict[str, str]:
    """Return the Authorization header of the credential given by ``hosts.tests.enroll``."""
    return {"Authorization": f"Bearer {host.pk}.secret-{host.pk}"}


def post(client: Client, path: str, body: Any = None, host: Host | None = None, **kwargs):
    """POST ``body`` as JSON to the daemon API, authenticated as ``host`` when given."""
    return client.post(
        f"/daemon/v1/{path}",
        data=json.dumps(body if body is not None else {}),
        content_type="application/json",
        headers=bearer(host) if host else {},
        **kwargs,
    )


def get(client: Client, path: str, host: Host | None = None):
    """GET ``path`` of the daemon API, authenticated as ``host`` when given."""
    return client.get(f"/daemon/v1/{path}", headers=bearer(host) if host else {})


def write_archive(path: Path, reference: str, image_id: str, layers: list[str]) -> None:
    """Write a small ``docker-archive`` at ``path``: manifest and config, no layer data.

    Every header is fixed (no date, no owner), so the file is the same on every run.
    """
    digest = image_id.removeprefix("sha256:")
    files = {
        "manifest.json": [{"Config": f"{digest}.json", "RepoTags": [reference], "Layers": []}],
        f"{digest}.json": {"rootfs": {"type": "layers", "diff_ids": layers}},
    }
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tar:
        for name, content in files.items():
            data = json.dumps(content, sort_keys=True).encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


#: Layers of the images made by ``stored_image`` unless given.
LAYERS = [
    "sha256:97e4ece8f8a4d01b66df2c55c1f1e8a2860597b54dffbbc0df2f9942062cb34d",
    "sha256:1b7ca3f0c0b0b1a4c3d55e6a2f9b8e7d6c5b4a39281706f5e4d3c2b1a0f9e8d7",
]


def stored_image(
    store: Path,
    repository: str = "nginx",
    tag: str = "1.29-alpine",
    image_id: str = "sha256:" + "4e" * 32,
    layers: list[str] | None = None,
    **fields,
):
    """Create a ready image of the library with its archive in ``store`` (IMAGE_STORE)."""
    name = f"{image_id}.tar"
    layers = LAYERS if layers is None else layers
    write_archive(store / name, f"{repository}:{tag}", image_id, layers)
    values = {
        "image_id": image_id,
        "size_bytes": (store / name).stat().st_size,
        "source": Image.Source.UPLOAD,
        "status": Image.Status.READY,
        "archive_path": name,
    }
    values.update(fields)
    return Image.objects.create(repository=repository, tag=tag, **values)
