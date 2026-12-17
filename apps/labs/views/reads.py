"""Read-only requests of the instance panel: a container log, the files of a volume.

Each opens in a dialog that asks the daemon (an operation of a kind that holds nothing, see
``apps.operations.services.reads``) and shows the answer when the job is over, polling every
second. Write access to the lab is needed (``LabAccessMixin``): a log or a file may hold what
a reader must not see.
"""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.http import content_disposition_header
from django.views import View

from apps.core.errors import Conflict
from apps.core.htmx import vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.models import Node, NodeVolume
from apps.labs.services.access import Access
from apps.labs.services.read_crud import ReadCrud
from apps.operations.models import Operation
from apps.operations.services import reads


def _int(value, default: int = 0) -> int:
    """Return ``value`` as an int, ``default`` when it is not one."""
    try:
        return int(value)
    except TypeError, ValueError:
        return default


class _ReadView(LabAccessMixin, View):
    """Base of the read views: write access, fragments for HTMX."""

    access = Access.WRITE

    def fragment(self, request: HttpRequest, template: str, context: dict, status: int = 200):
        """Render a fragment of the dialog."""
        return vary_on_htmx(render(request, template, {"lab": self.lab, **context}, status=status))

    def refused(self, request: HttpRequest, exc: Exception) -> HttpResponse:
        """Render the reason a request cannot be made."""
        return self.fragment(request, "lab/partials/read_failed.html", {"error": str(exc)})


class LabLogsView(_ReadView):
    """The log of the container of a member."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """The dialog (``?node=``), or the state of a request (``?op=``)."""
        if request.GET.get("op"):
            operation = ReadCrud(request.user).request(self.lab.pk, request.GET["op"], "logs")
            return self.result(request, operation)
        node = get_object_or_404(Node, pk=_int(request.GET.get("node")), lab=self.lab)
        context = {"node": node, "line_choices": reads.LINE_CHOICES, "lines": 200}
        return self.fragment(request, "lab/logs_modal.html", context)

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Ask the daemon for the log (``node``, ``lines``)."""
        node = get_object_or_404(Node, pk=_int(request.POST.get("node")), lab=self.lab)
        lines = _int(request.POST.get("lines"), 200)
        try:
            operation = ReadCrud(request.user).logs(self.lab.pk, node.pk, lines)
        except Conflict as exc:
            return self.refused(request, exc)
        return self.result(request, operation)

    def result(self, request: HttpRequest, operation: Operation) -> HttpResponse:
        """Render the state of ``operation``: waiting, the lines, or why it failed.

        The choices of the toolbar (wrap, errors only, live, the search) travel with each
        request so a refresh keeps them. A live refresh waits out of sight (``#logs-poll``) and
        replaces the lines only once they are read, so the dialog never blinks.
        """
        outcome = reads.outcome(operation)
        node = Node.objects.filter(lab=self.lab, name=operation.options.get("node")).first()
        params = request.POST if request.method == "POST" else request.GET
        live = bool(params.get("live"))
        context = {
            "outcome": outcome,
            "node": node,
            "lines": operation.options.get("lines", 200),
            "line_choices": reads.LINE_CHOICES,
            "wrap": bool(params.get("wrap")),
            "errors_only": bool(params.get("errors")),
            "live": live,
            "query": params.get("q", "")[:100],
            "view": reads.log_view(str(outcome.data["text"])) if "text" in outcome.data else None,
        }
        response = self.fragment(request, "lab/partials/logs_result.html", context)
        if live and outcome.state != "pending":
            response["HX-Retarget"] = "#logs-body"
        return response


class LabVolumeView(_ReadView):
    """The files of a volume: folders, then one file at a time."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """The dialog (``?volume=``), or the state of a request (``?op=``)."""
        if request.GET.get("op"):
            operation = ReadCrud(request.user).request(self.lab.pk, request.GET["op"], "volume")
            return self.result(request, operation)
        volume = get_object_or_404(
            NodeVolume.objects.select_related("node"),
            pk=_int(request.GET.get("volume")),
            node__lab=self.lab,
        )
        return self.fragment(request, "lab/volume_modal.html", {"volume": volume})

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Ask the daemon for a folder (``action`` list) or a file (``action`` file)."""
        path = request.POST.get("path", "/")
        file = request.POST.get("action") == "file"
        try:
            operation = ReadCrud(request.user).volume(
                self.lab.pk, request.POST.get("volume"), path, file=file
            )
        except Conflict as exc:
            return self.refused(request, exc)
        return self.result(request, operation)

    def result(self, request: HttpRequest, operation: Operation) -> HttpResponse:
        """Render the state of ``operation``."""
        outcome = reads.outcome(operation)
        volume = (
            NodeVolume.objects.select_related("node")
            .filter(pk=operation.options.get("volume_id"), node__lab=self.lab)
            .first()
        )
        job = operation.jobs.first()
        parent = ""
        data = outcome.data
        if outcome.state == "done" and job is not None:
            path = data.get("path", "/")
            # The folder to go back to: the parent of a listed folder, the folder of a file.
            parent = (path.rsplit("/", 1)[0] or "/") if path != "/" else ""
        context = {
            "outcome": outcome,
            "volume": volume,
            "is_file": job is not None and job.type == "volume.read",
            "path": operation.options.get("path", "/"),
            "parent": parent,
        }
        return self.fragment(request, "lab/partials/volume_result.html", context)


class LabVolumeDownloadView(_ReadView):
    """The file of a finished read, sent once."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Send the bytes (``?op=``), then forget them."""
        name, data = ReadCrud(request.user).take_file(self.lab.pk, request.GET.get("op"))
        response = HttpResponse(data, content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition_header(True, name)
        response["Cache-Control"] = "no-store"
        return response
