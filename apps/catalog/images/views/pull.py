"""Pull dialog: browse a registry, then pull an image into the library.

``/images/pull`` opens the dialog in ``#modal-container`` through htmx (a full page when opened
directly) and starts the pull on POST. While the administrator types, two fragments refresh:
the repository list (``/images/pull/repositories``) and the tag panel with the reference to
pull (``/images/pull/tags``). Opened directly, both redirect to the pull page with the same
values, which renders the lists itself.
"""

import json
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.images.forms.pull import PullChoice, PullForm
from apps.catalog.images.services import browse
from apps.catalog.images.services.crud import ImageCrud
from apps.catalog.images.services.reference import InvalidReference, PullTarget, split_reference
from apps.catalog.images.services.registry_crud import search_repositories
from apps.catalog.models import Image, Registry
from apps.core.errors import Conflict, Invalid, NotFound
from apps.core.htmx import hx_go, hx_notify, hx_trigger, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin

#: Query parameters of the dialog, kept when a fragment URL redirects to the pull page.
_FIELDS = ("registry", "repository", "tag")
#: Query parameter set while the administrator types in the repository field.
TYPED = "typed"


def _registry(value: str | None) -> Registry | None:
    """The registry with id ``value``, else the first selectable one in the dialog order (the
    default, Docker Hub, then by name; a registry whose last test failed is disabled there)."""
    if value and str(value).isdigit():
        found = Registry.objects.filter(pk=int(value)).first()
        if found:
            return found
    selectable = Registry.objects.default_first().exclude(last_test_ok=False).first()
    return selectable or Registry.objects.default()


def _values(data) -> dict[str, str]:
    """Registry id, repository and tag from a query or a POST."""
    return {name: data.get(name, "").strip() for name in _FIELDS}


def repositories_context(registry: Registry | None, query: str) -> dict:
    """Context of the repository list for ``query`` (a name or a full reference)."""
    repos = search_repositories(registry, query)
    context = {"repos": repos}
    if query.strip().endswith("/") and (repos.items or repos.folders):
        # A folder typed (``netos/``): the list offers to pull all its images at once.
        choice = PullChoice(registry, query, "")
        context["folder_prefix"] = query.strip()
        context["folder_count"] = len(folder_context(choice.registry, query.strip())["repos"])
    return context


def is_full_reference(text: str) -> bool:
    """True when ``text`` names a registry host or a tag (``docker.io/library/busybox:1.36``):
    typed out, it is a reference to pull, not the start of a search."""
    try:
        host, _path, tag = split_reference(text)
    except InvalidReference:
        return True
    return bool(host or tag)


#: Query parameter that carries ``tag_scope`` of the repository the tag panel was drawn for.
TAG_FOR = "tag_for"


def tag_scope(registry: Registry | None, repository: str) -> str:
    """Identify the repository a tag list belongs to: its registry and the text typed or picked."""
    return f"{registry.pk if registry else ''}|{repository.strip()}"


def folder_context(registry: Registry | None, prefix: str) -> dict:
    """The images of the folder ``prefix`` (``netos/``): ``{"prefix", "repos", "truncated",
    "message"}``, for the panel that pulls them all."""
    context = {"prefix": prefix, "repos": [], "truncated": False, "message": ""}
    if registry is None:
        context["message"] = "Declare a registry first."
        return context
    found = browse.search_repositories(registry, prefix)
    wanted = prefix.lower()
    context["repos"] = [r.name for r in found.items if r.name.lower().startswith(wanted)]
    context["truncated"] = found.truncated
    context["message"] = found.message or "No image in this folder."
    return context


