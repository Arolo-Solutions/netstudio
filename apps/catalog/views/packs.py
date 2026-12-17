"""Packs (provisioning 2.2): new pack, pack page, files, delete.

Administrators only, like the templates and stacks. A pack page edits the name, the
description and the steps, and lists the files grouped by the request that sends them, with
upload of several files at once (an existing name is replaced), download and delete. Delete
is refused while a stack applies the pack.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.forms import PackForm
from apps.catalog.models import Pack, PackSource, Stack
from apps.catalog.services import pack_layout, pack_page, pack_sources, packs, steps_values
from apps.catalog.services.crud import PackCrud
from apps.catalog.views.steps_check import pack_catalog
from apps.core.errors import Conflict, Invalid
from apps.core.htmx import end_with_reload, end_with_swap, is_htmx, page_query, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin


def _pack_data(request: HttpRequest) -> dict:
    """Read the post of the pack page into the dict ``PackCrud.save`` takes."""
    return {
        "name": request.POST.get("name", ""),
        "description": request.POST.get("description", ""),
        "steps": request.POST.get("steps", ""),
        "stacks": request.POST.getlist("for_stacks"),
    }


def _render(
    request: HttpRequest, form: PackForm, pack: Pack | None, status: int = 200
) -> HttpResponse:
    """Render the pack page for ``form``."""
    context = {
        "form": form,
        "pack": pack,
        "usage": packs.usage(pack) if pack else packs.PackUsage(),
        "files": list(pack.files.all()) if pack else [],
        "pack_data": packs.editor_packs(pack),
        # What the editor draws of the steps it opens with (lines, folds, counts, kept values).
        "steps_catalog": pack_catalog(pack)
        | steps_values.editor_state_of_text(form["steps"].value()),
        "sources": PackSource.objects.order_by("name"),
        "layout": pack_layout.file_groups(pack) if pack else None,
        "runs_on": pack_layout.where_it_runs(pack) if pack else [],
    }
    return render(request, "pack/form.html", context, status=status)


def list_context(request: HttpRequest) -> dict:
    """Context of the packs table: the filters of the request, or for an action posted from the
    list, those of the page it was posted from (``HX-Current-URL``), so the table sent back out
    of band matches the toolbar."""
    params = page_query(request)
    wanted = params.get("stack", "")
    stack = Stack.objects.filter(slug=wanted).first() if wanted else None
    sources = list(PackSource.objects.order_by("name").prefetch_related("packs"))
    search = params.get("q", "").strip()[:100]
    used = params.get("used", "")
    used = used if used in ("used", "unused") else ""
    rows = packs.pack_rows(stack, search, used)
    # The pills count the packs of the search before the stack and the use narrow them.
    every = rows if not (stack or used) else packs.pack_rows(None, search, "")
    counts: dict[str, dict] = {}
    for row in every:
        for section in row["sections"]:
            pill = counts.setdefault(section["slug"], {**section, "count": 0})
            pill["count"] += 1
    return {
        "pill_total": len(every),
        "stack_pills": sorted(counts.values(), key=lambda pill: (pill["tone"], pill["slug"])),
        "used_total": sum(1 for row in every if row["usage"].in_use),
        "search": search,
        "used_filter": used,
        "used_choices": [("", "All"), ("used", "Used by a lab"), ("unused", "Used by no lab")],
        "stack_choices": [("", "All stacks")]
        + [(s.slug, s.name) for s in Stack.objects.arolo_first()],
        "filtered": bool(search or stack or used),
        "groups": pack_sources.group_by_source(rows, sources),
        "pack_rows": rows,
        "pack_count": len(rows),
        "stack_filter": stack,
        "all_stacks": Stack.objects.arolo_first(),
        "source_count": len(sources),
    }


def end_on_list(request: HttpRequest, message: str, status: str = "success") -> HttpResponse:
    """End an action posted from the Packs page through htmx: the packs table out of band, a
    toast, the dialog closed."""
    context = {**list_context(request), "oob": True}
    response = render(request, "pack/partials/packs.html", context)
    return end_with_swap(response, message, status)


class PackListView(RoleRequiredMixin, View):
    """The Packs page: one table, the packs grouped by source, each row folded with its detail;
    a search and a filter per column (``stack``, ``used``), swapped by htmx."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the list."""
        return render(request, "pack/list.html", list_context(request))


class PackHowtoView(RoleRequiredMixin, View):
    """How to write a pack: a dialog through htmx, the Packs page otherwise."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the dialog."""
        if not is_htmx(request):
            return redirect("packs:list")
        return vary_on_htmx(render(request, "pack/howto_modal.html"))


