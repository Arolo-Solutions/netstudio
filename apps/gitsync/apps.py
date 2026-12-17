"""App configuration of ``apps.gitsync``."""

from django.apps import AppConfig


class GitsyncConfig(AppConfig):
    """Configuration of the gitsync app: the Git repository of a lab."""

    name = "apps.gitsync"
    label = "gitsync"
    verbose_name = "Git repositories"

    def ready(self) -> None:
        """Connect the receivers: a deleted link removes its working copy."""
        from apps.gitsync import signals  # noqa: F401
