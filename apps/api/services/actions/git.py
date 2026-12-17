"""Git actions: the link of the repository of a lab (read, link, change, test, new
key, accept the server key, unlink), then status, commit, push and pull.

The link goes through ``GitCrud``, as the Settings panel: the same form and checks. Secrets: the
HTTPS token is write-only (taken, never returned: ``has_token`` says whether one is stored); the
private SSH key never leaves NetStudio, the public one (the deploy key to add on the repository)
is returned as the panel shows it. Commit, push and pull start the same Git operations as the
dialogs (``start_git_operation``, run by a Celery task); the answer is the operation to follow.
"""

from contextlib import suppress

from django.http import QueryDict

from apps.api.services import serialize
from apps.api.services.access import Caller, lab_for
from apps.api.services.actions.common import bool_arg, list_arg, text_arg
from apps.api.services.actions.lifecycle import queued
from apps.api.services.errors import BadRequest, Conflict, NotFound
from apps.gitsync.models import GitRemote
from apps.gitsync.services.commit import commit_rows, default_message
from apps.gitsync.services.crud import LINK_FIELDS, GitCrud
from apps.gitsync.services.errors import GitError
from apps.gitsync.services.fetch import fetch_if_stale
from apps.gitsync.services.keys import host_fingerprint
from apps.gitsync.services.link import lab_remote
from apps.gitsync.services.operations import active_git_operation
from apps.gitsync.services.pull import RESOLUTIONS
from apps.gitsync.services.status import attach_statuses
from apps.gitsync.services.urls import strip_userinfo
from apps.labs.services.access import Access


def _remote(lab) -> GitRemote:
    """Return the repository linked to ``lab``; 409 ``not_linked`` without one."""
    remote = lab_remote(lab)
    if remote is None:
        raise Conflict("Link a repository in the lab settings first.", code="not_linked")
    return remote


def status(caller: Caller, lab_id, *, fetch: bool = False) -> dict:
    """Return the Git status of a lab (read access): repository, counts, node statuses.

    ``fetch`` refreshes the counts when the last fetch is more than a minute old: it calls the
    Git server from the request, so it needs write access and a write token (a read call
    gives the counts of the last fetch). Never a credential: the URL loses its user info.
    """
    if fetch:
        caller.require_write()
    lab = lab_for(caller, lab_id, Access.WRITE if fetch else Access.READ)
    remote = lab_remote(lab)
    if remote is None:
        return {"linked": False}
    if fetch:
        with suppress(GitError):
            fetch_if_stale(remote)
        remote.refresh_from_db()
    nodes = list(lab.nodes.with_configs().order_by("name"))
    attach_statuses(remote, nodes)
    operation = active_git_operation(lab)
    return {
        "linked": True,
        "url": strip_userinfo(remote.url),
        "branch": remote.branch,
        "folder": remote.folder,
        "auth": remote.auth,
        "can_push": remote.can_push,
        "ahead": remote.ahead,
        "behind": remote.behind,
        "remote_head": remote.remote_head or None,
        "last_fetch_at": serialize.when(remote.last_fetch_at),
        "last_pull_at": serialize.when(remote.last_pull_at),
        "last_push_at": serialize.when(remote.last_push_at),
        "last_error": remote.last_error or None,
        "operation": operation.pk if operation is not None else None,
        "nodes": [{"node": node.name, "status": node.git_status or None} for node in nodes],
    }


def commit(caller: Caller, lab_id, data: dict) -> dict:
    """Commit saved configurations , with the checks of the commit dialog.

    ``nodes``: node names to commit (default: the nodes the dialog ticks, those whose latest
    version is not committed); ``versions``: ``{node: version}`` (default: the latest);
    ``message`` (default: the dialog's); ``push`` (default true unless read-only).
    """
    caller.require_write()
    lab = lab_for(caller, lab_id, Access.WRITE)
    remote = _remote(lab)
    with suppress(GitError):
        fetch_if_stale(remote)
    remote.refresh_from_db()
    rows = commit_rows(remote)
    names = list_arg(data, "nodes")
    versions = data.get("versions") or {}
    if not isinstance(versions, dict):
        raise BadRequest("versions must map node names to version numbers.")
    known = {row.node.name for row in rows if row.versions}
    unknown = sorted(set(names or []) - known) + sorted(set(versions) - known)
    if unknown:
        raise NotFound(f"No saved configuration to commit for: {', '.join(unknown)}.")
    # The dialog posts a form: this turns the JSON of the call into the same post.
    form_data = QueryDict(mutable=True)
    checked = []
    for row in rows:
        if not row.versions:
            continue
        pick = row.node.name in names if names is not None else row.checked
        wanted = versions.get(row.node.name)
        config = row.latest
        if wanted is not None:
            config = next((item for item in row.versions if item.version == wanted), None)
            if config is None:
                raise NotFound(f"No version {wanted} of {row.node.name}.")
        if pick:
            form_data[f"node_{row.node.pk}"] = "on"
            checked.append((row.node, config))
        form_data[f"version_{row.node.pk}"] = str(config.pk)
    form_data["message"] = text_arg(data, "message") or default_message(lab, checked)
    if bool_arg(data, "push", not remote.read_only):
        form_data["push"] = "on"
    operation, _ = GitCrud(caller.user).commit(lab_id, form_data)
    return queued(operation)


def push(caller: Caller, lab_id) -> dict:
    """Push the commits waiting in NetStudio."""
    caller.require_write()
    return queued(GitCrud(caller.user).push(lab_id))