def tags_context(registry: Registry | None, repository: str, tag: str, typed: bool = False) -> dict:
    """Context of the tag panel: tags of the repository, the chosen tag, the reference.

    ``typed``: the repository field is being typed in. A full reference then shows its tags and
    what will be pulled at once; a plain name is still a search, the panel waits for a pick.
    """
    choice = PullChoice(registry, repository, tag)
    context = {"choice": choice, "arch": settings.IMAGE_ARCH, "tags": None, "target": None}
    if typed and not is_full_reference(repository):
        choice.error = ""
        return context
    if repository.strip().endswith("/"):
        # A folder (``netos/``) is not a repository whose tags to read: the panel lists its
        # images, to pull all of them at once.
        choice.error = ""
        context["folder"] = folder_context(registry, repository.strip())
        return context
    if choice.error or choice.registry is None or not choice.path:
        return context
    try:
        path = PullTarget.build(choice.registry, choice.path, "latest").path
    except InvalidReference as exc:
        choice.error = str(exc)
        return context
    tags = browse.list_tags(choice.registry, path)
    selected = choice.tag
    if not selected and tags.items:
        selected = "latest" if "latest" in tags.items else tags.items[0]
    if selected and tags.items and selected not in tags.items:
        tags.items.insert(0, selected)
    choice.tag = selected
    target = choice.target() if selected else None
    pulled = set()
    if target:
        pulled = set(
            Image.objects.live()
            .filter(repository=target.image_repository, status=Image.Status.READY)
            .values_list("tag", flat=True)
        )
    context.update({"tags": tags, "target": target, "selected": selected, "pulled": pulled})
    return context


def _dialog_context(values: dict[str, str], form: PullForm | None = None) -> dict:
    """Context of the whole dialog (or page) for ``values``."""
    registry = _registry(values["registry"])
    context = {
        "form": form,
        "values": values,
        "registries": Registry.objects.default_first(),
        "registry": registry,
    }
    context.update(repositories_context(registry, values["repository"]))
    context.update(tags_context(registry, values["repository"], values["tag"]))
    context["tag_for"] = tag_scope(registry, values["repository"])
    return context


def _dialog(request: HttpRequest, context: dict, status: int = 200) -> HttpResponse:
    """Render the dialog (htmx) or the pull page."""
    template = "image/pull_modal.html" if is_htmx(request) else "image/pull.html"
    return vary_on_htmx(render(request, template, context, status=status))


class PullView(RoleRequiredMixin, View):
    """Pull dialog (administrators): browse, then queue the pull."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the dialog, prefilled from the query string."""
        return _dialog(request, _dialog_context(_values(request.GET)))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Queue the pull, or show the errors with status 422."""
        values = _values(request.POST)
        try:
            image = ImageCrud(request.user).pull(request.POST.dict())
        except (Invalid, Conflict) as error:
            form = error.form
        else:
            messages.success(request, f"Pull started: {image.reference}")
            url = reverse("images:list") + "?tab=library"
            return hx_go(request, url)
        return _dialog(request, _dialog_context(values, form), status=422)


class PullFolderView(RoleRequiredMixin, View):
    """Pull the images ticked in a folder panel (``netos/``) at once."""

    def post(self, request: HttpRequest) -> HttpResponse:
        """Start one pull per image; the library shows them, with what was skipped."""
        values = _values(request.POST)
        data = {
            "registry": values["registry"],
            "repositories": request.POST.getlist("repos"),
            "tag": request.POST.get("folder_tag", ""),
        }
        try:
            result = ImageCrud(request.user).pull_folder(data)
        except (Invalid, NotFound) as error:
            context = _dialog_context(values)
            context["folder_error"] = error.message
            return _dialog(request, context, status=422)
        if not result.started:
            context = _dialog_context(values)
            context["folder_error"] = _folder_report(result) or "Nothing was started."
            return _dialog(request, context, status=422)
        messages.success(request, f"Pull started for {len(result.started)} images")
        if report := _folder_report(result):
            messages.warning(request, report)
        url = reverse("images:list") + "?tab=library"
        return hx_go(request, url)


class PullReferenceView(RoleRequiredMixin, View):
    """``POST /images/pull/reference``: pull an image named by its reference (JSON), for the studio
    when a node uses an image that is not in the library. Answers ``{ok, reference, registry}`` or
    ``{ok: false, code, message}``."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> JsonResponse:
        """Start the pull from the declared registries, or say why not."""
        try:
            reference = str(json.loads(request.body or b"{}").get("reference") or "")
        except ValueError, AttributeError:
            return JsonResponse(
                {"ok": False, "code": "bad_request", "message": "Bad body."}, status=400
            )
        try:
            result = ImageCrud(request.user).pull_reference(reference)
        except (Invalid, Conflict) as error:
            status = 422 if isinstance(error, Invalid) else 409
            body = {"ok": False, "code": error.code, "message": error.message}
            return JsonResponse(body, status=status)
        return JsonResponse(
            {
                "ok": True,
                "image": result.image.pk,
                "reference": result.image.reference,
                "registry": result.registry.name,
            }
        )


