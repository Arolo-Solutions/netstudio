"""Link, change and unlink the Git repository of a lab.

Changing the URL, the branch or the folder points the lab at another place: the working copy
and the Git state are dropped (the saved configurations stay in NetStudio). Changing the server
drops the kept server key too. Choosing SSH generates the key pair of the lab when it has none.
"""

import logging
from dataclasses import dataclass

from django.db import transaction

from apps.core import events
from apps.gitsync.models import GitFileState, GitRemote
from apps.gitsync.services.keys import generate_ssh_key
from apps.gitsync.services.urls import parse_url
from apps.gitsync.services.workdir import locked, remove_workdir

logger = logging.getLogger(__name__)

#: What a person sets on a link.
GIT_FIELDS = ("url", "branch", "folder", "auth", "username", "secret_encrypted")


def lab_remote(lab) -> GitRemote | None:
    """Return the Git repository linked to ``lab``, or None."""
    return GitRemote.objects.filter(lab=lab).select_related("last_pull_by", "last_push_by").first()


@dataclass(frozen=True)
class Target:
    """Where a link points: URL, branch, folder and authentication, before a change."""

    url: str
    branch: str
    folder: str
    auth: str
    username: str

    @classmethod
    def of(cls, remote: GitRemote) -> Target:
        """Return the target ``remote`` has in the database."""
        return cls(remote.url, remote.branch, remote.folder, remote.auth, remote.username)


def _server(url: str) -> tuple[str, int]:
    """Return ``(host, port)`` of ``url``, ``("", 0)`` when it cannot be parsed."""
    try:
        parsed = parse_url(url)
    except ValueError:
        return "", 0
    return parsed.host, parsed.port


def reset_state(remote: GitRemote) -> None:
    """Forget the Git state of ``remote`` (heads, counts, last pull and push, file states,
    working copy): they belong to the previous place."""
    remote.remote_head = ""
    remote.base_head = ""
    remote.ahead = 0
    remote.behind = 0
    remote.last_fetch_at = None
    remote.last_error = ""
    remote.can_push = None
    remote.last_test_at = None
    remote.last_pull_at = None
    remote.last_pull_by = None
    remote.last_push_at = None
    remote.last_push_by = None
    if remote.pk:
        GitFileState.objects.filter(remote=remote).delete()
        with locked(remote):
            remove_workdir(remote)


def save_link(remote: GitRemote, previous: Target | None, token: str = "") -> GitRemote:
    """Save the link ``remote`` (new when ``previous`` is None) with its side effects.

    ``token`` is the HTTPS token typed in the form (empty keeps the stored one).
    """
    auth = GitRemote.Auth
    if previous is not None:
        moved = (remote.url, remote.branch, remote.folder) != (
            previous.url,
            previous.branch,
            previous.folder,
        )
        if moved:
            reset_state(remote)
        if _server(remote.url) != _server(previous.url):
            remote.host_key = ""
            remote.host_key_pending = ""
            remote.host_key_at = None
        if (remote.auth, remote.username) != (previous.auth, previous.username) or token:
            remote.can_push = None
            remote.last_test_at = None
        if remote.auth != previous.auth:
            remote.set_secret("")
            remote.ssh_public_key = ""
    if remote.auth == auth.HTTPS_TOKEN:
        if token:
            remote.set_secret(token)
    else:
        remote.username = ""
    if remote.auth == auth.NONE:
        remote.set_secret("")
        remote.ssh_public_key = ""
    with transaction.atomic():
        code = "lab.git_changed" if remote.pk else "lab.git_linked"
        changes = events.saved_changes(remote, GIT_FIELDS)
        remote.save()
        if changes or code == "lab.git_linked":
            events.record(code, f"Lab {remote.lab.name}", changes=changes)
        if remote.auth == auth.SSH_KEY and not remote.ssh_public_key:
            generate_ssh_key(remote)
    logger.info("Git (lab %s): link saved (%s, %s)", remote.lab_id, remote.auth, remote.branch)
    return remote


def unlink(remote: GitRemote) -> None:
    """Remove the link and the working copy. Saved configurations and the repository stay."""
    lab_id = remote.lab_id
    with locked(remote):
        remove_workdir(remote)
        events.record("lab.git_unlinked", f"Lab {remote.lab.name}")
        remote.delete()
    logger.info("Git (lab %s): repository unlinked", lab_id)