def pull(caller: Caller, lab_id, data: dict) -> dict:
    """Pull the configurations changed in the repository.

    The preview is read now; each node changed on both sides needs a choice in
    ``resolutions`` (``{node: "netstudio" | "repository"}``), else 422 names them.
    """
    caller.require_write()
    lab_for(caller, lab_id, Access.WRITE)
    resolutions = data.get("resolutions") or {}
    if not isinstance(resolutions, dict):
        raise BadRequest(f"resolutions must map node names to one of {', '.join(RESOLUTIONS)}.")
    # The dialog posts a form: this turns the JSON of the call into the same post.
    form_data = QueryDict(mutable=True)
    for name, choice in resolutions.items():
        form_data[f"resolution_{name}"] = str(choice)
    return queued(GitCrud(caller.user).pull(lab_id, form_data))


def _connection(remote: GitRemote) -> str:
    """Return the connection state the badge of the Settings panel shows."""
    if remote.host_key_pending:
        return "server_key_changed"
    if remote.last_test_at is None:
        return "not_tested"
    if remote.can_push is None:
        return "failed"
    return "write" if remote.can_push else "read_only"


def _host_key(lines: str) -> dict | None:
    """Return the fingerprint and type of a server key, None without one."""
    if not lines:
        return None
    if lines == "unknown":
        return {"fingerprint": None, "type": None}
    fingerprint, kind = host_fingerprint(lines)
    return {"fingerprint": fingerprint or None, "type": kind or None}


def link_row(remote: GitRemote | None) -> dict:
    """Return the link of a lab as the Settings panel shows it: never the HTTPS token
    (``has_token`` says one is stored) nor the private key; the public key (the deploy key to
    add on the repository) and the fingerprints of the server keys."""
    if remote is None:
        return {"linked": False}
    host_key = _host_key(remote.host_key)
    if host_key is not None:
        host_key["kept_at"] = serialize.when(remote.host_key_at)
    return {
        "linked": True,
        "url": strip_userinfo(remote.url),
        "branch": remote.branch,
        "folder": remote.folder,
        "auth": remote.auth,
        "username": remote.username or None,
        "has_token": remote.auth == GitRemote.Auth.HTTPS_TOKEN and remote.has_secret,
        "ssh_public_key": remote.ssh_public_key if remote.is_ssh else None,
        "host_key": host_key,
        "host_key_pending": _host_key(remote.host_key_pending),
        "connection": _connection(remote),
        "can_push": remote.can_push,
        "last_test_at": serialize.when(remote.last_test_at),
        "last_error": remote.last_error or None,
    }


def get_link(caller: Caller, lab_id) -> dict:
    """Return the link of the repository of a lab (read access), without any secret."""
    _, remote = GitCrud(caller.user).link(lab_id)
    return link_row(remote)


def _link_data(data: dict) -> dict:
    """Return ``data``, refused (400) when it names something that is not a link field."""
    unknown = sorted(set(data) - set(LINK_FIELDS))
    if unknown:
        raise BadRequest(
            f"Unknown fields: {', '.join(unknown)}. A link takes {', '.join(LINK_FIELDS)}."
        )
    return data


def add_link(caller: Caller, lab_id, data: dict) -> dict:
    """Link a repository to a lab (write access), as the Settings panel: ``url``, ``branch``
    (default main), ``folder`` (default the lab name), ``auth`` (``ssh_key`` default,
    ``https_token``, ``none``), ``username`` and ``token`` for HTTPS. The token is write-only.
    With an SSH key, NetStudio generates the key pair: add ``ssh_public_key`` of the answer as a
    deploy key on the repository. 409 ``linked`` when the lab has a link."""
    caller.require_write()
    remote = GitCrud(caller.user).save_link(lab_id, _link_data(data), new=True)
    return link_row(remote)


def change_link(caller: Caller, lab_id, data: dict) -> dict:
    """Change the link (write access): a field left out keeps its value; a stored token is
    kept while the URL does not change. A new URL, branch or folder drops the Git state."""
    caller.require_write()
    if not data:
        raise BadRequest(f"Send at least one field among {', '.join(LINK_FIELDS)}.")
    remote = GitCrud(caller.user).save_link(lab_id, _link_data(data), new=False)
    return link_row(remote)


def test_link(caller: Caller, lab_id) -> dict:
    """Test the connection (write access, a call to the Git server): whether it answers, the
    branch exists and NetStudio can push. ``ok`` false says why in ``message``."""
    caller.require_write()
    result = GitCrud(caller.user).test_link(lab_id)
    return {
        "ok": result.ok,
        "message": result.message,
        "can_push": result.can_push,
        "branch_found": result.branch_found,
    }


def new_key(caller: Caller, lab_id) -> dict:
    """Replace the SSH key pair of the lab (write access); the previous deploy key stops
    working. Returns the link with the new public key."""
    caller.require_write()
    crud = GitCrud(caller.user)
    crud.new_key(lab_id)
    return link_row(crud.link(lab_id)[1])


def accept_host_key(caller: Caller, lab_id, data: dict) -> dict:
    """Accept the new key of the Git server (write access): ``fingerprint`` is the one of
    ``host_key_pending`` as read with ``get_link``, so that a key that changed again is not
    accepted blind."""
    caller.require_write()
    fingerprint = text_arg(data, "fingerprint")
    if not fingerprint:
        raise BadRequest("fingerprint is required: the SHA256 of host_key_pending (get_link).")
    remote = GitCrud(caller.user).accept_host_key(lab_id, fingerprint)
    return link_row(remote)


def remove_link(caller: Caller, lab_id) -> dict:
    """Unlink the repository (write access): the saved configurations and the repository stay,
    the working copy and the Git state of the lab are dropped."""
    caller.require_write()
    remote = GitCrud(caller.user).unlink(lab_id)
    return {"unlinked": strip_userinfo(remote.url)}
