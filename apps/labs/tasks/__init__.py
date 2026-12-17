"""Celery tasks of the labs app, one file per topic."""

from apps.labs.tasks.configs import prune_node_configs

__all__ = ["prune_node_configs"]
