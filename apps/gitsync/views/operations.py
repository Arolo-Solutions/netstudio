"""Git commit, push and pull dialogs of a lab.

Write access only. GET renders the dialog (HTMX; opened directly, it goes to the
Configurations tab). POST starts the Git operation (an Activity row run by a Celery task) and
answers with the Configurations tab, whose Git bar follows the operation until it ends.
"""

from contextlib import suppress

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views import View

from apps.core.errors import Conflict, Invalid
from apps.core.htmx import end_with_swap, is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.gitsync.forms import GitCommitForm, GitPullForm
from apps.gitsync.models import GitRemote
from apps.gitsync.services.commit import commit_rows, default_message
from apps.gitsync.services.crud import GitCrud, PullInvalid
from apps.gitsync.services.errors import READ_ONLY_PUSH, GitBusy, GitError
from apps.gitsync.services.fetch import fetch_if_stale
from apps.gitsync.services.operations import active_git_operation, start_git_operation
from apps.gitsync.services.pull import NETSTUDIO, REPOSITORY, pull_preview
from apps.gitsync.services.push import push_preview
from apps.gitsync.views.context import lab_remote
from apps.gitsync.views.remote import tab_url
from apps.labs.services.access import Access
from apps.operations.models import Operation

ERROR_MODAL = "git_remote/error_modal.html"


class _GitDialogView(LabAccessMixin, View):
    """A Git dialog of the Configurations tab (write access)."""

    access = Access.WRITE

    def remote(self) -> GitRemote | None:
        """Return the linked repository of the lab, or None."""
        return lab_remote(self.lab)

    def modal(self, request: HttpRequest, template: str, context: dict, status: int = 200):
        """Render a dialog for HTMX; opened directly, go to the Configurations tab."""
        if not is_htmx(request):
            return redirect(tab_url(self.lab, "configs"))
        context = {"lab": self.lab, **context}
        return vary_on_htmx(render(request, template, context, status=status))

    def error(self, request: HttpRequest, title: str, message: str) -> HttpResponse:
        """Render the dialog that says why the Git dialog cannot open."""
        return self.modal(request, ERROR_MODAL, {"title": title, "message": message})

    def tab(self, request: HttpRequest, message: str, status: str = "success") -> HttpResponse:
        """Answer with the Configurations tab and a toast, or a redirect to it."""
        if not is_htmx(request):
            (messages.success if status == "success" else messages.error)(request, message)
            return redirect(tab_url(self.lab, "configs"))
        # Imported here: the labs views import this app's contexts at load time.
        from apps.labs.views.common import lab_context

        context = lab_context(request, self.lab, self.lab_access, "configs")
        response = render(request, "lab/partials/tab_configs.html", context)
        response["HX-Retarget"] = "#tab-content"
        response["HX-Reswap"] = "innerHTML"
        return end_with_swap(response, message, status)

    def start(self, request: HttpRequest, kind: str, options: dict, message: str):
        """Start the Git operation ``kind``; the tab follows it."""
        try:
            start_git_operation(self.lab, request.user, kind, options)
        except GitBusy as exc:
            return self.tab(request, str(exc), "error")
        return self.tab(request, message)

    def busy(self) -> Operation | None:
        """Return the Git operation of the lab that is not over, if any."""
        return active_git_operation(self.lab)


