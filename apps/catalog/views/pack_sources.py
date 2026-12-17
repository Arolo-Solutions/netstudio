"""Pack sources and Git packs of the Packs page (packs in Git, phase 5).

Administrators only. A source is a Git repository; a pack is one folder of it, read at a
version (a commit) and never edited in NetStudio. A pack that has no source yet keeps its own
content (version ``legacy``) and can be moved to a source.

The page of a source lists every folder of its default branch that holds a ``pack.json``,
added or not: a folder opens its preview in place, and is added or removed from there. A source
is added, edited and deleted in a dialog (a page without htmx). Read again from the Packs page
refreshes its table in place; from the page of the source it loads the page again.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.forms import PackSourceForm
from apps.catalog.models import Pack, PackSource
from apps.catalog.services import pack_git, pack_sources, packs, steps_readonly
from apps.catalog.services.crud import PackCrud, PackSourceCrud, SavedSource
from apps.catalog.views.packs import end_on_list
from apps.core.errors import Conflict, Invalid
from apps.core.htmx import (
    add_message,
    end_with_reload,
    end_with_swap,
    hx_go,
    is_htmx,
    vary_on_htmx,
)
from apps.core.mixins import RoleRequiredMixin
from apps.gitsync.services.keys import host_fingerprint


def _form_response(
    request: HttpRequest, form: PackSourceForm, source: PackSource | None, status: int = 200
) -> HttpResponse:
    """Render the source dialog (htmx) or the source form page."""
    fingerprint = host_fingerprint(source.host_key) if source and source.host_key else ("", "")
    context = {"form": form, "source": source, "fingerprint": fingerprint}
    name = "pack/source_modal.html" if is_htmx(request) else "pack/source_form.html"
    return vary_on_htmx(render(request, name, context, status=status))


def _go(request: HttpRequest, url: str) -> HttpResponse:
    """Load ``url``: as a full page after an htmx dialog, as a redirect otherwise."""
    return hx_go(request, url)


def _saved(request: HttpRequest, saved: SavedSource, verb: str) -> HttpResponse:
    """After a save by ``PackSourceCrud``: the source was read (its packs added), then its page.
    A new SSH source got its key instead, shown with what to do with it (a read-only deploy key
    on the repository); it is read once the key is on the repository."""
    source = saved.source
    if saved.key_generated:
        messages.success(
            request,
            f"Source {source.name} {verb}: add its public key on the repository as a read-only"
            " deploy key, then read it again.",
        )
    else:
        messages.success(request, f"Source {source.name} {verb}")
        if saved.read_error:
            outcome = [("error", saved.read_error)]
        else:
            outcome = _outcome(source, saved.refs, saved.sync)
        for status, message in outcome:
            add_message(request, message, status)
    return _go(request, reverse("packs:source", args=[source.pk]))


class PackSourceCreateView(RoleRequiredMixin, View):
    """Add a source."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the empty form."""
        return _form_response(request, PackSourceForm(), None)

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save the source, or show the errors (422)."""
        try:
            saved = PackSourceCrud(request.user).create(request.POST)
        except Invalid as error:
            return _form_response(request, error.form, None, status=422)
        return _saved(request, saved, "added")


class PackSourceEditView(RoleRequiredMixin, View):
    """Edit a source; an empty token keeps the stored one."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the form, without the token."""
        source = get_object_or_404(PackSource, pk=pk)
        return _form_response(request, PackSourceForm(instance=source), source)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Save, or show the errors (422)."""
        source = get_object_or_404(PackSource, pk=pk)
        try:
            saved = PackSourceCrud(request.user).update(pk, request.POST)
        except Invalid as error:
            return _form_response(request, error.form, source, status=422)
        return _saved(request, saved, "saved")


class PackSourceView(RoleRequiredMixin, View):
    """The page of a source: the packs of its repository, added or not, and how to write one."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Read the default branch and list its folders with a ``pack.json``."""
        source = get_object_or_404(PackSource, pk=pk)
        error, rows = "", []
        try:
            rows = PackSourceCrud(request.user).folder_rows(pk)
        except Conflict as exc:
            error = str(exc)
            # The packs already added still show, with the versions they read.
            rows = pack_sources.folder_rows([], list(source.packs.order_by("folder")))
        source.refresh_from_db()
        tags, branches = pack_git.ref_names(source)
        added = sum(1 for row in rows if row.pack)
        repo = pack_sources.repo_web(source.url)
        context = {
            "source": source,
            "source_web": repo.web if repo is not None else None,
            "rows": pack_sources.folder_lines(rows),
            "error": error,
            "tags": tags,
            "branches": branches,
            "other_branches": [name for name in branches if name != source.default_ref],
            "added_count": added,
            "new_count": len(rows) - added,
            "awaits_key": source.is_ssh and not source.fetched_at,
        }
        return render(request, "pack/source.html", context)


def _read_outcome(request: HttpRequest, source: PackSource) -> list[tuple[str, str]]:
    """Read ``source`` (its refs, then its packs follow the default branch) and return what it
    did, as ``(status, message)`` pairs: the summary first, then one error per folder that could
    not be read."""
    try:
        refs, result = PackSourceCrud(request.user).read(source.pk)
    except Conflict as exc:
        return [("error", str(exc))]
    return _outcome(source, refs, result)


