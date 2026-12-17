"""The Git repository of a lab, once, for the UI, the REST API and the MCP tools: its link
(link, change, test, new key, accept the server key, unlink), then commit, push and pull.

The link is checked by ``GitRemoteForm``, the form of the Settings panel, whatever the caller:
the page posts it, the API turns its JSON into the same post (``link_values``). The HTTPS token
is write-only: it is taken, never returned; the private SSH key never leaves NetStudio, only the
public one is shown.

``GitCrud(user)``: reading the link needs read access on the lab, everything else write
access, and all but a new link a linked repository. ``commit`` and ``pull``
take form-shaped data (what the dialogs post: ``node_<id>``, ``version_<id>``, ``message``,
``push``; ``expected_remote_head``, ``resolution_<node>``): the API turns its JSON into it. Each
method checks it with the form of the dialog, builds the options and starts the Git operation
(run by a Celery task), whose ``Operation`` it returns.

Refusals are ``DomainError``: ``Conflict`` (``not_linked``, ``busy``, ``read_only_repository``,
``git_error``, ``nothing_to_pull``), ``Invalid`` with the bound form.
"""

from collections.abc import Mapping

from apps.core import events
from apps.core.errors import BadRequest, Conflict, Invalid, invalid_form
from apps.gitsync.forms import GitCommitForm, GitPullForm, GitRemoteForm
from apps.gitsync.models import GitRemote
from apps.gitsync.services.commit import commit_rows
from apps.gitsync.services.connection import TestResult, accept_host_key, test_connection
from apps.gitsync.services.errors import READ_ONLY_PUSH, GitBusy, GitError
from apps.gitsync.services.keys import generate_ssh_key, host_fingerprint
from apps.gitsync.services.link import Target, lab_remote, save_link, unlink
from apps.gitsync.services.operations import start_git_operation
from apps.gitsync.services.pull import pull_preview
from apps.labs.models import Lab
from apps.labs.services.access import Access, lab_for
from apps.operations.models import Operation

#: The fields of a link, as the Settings panel posts them; ``token`` is write-only.
LINK_FIELDS = ("url", "branch", "folder", "auth", "username", "token")


def link_values(data: Mapping) -> dict[str, str]:
    """Return the link fields of ``data`` as form values (null: empty); others are left out."""
    values = {}
    for key in LINK_FIELDS:
        if key not in data:
            continue
        value = data.get(key)
        if value is None:
            values[key] = ""
        elif isinstance(value, str):
            values[key] = value
        else:
            raise BadRequest(f"{key} must be a string.")
    return values


def link_post(lab: Lab, remote: GitRemote | None) -> dict[str, str]:
    """Return what the Settings panel posts for the link of ``lab`` as it is (the defaults of a
    new link: branch main, the lab name as folder, an SSH key), the token left empty: a stored
    token is kept while the URL does not change."""
    if remote is None:
        return {"branch": "main", "folder": lab.name, "auth": GitRemote.Auth.SSH_KEY}
    return {
        "url": remote.url,
        "branch": remote.branch,
        "folder": remote.folder,
        "auth": remote.auth,
        "username": remote.username,
    }


class PullInvalid(Invalid):
    """A pull whose form is refused: ``preview`` is the preview it was checked against."""

    def __init__(self, message: str, *, preview=None, **kwargs) -> None:
        """Keep the pull ``preview`` besides the usual fields."""
        super().__init__(message, **kwargs)
        self.preview = preview