#: The status that stops the polling of htmx (``hx-trigger="every 2s"``).
STOP_POLLING = 286


class PullStatusView(RoleRequiredMixin, View):
    """``GET /images/<id>/pull-status``: where a pull stands, for the studio that started it.

    The studio parks a box that htmx reads every 2 s (``studio/panel.js`` ``watchPull``) and
    shows it in place of the Pull button: the bytes received while it pulls
    (``image/partials/pull_status.html``). The end answers 286, which stops the polling, with a
    toast and ``pull-ended`` (``{ok}``): the studio validates the topology again. Opened
    directly, the Images page.
    """

    http_method_names = ["get"]

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Render where the pull of the image row stands (404 for an unknown id)."""
        image = get_object_or_404(Image, pk=pk)
        if not is_htmx(request):
            return redirect("images:list")
        if image.status == Image.Status.PULLING:
            return vary_on_htmx(
                render(request, "image/partials/pull_status.html", {"image": image})
            )
        response = HttpResponse("", status=STOP_POLLING)
        ok = image.status == Image.Status.READY
        # The toast first: ``pull-ended`` takes the box out of the page, and an event fired on
        # it then would not reach the toasts.
        if ok:
            hx_notify(response, f"{image.reference} is in the library.")
        else:
            reason = image.status_message or "see the Images page."
            hx_notify(response, f"Pull of {image.reference} failed: {reason}", "error")
        hx_trigger(response, "pull-ended", {"ok": ok})
        return vary_on_htmx(response)


def _folder_report(result) -> str:
    """What a pull of several images skipped: running already, refused with the reason."""
    parts = []
    if result.running:
        parts.append(f"already being pulled: {', '.join(result.running)}")
    parts.extend(f"{repository}: {reason}" for repository, reason in result.failed)
    return "; ".join(parts)


class _FragmentView(RoleRequiredMixin, View):
    """A dialog fragment; opened directly, the pull page with the same values."""

    template = ""

    def context(self, values: dict[str, str]) -> dict:
        """Context of the fragment."""
        raise NotImplementedError

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the fragment for htmx, else redirect to the pull page."""
        values = _values(request.GET)
        if not is_htmx(request):
            return redirect(reverse("images:pull") + "?" + urlencode(values))
        return vary_on_htmx(render(request, self.template, self.context(values)))


class PullRegistryView(_FragmentView):
    """Another registry picked in the dialog: the repository field and the tag panel, empty,
    with the repositories of that registry. The repository and the tag typed belong to the
    previous registry: the server leaves them out, whatever the page sends."""

    template = "image/partials/pull_registry.html"

    def context(self, values: dict[str, str]) -> dict:
        """The dependent fields for the registry alone."""
        return _dialog_context({"registry": values["registry"], "repository": "", "tag": ""})


class PullRepositoriesView(_FragmentView):
    """Repository list of the dialog for the typed text."""

    template = "image/partials/pull_repositories.html"

    def context(self, values: dict[str, str]) -> dict:
        """Search the chosen registry."""
        return repositories_context(_registry(values["registry"]), values["repository"])


class PullTagsView(_FragmentView):
    """Tag panel of the dialog for the chosen repository."""

    template = "image/partials/pull_tags.html"

    def context(self, values: dict[str, str]) -> dict:
        """List the tags and build the reference."""
        registry = _registry(values["registry"])
        typed = self.request.GET.get(TYPED) == "1"
        # The panel sends back the tag it showed and the repository it showed it for: for another
        # repository (a click in the list, another registry) that tag does not apply.
        shown_for = self.request.GET.get(TAG_FOR, "")
        asked = tag_scope(registry, values["repository"])
        tag = values["tag"] if not shown_for or shown_for == asked else ""
        context = tags_context(registry, values["repository"], tag, typed)
        context["tag_for"] = asked
        return context
