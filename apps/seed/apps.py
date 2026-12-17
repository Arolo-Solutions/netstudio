"""App configuration of ``apps.seed``."""

from django.apps import AppConfig


class SeedConfig(AppConfig):
    """Configuration of the seed app: the demo data. No models."""

    name = "apps.seed"
    label = "seed"
    verbose_name = "Demo data"