def _outcome(
    source: PackSource, refs: dict, result: pack_sources.SyncResult
) -> list[tuple[str, str]]:
    """What a read of ``source`` did, as ``(status, message)`` pairs: the summary first, then
    one error per folder that could not be read."""
    summary = (
        f"{source.name}: {len(refs['tags'])} tags, {len(refs['branches'])} branches; {result.text}"
    )
    return [("success", summary)] + [("error", f"{source.name}, {e}") for e in result.errors]


def _read(request: HttpRequest, source: PackSource) -> None:
    """Read ``source`` and say what it did in the messages."""
    for status, message in _read_outcome(request, source):
        add_message(request, message, status)


class PackSourceRefreshView(RoleRequiredMixin, View):
    """Read the source again: its branches and tags, then its packs follow the default branch.

    From the Packs page (``next=list``) through htmx, the answer is the packs table out of band
    and one toast (a warning when a folder could not be read, naming it). From the page of the
    source, whose blocks all change, and without htmx: messages, then the page loads again.
    """

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Fetch the refs, say how many, and refresh the list or the page of the source."""
        source = get_object_or_404(PackSource, pk=pk)
        to_list = request.POST.get("next") == "list"
        if to_list and is_htmx(request):
            outcome = _read_outcome(request, source)
            status = outcome[0][0] if len(outcome) == 1 else "warning"
            return end_on_list(request, " ".join(message for _, message in outcome), status)
        _read(request, source)
        if to_list:
            return redirect("packs:list")
        return redirect("packs:source", pk=source.pk)


class PackSourceDeleteView(RoleRequiredMixin, View):
    """Delete a source no pack is read from."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Ask for confirmation: a dialog through htmx, a page otherwise."""
        source = get_object_or_404(PackSource, pk=pk)
        all_packs = list(source.packs.order_by("name"))
        context = {
            "source": source,
            "pack_count": len(all_packs),
            "used_packs": [p.name for p in all_packs if packs.usage(p).in_use],
        }
        name = "pack/source_delete_modal.html" if is_htmx(request) else "pack/source_delete.html"
        return vary_on_htmx(render(request, name, context))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Delete the source and its cache, then load the Packs page (the page of the source
        is gone). Refused while a lab uses one of its packs: an error toast, the page stays."""
        source = get_object_or_404(PackSource, pk=pk)
        try:
            PackSourceCrud(request.user).delete(pk)
        except Conflict as exc:
            if is_htmx(request):
                return end_with_swap(HttpResponse(""), str(exc), "error")
            add_message(request, str(exc), "error")
            return redirect("packs:source", pk=source.pk)
        return end_with_reload(request, reverse("packs:list"), f"Source {source.name} deleted")


class PackSourcePreviewView(RoleRequiredMixin, View):
    """What a folder of the source holds (``pack.json`` and files), as a fragment the source
    page opens under the folder's line."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Read the folder at the default branch; nothing is saved."""
        source = get_object_or_404(PackSource, pk=pk)
        folder = request.GET.get("folder", "")
        error, parsed = "", None
        try:
            parsed = PackSourceCrud(request.user).preview(pk, folder, request.GET.get("ref", ""))
        except Conflict as exc:
            error = str(exc)
        files = (
            [{"name": name, "size": len(data)} for name, data in sorted(parsed.files.items())]
            if parsed
            else []
        )
        context = {
            "source": source,
            "folder": folder,
            "pack": parsed,
            "files": files,
            "total_size": sum(file["size"] for file in files),
            "sections": steps_readonly.sections(parsed.sections) if parsed else [],
            "error": error,
        }
        return render(request, "pack/partials/source_preview.html", context)


class PackSourceAuthHintView(RoleRequiredMixin, View):
    """The hint under "Authentication" of the source form, for the ``url`` and ``auth`` typed:
    the form swaps it in (htmx) when either changes. Nothing is saved."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the hint for the query's URL and authentication."""
        hint = pack_sources.auth_hint(request.GET.get("url", ""), request.GET.get("auth", ""))
        return render(request, "pack/partials/source_auth_hint.html", {"hint": hint})


class PackReadVersionView(RoleRequiredMixin, View):
    """Read one more version of a Git pack (a tag, a branch or a commit)."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Read it; the pack page shows it."""
        pack = get_object_or_404(Pack, pk=pk, source__isnull=False)
        ref = (request.POST.get("ref") or request.POST.get("ref_typed") or "").strip()
        try:
            version = PackCrud(request.user).read_version(pk, ref)
        except Conflict as exc:
            messages.error(request, str(exc))
            return redirect("packs:detail", pk=pack.pk)
        messages.success(request, f"{pack.name} read at {version.short}")
        return redirect(f"{reverse('packs:detail', args=[pack.pk])}?version={version.commit}")


class PackMoveToGitView(RoleRequiredMixin, View):
    """Move a pack that has no source to a folder of a source: from then on its versions come
    from the repository (its own content stays as the version ``legacy``)."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Attach the pack to the chosen source and folder."""
        pack = get_object_or_404(Pack, pk=pk, source__isnull=True)
        get_object_or_404(PackSource, pk=request.POST.get("source") or 0)
        try:
            moved = PackCrud(request.user).move_to_git(
                pk, request.POST.get("source"), request.POST.get("folder", "")
            )
        except Conflict as exc:
            messages.error(request, str(exc))
            return redirect("packs:detail", pk=pack.pk)
        if getattr(moved, "warning", ""):
            messages.warning(request, moved.warning)
        else:
            messages.success(request, f"{moved.name} is read from {moved.source.name}")
        return redirect("packs:detail", pk=pack.pk)
