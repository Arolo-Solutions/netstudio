"""Periodic fetch of the linked repositories, every 10 minutes."""

import logging

from celery import shared_task

from apps.gitsync.models import GitRemote
from apps.gitsync.services.errors import GitBusy, GitError
from apps.gitsync.services.fetch import fetch

logger = logging.getLogger(__name__)


@shared_task(name="apps.gitsync.tasks.fetch_git_remotes")
def fetch_git_remotes() -> int:
    """Queue one fetch per linked lab (Celery beat). Returns the number queued.

    Labs waiting for a new server key to be accepted are skipped: every Git operation is
    refused until then.
    """
    ids = list(GitRemote.objects.filter(host_key_pending="").values_list("pk", flat=True))
    for remote_id in ids:
        fetch_git_remote.delay(remote_id)
    logger.info("fetch_git_remotes: %s fetches queued", len(ids))
    return len(ids)


@shared_task(name="apps.gitsync.tasks.fetch_git_remote")
def fetch_git_remote(remote_id: int) -> bool:
    """Fetch one linked repository. Background fetches are logged only when they fail.

    Returns True when the fetch ran and succeeded; the failure reason is kept in
    ``GitRemote.last_error`` and shown in the Configurations tab.
    """
    remote = GitRemote.objects.select_related("lab").filter(pk=remote_id).first()
    if remote is None:
        return False
    try:
        fetch(remote)
    except GitBusy:
        logger.info("fetch_git_remote %s: another Git operation is running, skipped", remote_id)
        return False
    except GitError as exc:
        logger.warning("fetch_git_remote %s (lab %s) failed: %s", remote_id, remote.lab_id, exc)
        return False
    return True
