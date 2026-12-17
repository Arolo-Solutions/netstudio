"""Actions of the Configurations tab (``/labs/<id>/configs/...``).

Reading (view, download, compare, zip) needs read access; everything that changes a version or
the boot choice needs write access. HTMX gets the tab back (``HX-Retarget: #tab-content``) with
a toast and the dialog closed; a plain request goes back to the tab with a message.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import urlencode
from django.views import View

from apps.core.errors import Conflict, Invalid
from apps.core.htmx import end_with_swap, is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.forms import ConfigEditForm, ConfigUploadForm
from apps.labs.models import Node, NodeConfig
from apps.labs.services.access import Access
from apps.labs.services.config_crud import ConfigCrud
from apps.labs.services.configs import (
    config_bytes,
    config_text,
    download_name,
)
from apps.labs.services.console_text import config_warning
from apps.labs.views.common import lab_context, lab_url, posted
from apps.labs.views.configs_tab import compare_context


def configs_url(lab, node: Node | None = None) -> str:
    """Return the URL of the Configurations tab, on ``node`` when given."""
    url = lab_url(lab, "configs")
    return f"{url}&{urlencode({'node': node.name})}" if node is not None else url


class _ConfigsView(LabAccessMixin, View):
    """A view of the Configurations tab of a lab."""

    def node(self, node_id: int) -> Node:
        """Return the router or firewall ``node_id`` of the lab, or 404 (apps have none)."""
        nodes = self.lab.nodes.with_configs().select_related("template", "lab")
        return get_object_or_404(nodes, pk=node_id)

    def config(self, config_id: int) -> NodeConfig:
        """Return the version ``config_id`` of a node of the lab, or 404."""
        configs = NodeConfig.objects.select_related("node", "node__lab", "node__template")
        return get_object_or_404(configs, pk=config_id, node__lab=self.lab)

    def tab(
        self, request: HttpRequest, node: Node | None, message: str, status: str = "success"
    ) -> HttpResponse:
        """Answer a change: the tab with a toast for HTMX, else a redirect to the tab."""
        if not is_htmx(request):
            level = {"success": messages.success, "warning": messages.warning}
            level.get(status, messages.error)(request, message)
            return redirect(configs_url(self.lab, node))
        self.lab.refresh_from_db()
        name = node.name if node is not None else ""
        context = lab_context(request, self.lab, self.lab_access, "configs", node_name=name)
        response = render(request, "lab/partials/tab_configs.html", context)
        response["HX-Retarget"] = "#tab-content"
        response["HX-Reswap"] = "innerHTML"
        return end_with_swap(response, message, status)

    def modal(self, request: HttpRequest, template: str, context: dict, status: int = 200):
        """Render a dialog for HTMX; opened directly, go to the tab instead."""
        if not is_htmx(request):
            return redirect(configs_url(self.lab, context.get("node")))
        context = {"lab": self.lab, **context}
        return vary_on_htmx(render(request, template, context, status=status))


class ConfigVersionView(_ConfigsView):
    """Show one version in a dialog (read access)."""

    def get(self, request: HttpRequest, lab_id: int, config_id: int) -> HttpResponse:
        """Render the dialog with the text of the version."""
        config = self.config(config_id)
        context = {"config": config, "node": config.node, "text": config_text(config)}
        return self.modal(request, "lab/config_view_modal.html", context)


class ConfigDownloadView(_ConfigsView):
    """Download one version: ``<node>-v<n>.cfg``, or ``.tar`` for a multi-file one."""

    def get(self, request: HttpRequest, lab_id: int, config_id: int) -> HttpResponse:
        """Return the stored bytes as an attachment."""
        config = self.config(config_id)
        content_type = "application/x-tar" if config.file else "text/plain; charset=utf-8"
        response = HttpResponse(config_bytes(config), content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{download_name(config)}"'
        return response


class ConfigZipView(_ConfigsView):
    """Download the latest saved version of every node as a zip."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return ``<lab>-configs.zip``."""
        name, data = ConfigCrud(request.user).zip(self.lab.pk)
        response = HttpResponse(data, content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{name}-configs.zip"'
        return response


class ConfigDiffView(_ConfigsView):
    """The Compare panel of a node for two of its versions (read access)."""

    def get(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """Render the panel; ``old`` and ``new`` are version ids of the node."""
        node = self.node(node_id)
        if not is_htmx(request):
            return redirect(configs_url(self.lab, node))
        versions = list(node.configs.order_by("-version"))
        by_id = {str(config.pk): config for config in versions}
        old = by_id.get(request.GET.get("old", ""))
        new = by_id.get(request.GET.get("new", ""))
        context = {
            "lab": self.lab,
            "cfg_node": node,
            "compare": compare_context(versions, old, new),
        }
        return vary_on_htmx(render(request, "lab/partials/config_compare.html", context))


class ConfigPinView(_ConfigsView):
    """Pin or unpin a version: a pinned version is never deleted by the retention."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int, config_id: int) -> HttpResponse:
        """The button lives on the tab."""
        return redirect(configs_url(self.lab, self.config(config_id).node))

    def post(self, request: HttpRequest, lab_id: int, config_id: int) -> HttpResponse:
        """Flip the pin."""
        config = ConfigCrud(request.user).pin(self.lab.pk, config_id)
        state = "pinned" if config.pinned else "unpinned"
        return self.tab(request, config.node, f"{config.node.name} v{config.version} {state}")


class ConfigDeleteView(_ConfigsView):
    """Delete a version, after a confirmation dialog."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int, config_id: int) -> HttpResponse:
        """Ask for confirmation."""
        config = self.config(config_id)
        context = {"config": config, "node": config.node}
        return self.modal(request, "lab/config_delete_modal.html", context)

    def post(self, request: HttpRequest, lab_id: int, config_id: int) -> HttpResponse:
        """Delete the version and its file."""
        config, was_chosen = ConfigCrud(request.user).delete(self.lab.pk, config_id)
        node = config.node
        message = f"{node.name} v{config.version} deleted"
        if was_chosen:
            message += f"; {node.name} now boots with its latest saved version"
        return self.tab(request, node, message)


class ConfigUploadView(_ConfigsView):
    """Upload a configuration file as a new version of a node."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """Render the upload dialog."""
        node = self.node(node_id)
        return self.modal(request, "lab/config_upload_modal.html", self.form_context(node))

    def form_context(self, node: Node, form: ConfigUploadForm | None = None) -> dict:
        """Return the dialog context."""
        return {"node": node, "form": form or ConfigUploadForm()}

    def post(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """Save the file as the next version, or show why it is refused (422)."""
        node = self.node(node_id)
        form = ConfigUploadForm()
        try:
            result = ConfigCrud(request.user).upload(
                self.lab.pk, node.pk, posted(request), request.FILES.get("file")
            )
        except Invalid as error:
            form = error.form
        else:
            version = f"{node.name} v{result.config.version}"
            if result.created:
                if warning := config_warning(result.config):
                    # Non-ASCII text is kept as it is, the tab offers an ASCII copy.
                    return self.tab(request, node, f"{version} uploaded. {warning}", "warning")
                return self.tab(request, node, f"{version} uploaded")
            return self.tab(request, node, f"Same as {version}: no new version")
        if not is_htmx(request):
            message = " ".join(error for errors in form.errors.values() for error in errors)
            messages.error(request, message)
            return redirect(configs_url(self.lab, node))
        context = {"lab": self.lab, **self.form_context(node, form)}
        return vary_on_htmx(render(request, "lab/config_upload_modal.html", context, status=422))


class ConfigEditView(_ConfigsView):
    """Edit the text of a configuration in the browser, saved as a new version: it boots with it at
    the next start, like an upload."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """Render the editor with the text of ``?from=<version>``, else the latest version, else
        the template default. A multi-file (tar) version is not edited here."""
        node = self.node(node_id)
        source = None
        if request.GET.get("from", "").isdigit():
            source = self.config(int(request.GET["from"]))
            if source.node_id != node.pk:
                source = None
        if source is None:
            source = NodeConfig.objects.filter(node=node).order_by("-version").first()
        if source is not None and source.file:
            return self.tab(
                request,
                node,
                f"{node.name} v{source.version} has several files: download it, edit it and "
                "upload it.",
                "warning",
            )
        text = source.content if source is not None else node.template.startup_config
        form = ConfigEditForm(initial={"content": text})
        return self.modal(
            request, "lab/config_edit_modal.html", self.edit_context(node, form, source)
        )

    def edit_context(self, node: Node, form: ConfigEditForm, source: NodeConfig | None) -> dict:
        """Return the dialog context."""
        return {"node": node, "form": form, "source": source}

    def post(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """Save the text as the next version, or show why it is refused (422)."""
        node = self.node(node_id)
        try:
            result = ConfigCrud(request.user).edit(self.lab.pk, node.pk, request.POST)
        except Invalid as error:
            form = error.form
        else:
            version = f"{node.name} v{result.config.version}"
            if result.created:
                return self.tab(
                    request, node, f"{version} saved: {node.name} boots with it at the next start"
                )
            return self.tab(request, node, f"Same as {version}: no new version")
        if not is_htmx(request):
            message = " ".join(error for errors in form.errors.values() for error in errors)
            messages.error(request, message)
            return redirect(configs_url(self.lab, node))
        context = {"lab": self.lab, **self.edit_context(node, form, None)}
        return vary_on_htmx(render(request, "lab/config_edit_modal.html", context, status=422))


class ConfigAsciiCopyView(_ConfigsView):
    """Save an ASCII copy of a version as a new version."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int, config_id: int) -> HttpResponse:
        """The button lives on the tab."""
        return redirect(configs_url(self.lab, self.config(config_id).node))

    def post(self, request: HttpRequest, lab_id: int, config_id: int) -> HttpResponse:
        """Transliterate the version (``console_text.ascii_text``) into the next version."""
        config = self.config(config_id)
        node = config.node
        try:
            result = ConfigCrud(request.user).ascii_copy(self.lab.pk, config_id)
        except Conflict as exc:
            return self.tab(request, node, str(exc), status="error")
        if not result.created:
            return self.tab(request, node, f"Same as {node.name} v{result.config.version}")
        message = f"{node.name} v{result.config.version} saved: ASCII copy of v{config.version}"
        return self.tab(request, node, message)


class ConfigStartupView(_ConfigsView):
    """Choose what a node boots with at the next start."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """The select lives on the tab."""
        return redirect(configs_url(self.lab, self.node(node_id)))

    def post(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """``startup`` is ``latest``, ``template`` or the id of a version of the node."""
        try:
            node, version = ConfigCrud(request.user).set_startup(
                self.lab.pk, self.node(node_id).pk, request.POST.get("startup", "")
            )
        except Conflict as exc:
            return self.tab(request, self.node(node_id), str(exc), status="error")
        node.refresh_from_db(fields=["startup_choice"])
        choice = node.startup_choice
        if version is not None:
            label = f"v{version.version}"
        elif choice == Node.StartupChoice.LATEST:
            label = "its latest saved version"
        else:
            label = "its template default"
        return self.tab(request, node, f"{node.name} boots with {label} at the next start")


class ConfigResetView(_ConfigsView):
    """Reset every node of the lab to its template default."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Ask for confirmation."""
        context = {"node_name": request.GET.get("node", "")}
        return self.modal(request, "lab/config_reset_modal.html", context)

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Reset the startup choice of every node; saved versions are kept."""
        ConfigCrud(request.user).reset_startup(self.lab.pk)
        node = None
        if name := request.POST.get("node", ""):
            node = self.lab.nodes.filter(name=name).first()
        return self.tab(request, node, "All nodes will boot with their template defaults")
