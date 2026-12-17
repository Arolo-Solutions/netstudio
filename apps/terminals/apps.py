"""App configuration of ``apps.terminals``."""

from django.apps import AppConfig


class TerminalsConfig(AppConfig):
    """Configuration of the terminals app: web terminals to the lab nodes."""

    name = "apps.terminals"
    label = "terminals"
    verbose_name = "Web terminals"

    def ready(self) -> None:
        """Register the result handler of ``terminal.session`` jobs and the receivers."""
        from apps.terminals import handlers, signals  # noqa: F401
