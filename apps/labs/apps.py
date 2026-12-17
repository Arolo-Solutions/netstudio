"""App configuration of ``apps.labs``."""

from django.apps import AppConfig


class LabsConfig(AppConfig):
    """Configuration of the labs app: labs, their topology, shares and access."""

    name = "apps.labs"
    label = "labs"
    verbose_name = "Labs"
