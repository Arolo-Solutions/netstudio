"""Receiving the daemon inventory: images, labs, containers, volumes, ports.

What NetStudio does with each part (``HostImage``, unmanaged labs, volume sizes, drift) comes
with the apps that own that data: they register a consumer here. Until
then the inventory is read, checked and logged.
"""

import logging
from collections.abc import Callable
from typing import Any

from django.db import transaction

from apps.hosts.models import Host

logger = logging.getLogger(__name__)

InventoryConsumer = Callable[[Host, dict[str, list[Any]]], None]

_consumers: list[InventoryConsumer] = []


def inventory_consumer(consumer: InventoryConsumer) -> InventoryConsumer:
    """Register ``consumer``, called with the host and the inventory on each one received."""
    _consumers.append(consumer)
    return consumer


def receive_inventory(host: Host, inventory: dict[str, list[Any]]) -> None:
    """Hand the ``inventory`` of ``host`` to every registered consumer, in one transaction."""
    logger.info(
        "Inventory of host %s: %s",
        host.pk,
        ", ".join(f"{len(items)} {key}" for key, items in inventory.items()),
    )
    with transaction.atomic():
        for consumer in _consumers:
            consumer(host, inventory)