class GitCommitView(_GitDialogView):
    """Commit the configurations of the lab."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the commit dialog: each router and firewall with its version and status."""
        remote = self.remote()
        if remote is None:
            return self.error(request, "Git commit", "Link a repository in the settings first.")
        # On failure the dialog works from the last known state; the bar says why.
        with suppress(GitError):
            fetch_if_stale(remote)
        remote.refresh_from_db()
        rows = commit_rows(remote)
        checked = [(row.node, row.latest) for row in rows if row.checked]
        form = GitCommitForm(
            rows=rows,
            can_push=not remote.read_only,
            initial={"message": default_message(self.lab, checked), "push": True},
        )
        return self.dialog(request, remote, form)

    def dialog(
        self, request: HttpRequest, remote: GitRemote, form: GitCommitForm, status: int = 200
    ) -> HttpResponse:
        """Render the commit dialog with ``form``."""
        context = {
            "git_remote": remote,
            "form": form,
            "git_op": self.busy(),
            "read_only_push": READ_ONLY_PUSH,
        }
        return self.modal(request, "git_remote/commit_modal.html", context, status)

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Start the commit, or show the dialog again with what is wrong (422)."""
        remote = self.remote()
        if remote is None:
            return self.tab(request, "Link a repository first.", "error")
        try:
            operation, items = GitCrud(request.user).commit(self.lab.pk, request.POST)
        except Invalid as error:
            if not is_htmx(request):
                errors = " ".join(e for errors in error.form.errors.values() for e in errors)
                messages.error(request, errors)
                return redirect(tab_url(self.lab, "configs"))
            return self.dialog(request, remote, error.form, status=422)
        except Conflict as error:
            return self.tab(request, str(error), "error")
        names = ", ".join(f"{node.name} v{config.version}" for node, config in items)
        action = "Commit and push" if operation.options.get("push") else "Commit"
        return self.tab(request, f"{action} started: {names}")


class GitPushView(_GitDialogView):
    """Push the commits waiting in NetStudio."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the push dialog: the commits waiting, and whether the branch moved."""
        remote = self.remote()
        if remote is None:
            return self.error(request, "Git push", "Link a repository in the settings first.")
        try:
            preview = push_preview(remote)
        except GitError as exc:
            return self.error(request, "Git push", str(exc))
        remote.refresh_from_db()
        context = {
            "git_remote": remote,
            "preview": preview,
            "git_op": self.busy(),
            "read_only_push": READ_ONLY_PUSH,
        }
        return self.modal(request, "git_remote/push_modal.html", context)

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Start the push; refused at once on a read-only repository."""
        remote = self.remote()
        if remote is None:
            return self.tab(request, "Link a repository first.", "error")
        try:
            GitCrud(request.user).push(self.lab.pk)
        except Conflict as error:
            return self.tab(request, str(error), "error")
        return self.tab(request, "Push started")


class GitPullView(_GitDialogView):
    """Pull the configurations changed in the repository."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the pull preview; nothing is written."""
        remote = self.remote()
        if remote is None:
            return self.error(request, "Git pull", "Link a repository in the settings first.")
        try:
            preview = pull_preview(remote)
        except GitError as exc:
            return self.error(request, "Git pull", str(exc))
        remote.refresh_from_db()
        context = {
            "git_remote": remote,
            "preview": preview,
            "git_op": self.busy(),
            "NETSTUDIO": NETSTUDIO,
            "REPOSITORY": REPOSITORY,
        }
        return self.modal(request, "git_remote/pull_modal.html", context)

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Start the pull with the choice made for each node in conflict.

        The preview is read again: each node in conflict needs a choice, else the dialog comes
        back with the error on that node (422).
        """
        remote = self.remote()
        if remote is None:
            return self.tab(request, "Link a repository first.", "error")
        try:
            GitCrud(request.user).pull(self.lab.pk, request.POST)
        except PullInvalid as error:
            if "expected_remote_head" in error.form.errors:
                return self.tab(request, "Open Pull again: the preview is not valid.", "error")
            return self.refused(request, remote, error.preview, error.form)
        except Conflict as error:
            return self.tab(request, str(error), "error")
        return self.tab(request, "Pull started")

    def refused(self, request: HttpRequest, remote: GitRemote, preview, form: GitPullForm):
        """Show the dialog again with the error on each conflict without a valid choice."""
        if not is_htmx(request):
            errors = " ".join(error for errors in form.errors.values() for error in errors)
            messages.error(request, errors)
            return redirect(tab_url(self.lab, "configs"))
        for item in preview.conflicts:
            key = f"resolution_{item.node.name}"
            item.errors = list(form.errors.get(key, []))
            item.choice = "" if item.errors else form.data.get(key, "")
        remote.refresh_from_db()
        context = {
            "git_remote": remote,
            "preview": preview,
            "git_op": self.busy(),
            "NETSTUDIO": NETSTUDIO,
            "REPOSITORY": REPOSITORY,
        }
        return self.modal(request, "git_remote/pull_modal.html", context, status=422)
