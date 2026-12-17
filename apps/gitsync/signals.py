"""Signal receivers of the gitsync app.

A deleted link (unlink, or the lab deleted: the link goes with it) leaves no working copy:
a later lab that gets the same id would otherwise reuse it, with its sparse checkout and its
unpushed commits. The repository itself is not touched.
"""

import logging

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from apps.gitsync.models import GitRemote
from apps.gitsync.services.workdir import remove_workdir

logger = logging.getLogger(__name__)


@receiver(post_delete, sender=GitRemote, dispatch_uid="gitsync_remove_workdir")
def remove_workdir_of_deleted_link(sender, instance: GitRemote, **kwargs) -> None:
    """Delete the working copy of ``instance`` once the deletion is committed."""

    def remove() -> None:
        remove_workdir(instance)
        logger.info("Git (lab %s): working copy removed", instance.lab_id)

    transaction.on_commit(remove)
