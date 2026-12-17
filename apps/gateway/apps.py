"""App configuration of ``apps.gateway``."""

from django.apps import AppConfig


class GatewayConfig(AppConfig):
    """Configuration of the lab gateway app."""

    name = "apps.gateway"
    label = "gateway"
    verbose_name = "Lab gateway"

    def ready(self) -> None:
        """Connect the receivers that ask for a sync of the routes."""
        from apps.gateway import signals  # noqa: F401
