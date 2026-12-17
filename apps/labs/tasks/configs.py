"""Nightly retention of the saved node configurations (``NodeConfig``)."""

import logging

from celery import shared_task

from apps.labs.services.configs import prune_versions

logger = logging.getLogger(__name__)


@shared_task(name="apps.labs.tasks.prune_node_configs")
def prune_node_configs() -> int:
    """Delete the unpinned versions beyond the last 20 of each node (Celery beat, nightly).

    Idempotent: a second run finds nothing to delete. Returns the number of versions deleted.
    """
    logger.info("prune_node_configs started")
    deleted = prune_versions()
    logger.info("prune_node_configs: %s versions deleted", deleted)
    return deleted