class PackCreateView(RoleRequiredMixin, View):
    """Add a pack to the catalog."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the empty form."""
        return _render(request, PackForm(), None)

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save the pack, or show the errors (422)."""
        try:
            pack = PackCrud(request.user).save(_pack_data(request))
        except Invalid as error:
            return _render(request, error.form, None, status=422)
        messages.success(request, f"Pack {pack.name} saved")
        return redirect("packs:detail", pk=pack.pk)


def _git_page(request: HttpRequest, pack: Pack) -> HttpResponse:
    """The page of a pack read from Git, in four tabs (``pack_page.context``)."""
    return render(request, "pack/git.html", pack_page.context(pack, request.GET))


class PackDetailView(RoleRequiredMixin, View):
    """The pack page: edit it, manage its files (a pack read from Git is read only)."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the form filled with the pack, or the versions of a Git pack."""
        pack = get_object_or_404(Pack.objects.select_related("source"), pk=pk)
        if pack.source_id:
            return _git_page(request, pack)
        return _render(request, PackForm(instance=pack), pack)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Save the changes, or show the errors (422)."""
        pack = get_object_or_404(Pack, pk=pk)
        if pack.source_id:
            messages.error(request, f"{pack.name} is read from Git: change it in its repository.")
            return redirect("packs:detail", pk=pack.pk)
        try:
            pack = PackCrud(request.user).save(_pack_data(request), pk)
        except Invalid as error:
            return _render(request, error.form, Pack.objects.get(pk=pk), status=422)
        messages.success(request, f"Pack {pack.name} saved")
        return redirect("packs:detail", pk=pack.pk)


class PackDeleteView(RoleRequiredMixin, View):
    """Delete a pack no stack applies.

    From the Packs page, the dialog posts through htmx and the answer is the packs table out of
    band, a toast and the dialog closed. From the pack page (``from=page``), which the delete
    removes, and without htmx: a message, then the Packs page loads.
    """

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Ask for confirmation: a dialog through htmx, a page otherwise. ``from=page``: asked
        from the pack page; ``from=source``: from the page of the pack's source, which the
        answer goes back to."""
        pack = get_object_or_404(Pack.objects.select_related("source"), pk=pk)
        origin = request.GET.get("from", "")
        context = {
            "pack": pack,
            "usage": packs.usage(pack),
            "from_page": origin == "page",
            "from_source": origin == "source" and pack.source_id is not None,
        }
        name = "pack/delete_modal.html" if is_htmx(request) else "pack/confirm_delete.html"
        return vary_on_htmx(render(request, name, context))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Delete the pack, unless a stack applies it. A Git pack is removed from NetStudio
        only: its folder stays in the repository and can be added again."""
        pack = get_object_or_404(Pack, pk=pk)
        origin = request.POST.get("from", "")
        back = reverse("packs:list")
        if origin == "source" and pack.source_id:
            back = reverse("packs:source", args=[pack.source_id])
        on_list = is_htmx(request) and origin not in ("page", "source")
        try:
            PackCrud(request.user).delete(pk)
        except Conflict as exc:
            if on_list:
                return end_on_list(request, str(exc), "error")
            stay = back if origin == "source" else reverse("packs:detail", args=[pack.pk])
            return end_with_reload(request, stay, str(exc), "error")
        verb = "removed" if pack.source_id else "deleted"
        message = f"Pack {pack.name} {verb}"
        if on_list:
            return end_on_list(request, message)
        return end_with_reload(request, back, message)


class PackFileUploadView(RoleRequiredMixin, View):
    """Add files to a pack, several at once; a file of the same name is replaced."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Store each uploaded file. ``name`` (a path in the pack) applies to a single file."""
        pack = get_object_or_404(Pack, pk=pk, source__isnull=True)
        uploads = request.FILES.getlist("file")
        if len(uploads) > 1:
            outcome = PackCrud(request.user).put_files(pk, uploads)
            for problem in outcome["errors"]:
                messages.error(request, problem)
            parts = []
            if outcome["added"]:
                parts.append(f"{len(outcome['added'])} added")
            if outcome["replaced"]:
                parts.append(f"{len(outcome['replaced'])} replaced")
            if parts:
                messages.success(request, f"Files {', '.join(parts)}")
            return redirect("packs:detail", pk=pack.pk)
        try:
            _, name, created = PackCrud(request.user).put_file(
                pk, {"name": request.POST.get("name", "")}, request.FILES.get("file")
            )
        except Invalid as error:
            if error.form is not None:
                for errors in error.form.errors.values():
                    for message in errors:
                        messages.error(request, message)
            else:
                messages.error(request, error.message)
            return redirect("packs:detail", pk=pack.pk)
        messages.success(request, f"File {name} {'added' if created else 'replaced'}")
        return redirect("packs:detail", pk=pack.pk)


class PackFileDeleteView(RoleRequiredMixin, View):
    """Remove a file from a pack."""

    def post(self, request: HttpRequest, pk: int, file_pk: int) -> HttpResponse:
        """Delete the file."""
        pack = get_object_or_404(Pack, pk=pk, source__isnull=True)
        file = PackCrud(request.user).delete_file(pk, file_pk)
        messages.success(request, f"File {file.name} removed")
        return redirect("packs:detail", pk=pack.pk)


class PackFileDownloadView(RoleRequiredMixin, View):
    """Download a file of a pack."""

    def get(self, request: HttpRequest, pk: int, file_pk: int) -> HttpResponse:
        """Send the bytes as an attachment."""
        file = PackCrud(request.user).file(pk, file_pk)
        response = HttpResponse(bytes(file.content), content_type="application/octet-stream")
        leaf = file.name.rsplit("/", 1)[-1]
        response["Content-Disposition"] = f'attachment; filename="{leaf}"'
        return response
