"""Git repository of a lab: link settings, test, key, server key, unlink, status.

Everything but ``status`` needs write access to the lab; viewers see the status. HTMX gets the
panel back (Settings) or the bar (Configurations) with a toast; a plain request goes back to
the tab with a message.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import Conflict, Invalid
from apps.core.htmx import hx_notify, hx_trigger, is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.gitsync.forms import GitRemoteForm
from apps.gitsync.models import GitRemote
from apps.gitsync.services.crud import GitCrud
from apps.gitsync.services.errors import GitBusy, GitError
from apps.gitsync.services.fetch import fetch, fetch_if_stale
from apps.gitsync.services.operations import GIT_KINDS
from apps.gitsync.views.context import bar_context, lab_remote, settings_panel_context
from apps.labs.services.access import Access, satisfies
from apps.operations.models import Operation

PANEL = "git_remote/partials/settings_panel.html"
BAR = "git_remote/partials/status_bar.html"


def tab_url(lab, tab: str) -> str:
    """Return the URL of ``tab`` of the lab page."""
    return f"{reverse('labs:detail', args=[lab.pk])}?tab={tab}"


class _GitView(LabAccessMixin, View):
    """A Git action of the Settings tab (write access). GET goes to the tab."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """The actions live on the Settings tab."""
        return redirect(tab_url(self.lab, "settings"))

    def remote(self) -> GitRemote | None:
        """Return the linked repository of the lab, or None."""
        return lab_remote(self.lab)

    def panel(
        self,
        request: HttpRequest,
        message: str,
        status: str = "success",
    ) -> HttpResponse:
        """Answer with the panel and a toast (HTMX), else a redirect to the Settings tab."""
        if not is_htmx(request):
            (messages.success if status == "success" else messages.error)(request, message)
            return redirect(tab_url(self.lab, "settings"))
        context = settings_panel_context(self.lab, True, remote=self.remote())
        response = render(request, PANEL, context)
        hx_notify(response, message, status)
        return vary_on_htmx(response)


class GitLinkView(_GitView):
    """Link a repository, or save the changed link."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Validate and save; the panel comes back with errors on 422."""
        try:
            GitCrud(request.user).save_link(self.lab.pk, request.POST)
        except Invalid as error:
            return self.invalid(request, error.form, self.remote())
        except Conflict as error:
            return self.panel(request, str(error), "error")
        return self.panel(request, "Git repository saved")

    def invalid(
        self, request: HttpRequest, form: GitRemoteForm, remote: GitRemote | None
    ) -> HttpResponse:
        """Render the panel (HTMX) or the Settings tab with the form in error, status 422."""
        # Imported here: the labs views import this app's panel context at load time.
        from apps.labs.views.common import lab_context

        if remote is not None:
            remote.refresh_from_db()
        panel = settings_panel_context(self.lab, True, form=form, remote=remote)
        if is_htmx(request):
            return vary_on_htmx(render(request, PANEL, panel, status=422))
        context = lab_context(request, self.lab, self.lab_access, "settings")
        context.update(panel)
        return vary_on_htmx(render(request, "lab/detail.html", context, status=422))


class GitTestView(_GitView):
    """Test the connection: server, branch, write access."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Run the test and show its result."""
        try:
            result = GitCrud(request.user).test_link(self.lab.pk)
        except Conflict as error:
            return self.panel(request, str(error), "error")
        return self.panel(request, result.message, "success" if result.ok else "error")


class GitKeyView(_GitView):
    """Replace the SSH key of the lab ("New key")."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Generate a new key pair; the previous deploy key stops working."""
        try:
            GitCrud(request.user).new_key(self.lab.pk)
        except Conflict:
            return self.panel(request, "The lab does not use an SSH key.", "error")
        return self.panel(request, "New key generated: replace the deploy key on the repository")


class GitHostKeyAcceptView(_GitView):
    """Accept the new key of the Git server."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Keep the pending server key; Git operations of the lab run again."""
        try:
            GitCrud(request.user).accept_host_key(self.lab.pk)
        except Conflict as error:
            message = "No new server key to accept." if error.code == "not_linked" else str(error)
            return self.panel(request, message, "error")
        return self.panel(request, "New server key accepted")


class GitUnlinkView(_GitView):
    """Remove the link: saved configurations and the repository stay as they are."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Unlink and show the empty form (a lab already without a link too)."""
        try:
            GitCrud(request.user).unlink(self.lab.pk)
        except Conflict as error:
            if error.code != "not_linked":
                return self.panel(request, str(error), "error")
        return self.panel(request, "Repository unlinked. Saved configurations are kept.")


class GitStatusView(LabAccessMixin, View):
    """The Git bar of the Configurations tab, with the node badges (read access).

    ``?fetch=1`` (the tab opening) fetches when the last fetch is more than a minute old;
    ``?fetch=now`` ("Check now", write access) fetches anyway; a fetch that changes the counts
    fires ``lab-git`` (the head chip redraws). ``?watch=<operation>`` is the
    bar following a Git operation: once it is over, a toast says how it ended and the lab page
    reloads (``lab-action``).
    """

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Fetch if asked, then render the bar (HTMX) or go to the Configurations tab."""
        if not is_htmx(request):
            return redirect(tab_url(self.lab, "configs"))
        remote = lab_remote(self.lab)
        if remote is None:
            return vary_on_htmx(HttpResponse(""))
        can_write = satisfies(self.lab_access, Access.WRITE)
        asked = request.GET.get("fetch", "")
        message = ""
        counts = (remote.ahead, remote.behind)
        try:
            if asked == "now" and can_write:
                fetch(remote)
                message = _checked_message(remote)
            elif asked:
                fetch_if_stale(remote)
        except GitBusy:
            pass
        except GitError as exc:
            message = f"Check failed: {exc}" if asked == "now" else ""
        remote.refresh_from_db()
        nodes = list(self.lab.nodes.with_configs().order_by("name"))
        context = {**bar_context(self.lab, remote, can_write, nodes), "oob_badges": True}
        response = render(request, BAR, context)
        if asked and (remote.ahead, remote.behind) != counts:
            # The head chip of the lab page counts them too: redraw it (lab/partials/live.html).
            hx_trigger(response, "lab-git")
        if message:
            hx_notify(
                response, message, "error" if message.startswith("Check failed") else "success"
            )
        watched = _watched(self.lab, request.GET.get("watch", ""))
        if watched is not None and not watched.is_active:
            ok = watched.status == Operation.Status.SUCCEEDED
            kind, result = watched.get_kind_display(), watched.get_status_display()
            text = watched.summary or f"{kind}: {result}"
            hx_notify(response, text, "success" if ok else "error")
            hx_trigger(response, "lab-action")
        return vary_on_htmx(response)


def _watched(lab, value: str) -> Operation | None:
    """Return the Git operation of ``lab`` the bar follows (``?watch=<id>``), or None."""
    if not value.isdigit() or len(value) > 18:
        return None
    return Operation.objects.filter(pk=int(value), lab=lab, kind__in=GIT_KINDS).first()


def _checked_message(remote: GitRemote) -> str:
    """Return the toast of "Check now": ``Repository checked: 2 new commits``."""
    if remote.behind:
        plural = "s" if remote.behind > 1 else ""
        return f"Repository checked: {remote.behind} new commit{plural}"
    return "Repository checked: no new commit"