class GitCrud:
    """What ``user`` may commit, push and pull on the repository of a lab."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def _remote(self, lab_id) -> tuple[Lab, GitRemote]:
        """Return the lab (write access) and its linked repository; 409 ``not_linked``."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        remote = lab_remote(lab)
        if remote is None:
            raise Conflict("Link a repository in the lab settings first.", code="not_linked")
        return lab, remote

    def link(self, lab_id) -> tuple[Lab, GitRemote | None]:
        """Return the lab (read access) and its linked repository, or None."""
        lab = lab_for(self.user, lab_id, Access.READ)
        return lab, lab_remote(lab)

    def save_link(self, lab_id, form_data: Mapping, *, new: bool | None = None) -> GitRemote:
        """Link a repository to the lab, or change the link (write access), with the checks of
        the Settings panel. ``form_data`` is what the panel posts; a field it leaves out keeps
        its value (a new link: the defaults of the panel). ``new`` True refuses a lab already
        linked (409 ``linked``), False a lab without a link (409 ``not_linked``); None does
        either, as the panel. Changing the URL, the branch or the folder drops the Git state;
        choosing SSH generates the key pair. ``Invalid`` carries the bound form."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        remote = lab_remote(lab)
        if new is True and remote is not None:
            raise Conflict(
                "The lab is already linked to a repository: change the link instead.",
                code="linked",
            )
        if new is False and remote is None:
            raise Conflict("Link a repository in the lab settings first.", code="not_linked")
        previous = Target.of(remote) if remote is not None else None
        posted = {**link_post(lab, remote), **link_values(form_data)}
        form = GitRemoteForm(posted, instance=remote or GitRemote(lab=lab))
        if not form.is_valid():
            if remote is not None:
                remote.refresh_from_db()
            raise invalid_form(form, "The Git link was not saved.")
        try:
            return save_link(form.save(commit=False), previous, form.cleaned_data.get("token", ""))
        except GitBusy as error:
            raise Conflict(str(error), code="busy") from None

    def test_link(self, lab_id) -> TestResult:
        """Test the connection (write access): server, branch, write access. The result is
        saved on the link (``can_push``, the error) and returned."""
        _, remote = self._remote(lab_id)
        return test_connection(remote)

    def new_key(self, lab_id) -> str:
        """Replace the SSH key pair of the lab (write access); return the new public key. The
        previous deploy key stops working. 409 ``refused`` when the link does not use a key."""
        _, remote = self._remote(lab_id)
        if not remote.is_ssh:
            raise Conflict("The lab does not use an SSH key.", code="refused")
        public = generate_ssh_key(remote)
        change = ("SSH key", "", "renewed")
        events.record("lab.git_changed", f"Lab {remote.lab.name}", changes=[change])
        return public

    def accept_host_key(self, lab_id, fingerprint: str | None = None) -> GitRemote:
        """Keep the new key the Git server shows (write access); the Git operations of the lab
        run again. ``fingerprint`` (``SHA256:...``), when given, must be the one of the new key,
        so that a key that changed again since it was read is not accepted blind (409
        ``fingerprint_mismatch``). 409 ``refused`` when no new key waits."""
        _, remote = self._remote(lab_id)
        if not remote.host_key_pending:
            raise Conflict("No new server key to accept.", code="refused")
        if fingerprint is not None and remote.host_key_pending != "unknown":
            shown = host_fingerprint(remote.host_key_pending)[0]
            if fingerprint != shown:
                raise Conflict(
                    f"The new server key is {shown}, not {fingerprint}: read it again.",
                    code="fingerprint_mismatch",
                )
        try:
            accept_host_key(remote, self.user)
            change = ("Server key", "", "accepted")
            events.record("lab.git_changed", f"Lab {remote.lab.name}", changes=[change])
        except GitError as error:
            raise Conflict(str(error), code="git_error") from None
        return remote

    def unlink(self, lab_id) -> GitRemote:
        """Remove the link and the working copy (write access); the saved configurations and
        the repository stay. 409 ``busy`` while a Git operation runs."""
        _, remote = self._remote(lab_id)
        try:
            unlink(remote)
        except GitBusy as error:
            raise Conflict(str(error), code="busy") from None
        return remote

    def _start(self, lab: Lab, kind: str, options: dict) -> Operation:
        """Start the Git operation ``kind``; 409 ``busy`` while another one runs."""
        try:
            return start_git_operation(lab, self.user, kind, options)
        except GitBusy as error:
            raise Conflict(str(error), code="busy") from None

    def commit(self, lab_id, form_data: Mapping) -> tuple[Operation, list]:
        """Commit saved configurations, with the checks of the commit dialog.

        Returns the operation and the ``(node, config)`` pairs committed.
        """
        lab, remote = self._remote(lab_id)
        form = GitCommitForm(form_data, rows=commit_rows(remote), can_push=not remote.read_only)
        if not form.is_valid():
            raise invalid_form(form, "Nothing was committed.")
        options = {
            "items": [[node.pk, config.pk] for node, config in form.items],
            "message": form.cleaned_data["message"],
            "push": form.cleaned_data["push"],
        }
        return self._start(lab, Operation.Kind.GIT_COMMIT, options), list(form.items)

    def push(self, lab_id) -> Operation:
        """Push the commits waiting in NetStudio; refused at once on a read-only repository."""
        lab, remote = self._remote(lab_id)
        if remote.read_only:
            raise Conflict(READ_ONLY_PUSH, code="read_only_repository")
        return self._start(lab, Operation.Kind.GIT_PUSH, {})

    def pull(self, lab_id, form_data: Mapping) -> Operation:
        """Pull the configurations changed in the repository.

        The preview is read now; each node changed on both sides needs a choice
        (``resolution_<node>``), else ``PullInvalid`` names them in ``details["conflicts"]``.
        ``expected_remote_head`` is the head the dialog was opened on; a call that did not open
        one (the API) leaves it out and takes the head of this preview.
        """
        lab, remote = self._remote(lab_id)
        try:
            preview = pull_preview(remote)
        except GitError as error:
            raise Conflict(str(error), code="git_error") from None
        if not preview.can_pull:
            raise Conflict("Nothing to pull: the repository has no change.", code="nothing_to_pull")
        conflicts = [item.node.name for item in preview.conflicts]
        posted = dict(form_data.items())
        posted.setdefault("expected_remote_head", preview.remote_head)
        form = GitPullForm(posted, conflicts=conflicts)
        if not form.is_valid():
            error = invalid_form(form, "Choose the version to keep of each node in conflict.")
            error.details["conflicts"] = conflicts
            raise PullInvalid(error.message, details=error.details, form=form, preview=preview)
        names = list(lab.nodes.with_configs().values_list("name", flat=True))
        options = {
            "expected_remote_head": form.cleaned_data["expected_remote_head"],
            "resolutions": {
                name: choice
                for name, choice in form.resolutions(names).items()
                if f"resolution_{name}" in posted
            },
        }
        return self._start(lab, Operation.Kind.GIT_PULL, options)
