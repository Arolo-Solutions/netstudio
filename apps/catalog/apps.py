"""App configuration of ``apps.catalog``."""

from django.apps import AppConfig


class CatalogConfig(AppConfig):
    """Configuration of the catalog app: images, templates, stacks and packs."""

    name = "apps.catalog"
    label = "catalog"
    verbose_name = "Images, templates, stacks and packs"

    def ready(self) -> None:
        """Load the build handlers.

        The handlers of the build job and operation register themselves on
        import, as they did in the former images app.
        """
        from apps.catalog.images import handlers  # noqa: F401
