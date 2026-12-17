"""The Images page: KPI row, Library tab and Registries tab.

``/images/?tab=library|registries``. Through htmx the tab links load only the tab body into
``#tab-content``, and the Library toolbar reloads only the table (``HX-Target: image-table``).
Opened directly, every URL renders the whole page.

A table reload also carries the KPI row and the Library count out of band, so they follow a
pull, an upload or a push. While a pull or a push runs, the table reloads itself
and toasts how each one ended.
"""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views import View

from apps.catalog.images.services import activity, library, platform, upload
from apps.catalog.models import BuildSource, Image
from apps.core.htmx import hx_notify, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.core.tables import Column, Table

TABS = ("library", "registries", "builds")


#: Columns of the Library table. OS / model and source filter in their headers; the
#: vendor filter stays in the toolbar, as its column is folded under OS / model below 1600 px.
LIBRARY_COLUMNS = (
    Column("chev", css="p2-chev"),
    Column("image", "Image", sort=lambda group: group.repository.lower()),
    Column("vendor", "Vendor", css="ns-col-vendor"),
    Column("os", "OS / model", filter="os", all_label="All OS and models"),
    Column("size", "Size", sort=lambda group: group.size_bytes, css="p2-num"),
    Column("source", "Source", filter="source", all_label="All sources"),
    Column("added", "Added", sort=lambda group: group.added_at, css="ns-col-added"),
    Column("used", "Used by", sort=lambda group: group.used_by, css="p2-num"),
    Column("present", "Present on"),
    Column("actions"),
)


def library_context(request: HttpRequest) -> dict:
    """Context of the Library tab: images filtered by the query of the page the user sees
    (the toolbar and the column filters), sorted, one page of repositories."""
    table = Table(
        request,
        id="image-table",
        columns=LIBRARY_COLUMNS,
        default_sort="image",
        url=reverse("images:list"),
        keep=("tab",),
        transient=("since",),
    )
    data = table.query
    registries = library.registries_with_counts().filter(live_images__gt=0)
    table.set_choices(
        "source",
        [(library.SOURCE_UPLOAD, "Upload"), (library.SOURCE_BUILD, "Built")]
        + [(registry.pk, registry.name) for registry in registries],
    )
    filters = {
        "search": table.search,
        "source": table.value("source"),
        "update": data.get("update", "") if data.get("update") == library.UPDATE_AVAILABLE else "",
    }
    images = platform.with_platform(list(library.library_images(**filters)))
    # The vendor and OS filters offer what the other filters leave.
    vendors, os_models = platform.platform_choices(images)
    table.set_choices("os", [(name, name) for name in os_models])
    filters["vendor"] = data.get("vendor", "") if data.get("vendor", "") in vendors else ""
    filters["os"] = table.value("os")
    table.extra_filters = {"vendor": filters["vendor"], "update": filters["update"]}
    images = library.with_usage(platform.filter_platform(images, filters["vendor"], filters["os"]))
    # One row per repository, its tags on expand, newest first; a page of repositories.
    groups = table.paginate(table.sort_rows(library.group_by_repository(images)))
    return {
        "table": table,
        "images": images,
        "groups": groups,
        "vendor_choices": vendors,
        # The table reloads itself while a pull runs (its progress) or a push to a host does
        # (the Present on column).
        "has_pulling": any(
            image.status == Image.Status.PULLING or image.pulling_again for image in images
        ),
        "has_pushing": activity.pushes_running(),
        # Pulls and pushes that end after this render are reported by the next poll (since).
        "rendered_at": timezone.now().isoformat(),
        "filters": filters,
        "is_filtered": table.filtered,
        "UPDATE_AVAILABLE": library.UPDATE_AVAILABLE,
    }


def registries_context() -> dict:
    """Context of the Registries tab, with the KPI row (its Registries card counts them)."""
    return {"registries": library.registries_with_counts(), "stats": library.library_stats()}


def table_response(request: HttpRequest, context: dict) -> HttpResponse:
    """The library table for htmx, with the KPI row and the Library count out of band."""
    stats = library.library_stats()
    context = {**context, "stats": stats, "image_count": stats["total"], "oob": True}
    return render(request, "image/partials/table.html", context)


def _notify_finished(response: HttpResponse, since: str) -> None:
    """Toast how the pulls and pushes finished since the previous poll ended."""
    moment = parse_datetime(since) if since else None
    if moment is None:
        return
    results = activity.finished_pulls(moment) + activity.finished_pushes(moment)
    if results:
        status = "error" if any(status == "error" for status, _m in results) else "success"
        hx_notify(response, " ".join(message for _s, message in results), status)


class ImageListView(RoleRequiredMixin, View):
    """The Images page (administrators)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the page, a tab body or the library table."""
        tab = request.GET.get("tab", "library")
        if tab not in TABS:
            tab = "library"
        context = {"tab": tab}
        if tab == "library":
            context.update(library_context(request))
            # After a reload the uploader forgot a cut upload: say it can be resumed.
            context["unfinished_uploads"] = upload.unfinished_uploads(request.user)
        elif tab == "builds":
            from apps.catalog.images.views.builds import (
                builds_context,  # builds imports this module
            )

            context.update(builds_context())
        else:
            context.update(registries_context())
        if is_htmx(request):
            if request.headers.get("HX-Target", "") == "image-table" and tab == "library":
                response = table_response(request, context)
                _notify_finished(response, request.GET.get("since", ""))
                context["table"].respond(request, response)
            else:
                response = render(request, f"image/partials/tab_{tab}.html", context)
            return vary_on_htmx(response)
        context["stats"] = library.library_stats()
        context["image_count"] = context["stats"]["total"]
        context["registry_count"] = context["stats"]["registry_total"]
        context["build_source_count"] = BuildSource.objects.count()
        return vary_on_htmx(render(request, "image/list.html", context))
