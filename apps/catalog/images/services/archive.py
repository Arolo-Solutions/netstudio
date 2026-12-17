"""Reading what the daemon needs from a stored archive: its path and its layers.

Docker reports the config digest (``Image.image_id``) as the image ``Id`` only with the classic
image store; with the containerd image store ``Id`` is another digest. Both stores keep
``RootFS.Layers`` equal to the config ``rootfs.diff_ids``, so the daemon recognises an image on
a host by its reference plus that list. The list is read from the archive
config here, once per archive and process: an archive is never rewritten.

Archives are named per library row, ``<Image.pk>.tar`` (``archive_name``), not per image id:
two rows with the same image id under different references each keep their own archive, so
the tag ``docker load`` applies is the row's reference.
"""

import json
import logging
import tarfile
from functools import lru_cache
from pathlib import Path

from django.conf import settings

from apps.catalog.models import Image

logger = logging.getLogger(__name__)


def archive_name(image: Image) -> str:
    """File name of the archive of ``image`` in the store: ``<pk>.tar`` (the row is saved)."""
    if image.pk is None:
        raise ValueError("An archive is named after a saved image row")
    return f"{image.pk}.tar"


def archive_file(image: Image) -> Path | None:
    """Return the archive of a ``ready`` image, or None when it has none on disk."""
    if image.status != Image.Status.READY or not image.archive_path:
        return None
    store = Path(settings.IMAGE_STORE).resolve()
    path = (store / image.archive_path).resolve()
    if store not in path.parents or not path.is_file():
        return None
    return path


def diff_ids(image: Image) -> list[str]:
    """Return the layer digests (config ``rootfs.diff_ids``) of ``image``; [] if unreadable."""
    path = archive_file(image)
    if path is None:
        return []
    return list(_read_diff_ids(str(path)))


@lru_cache(maxsize=1024)
def _read_diff_ids(path: str) -> tuple[str, ...]:
    """Read the ``rootfs.diff_ids`` of the first image of the docker-archive at ``path``."""
    try:
        with tarfile.open(path) as tar:
            manifest = json.load(tar.extractfile("manifest.json"))
            config = json.load(tar.extractfile(manifest[0]["Config"]))
        layers = config["rootfs"]["diff_ids"]
    except tarfile.TarError, OSError, KeyError, IndexError, TypeError, ValueError, AttributeError:
        logger.warning("No layer list readable in archive %s", path)
        return ()
    if not isinstance(layers, list) or not all(isinstance(item, str) for item in layers):
        logger.warning("Bad layer list in archive %s", path)
        return ()
    return tuple(layers)
