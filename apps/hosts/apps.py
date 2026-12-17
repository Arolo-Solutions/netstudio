"""App configuration of ``apps.hosts``."""

from django.apps import AppConfig


class HostsConfig(AppConfig):
    """Configuration of the hosts app."""

    name = "apps.hosts"
    label = "hosts"
    verbose_name = "Hosts"
