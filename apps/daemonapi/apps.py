"""App configuration of ``apps.daemonapi``."""

from django.apps import AppConfig


class DaemonapiConfig(AppConfig):
    """Configuration of the daemon API app."""

    name = "apps.daemonapi"
    label = "daemonapi"
    verbose_name = "Daemon API"

    def ready(self) -> None:
        """Register the result handlers of the job types this app owns."""
        from apps.daemonapi import handlers  # noqa: F401
