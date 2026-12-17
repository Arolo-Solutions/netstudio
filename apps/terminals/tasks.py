"""Celery tasks of the terminals app."""

import logging

from celery import shared_task

from apps.terminals.services.captures import prune_pcaps
from apps.terminals.services.sessions import sweep_sessions

logger = logging.getLogger(__name__)


@shared_task
def sweep_terminals() -> int:
    """Apply the limits to the open terminals nobody polls, drop old output."""
    changed = sweep_sessions()
    if changed:
        logger.info("sweep_terminals: %d session(s) closed or ended", changed)
    # The pcaps of the captures over for CAPTURE_KEEP_DAYS.
    if pruned := prune_pcaps():
        logger.info("sweep_terminals: %d old pcap(s) deleted", pruned)
    return changed
