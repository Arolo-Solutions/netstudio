"""App configuration of ``apps.operations``."""

from django.apps import AppConfig


class OperationsConfig(AppConfig):
    """Configuration of the operations app."""

    name = "apps.operations"
    label = "operations"
    verbose_name = "Operations"

    def ready(self) -> None:
        """Register the result handlers of the lab, configuration and volume jobs, the ends of
        lab operations and the inventory consumers of the labs (drift, unmanaged labs),
        volumes, host ports and Docker networks."""
        from apps.operations import (  # noqa: F401
            config_results,
            drift,
            exec_results,
            host_networks,
            host_ports,
            lab_results,
            provision_results,
            prune_results,
            service_results,
            unmanaged_results,
            volume_results,
        )
        from apps.operations.services import daemon_upgrade, unfinished_moves  # noqa: F401
