"""Celery tasks of the gitsync app, one file per topic."""

from apps.gitsync.tasks.fetch import fetch_git_remote, fetch_git_remotes
from apps.gitsync.tasks.operations import run_git_operation, sweep_git_operations

__all__ = ["fetch_git_remote", "fetch_git_remotes", "run_git_operation", "sweep_git_operations"]
