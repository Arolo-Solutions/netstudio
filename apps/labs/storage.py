"""Storage of the tar files of the saved node configurations.

Not the media storage: a device configuration holds secrets of the lab (password hashes,
keys, SNMP communities), so it must never be reachable by a guessed URL. The files live under
``NODE_CONFIG_ROOT``, which the front server does not serve; every read goes through the
Configurations views (lab access checked) or the server's own code.
"""

import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage


class NodeConfigStorage(FileSystemStorage):
    """A file system storage at ``settings.NODE_CONFIG_ROOT``, read at each use (tests move it)."""

    @property
    def base_location(self) -> str:
        """The folder of the configuration files."""
        return str(settings.NODE_CONFIG_ROOT)

    @property
    def location(self) -> str:
        """The folder of the configuration files, absolute."""
        return os.path.abspath(self.base_location)

    @property
    def base_url(self) -> None:
        """No URL: a configuration is only served by its view."""
        return None


def node_config_storage() -> NodeConfigStorage:
    """Return the storage of the configurations (a callable: migrations do not freeze it)."""
    return NodeConfigStorage()
