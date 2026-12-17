"""Storage of the pcaps of the packet captures.

Not the media storage: Caddy serves ``MEDIA_ROOT`` without any check, while a pcap may hold
clear-text credentials of the lab. The pcaps live under ``CAPTURE_ROOT``, which nothing serves;
``CaptureDownloadView`` reads them for the users with read access on the lab.
"""

import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage


class CaptureStorage(FileSystemStorage):
    """A file system storage at ``settings.CAPTURE_ROOT``, read at each use (tests move it)."""

    @property
    def base_location(self) -> str:
        """The folder of the pcaps."""
        return str(settings.CAPTURE_ROOT)

    @property
    def location(self) -> str:
        """The folder of the pcaps, absolute."""
        return os.path.abspath(self.base_location)

    @property
    def base_url(self) -> None:
        """No URL: a pcap is only served by its view."""
        return None


def capture_storage() -> CaptureStorage:
    """Return the storage of the pcaps (a callable, so migrations do not freeze its folder)."""
    return CaptureStorage()
