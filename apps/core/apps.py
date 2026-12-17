"""App configuration of ``apps.core``."""

from django.apps import AppConfig


class CoreConfig(AppConfig):
    """Configuration of the core app."""

    name = "apps.core"
    label = "core"
    verbose_name = "Core"

    def ready(self) -> None:
        """Reset the request id of the logs once each response is sent."""
        from django.core.signals import request_finished

        from apps.core.middleware import clear_request_id

        request_finished.connect(clear_request_id, dispatch_uid="core-clear-request-id")
