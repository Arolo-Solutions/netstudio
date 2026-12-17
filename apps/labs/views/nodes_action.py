"""Actions on the nodes selected in the Nodes tab.

The bar over the table opens one dialog per action with the selected nodes (``node`` repeated):
Start, Stop, Restart, Extract configuration and Run command. The dialog lists the nodes the
action applies to and, apart, those it leaves out and why (a Stop leaves out a node that does
not run). Its form posts only the first ones to ``LabLifecycle.nodes_action``, the service the
REST API and the MCP tools call too: one check of the values (a bad time limit is a form error),
and the operations services refuse anything else.

Start, Stop, Restart and Extract end like the actions on one node: a toast, the dialog closed
and ``lab-action`` (the tab and the head redraw). Run command keeps its dialog open on the
outputs: it asks for the result of its job until the daemon answered (``LabNodesRunView``).
"""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views import View

from apps.core.errors import DomainError
from apps.core.htmx import vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.hosts.models import Host
from apps.labs.models import Lab, Node
from apps.labs.services.access import Access
from apps.labs.services.lifecycle_crud import LabLifecycle
from apps.labs.views.lifecycle import _acted, _LabActionView
from apps.operations.models import Job, Operation
from apps.operations.services import node_exec
from apps.operations.services.labs import (
    MAX_COMMENT,
    RESTARTABLE,
    active_operation,
    is_automatic,
)
from apps.operations.services.reads import outcome as job_outcome

#: The actions of the bar: title of the dialog, button, and the icon of both.
ACTIONS = {
    "start": ("Start nodes", "Start", "play"),
    "stop": ("Stop nodes", "Stop", "stop"),
    "restart": ("Restart nodes", "Restart", "refresh"),
    "extract": ("Extract configurations", "Extract", "down"),
    "run": ("Run command", "Run", "terminal"),
}


def _why_not(action: str, lab: Lab, node: Node) -> str:
    """Return why ``action`` leaves ``node`` out, or ``""`` when it applies to it."""
    state = node.get_runtime_state_display().lower()
    if action == "start":
        return "" if node.is_held_stopped else f"{state}, not stopped from NetStudio"
    if action == "stop":
        return "" if node.runtime_state == Node.RuntimeState.RUNNING else f"{state}"
    if action == "restart":
        return "stopped from NetStudio: use Start" if node.is_held_stopped else ""
    if action == "extract":
        if node.is_app:
            return "an app has no configuration"
        if not node.template.config_extraction:
            return f"no extraction for kind {node.template.kind}"
        return "" if node.runtime_state == Node.RuntimeState.RUNNING else f"{state}"
    if action == "run":
        reason = node_exec.run_blocker(lab, node)
        return reason.removeprefix(f"{node.name} ").rstrip(".") if reason else ""
    return "unknown action"


class LabNodesActionView(_LabActionView):
    """The dialog of one action of the bar, and its post."""

    access = Access.WRITE
    template_name = "lab/nodes_action_modal.html"

    def action(self) -> str:
        value = self.request.GET.get("action") or self.request.POST.get("action") or ""
        return value if value in ACTIONS else "restart"

    def selected(self) -> list[Node]:
        data = self.request.POST if self.request.method == "POST" else self.request.GET
        ids = [int(value) for value in data.getlist("node") if value.isdigit()]
        return list(self.lab.nodes.select_related("template").filter(pk__in=ids).order_by("name"))

    def blocker(self) -> str:
        """Why nothing of the bar can run now on the lab, or ``""``."""
        host = Host.objects.get(pk=self.lab.host_id)
        if self.lab.state not in RESTARTABLE:
            state = self.lab.get_state_display().lower()
            return f"{self.lab.name} is {state}: the nodes act only while the lab runs."
        if host.status != Host.Status.ONLINE:
            return f"Host {host.name} is {host.get_status_display().lower()}."
        current = active_operation(self.lab)
        # Start, Stop and Restart cancel an automatic run after a start; the others wait for it.
        if current is not None and not (
            self.action() in ("start", "stop", "restart") and is_automatic(current)
        ):
            return "An operation is in progress on this lab: wait for it to end."
        return ""

    def dialog_context(self, error: str = "") -> dict:
        action = self.action()
        title, verb, icon = ACTIONS[action]
        applies, skipped = [], []
        for node in self.selected():
            reason = _why_not(action, self.lab, node)
            if reason:
                skipped.append((node, reason))
            else:
                applies.append(node)
        return {
            "lab": self.lab,
            "action": action,
            "title": title,
            "verb": verb,
            "icon": icon,
            "tone": "amber" if action == "stop" else "",
            "applies": applies,
            "skipped": skipped,
            "blocker": self.blocker(),
            "error": error,
            "extracting": any(node.template.config_extraction for node in applies),
            "max_comment": MAX_COMMENT,
            "timeouts": node_exec.TIMEOUT_CHOICES,
            "timeout": node_exec.DEFAULT_TIMEOUT,
            "max_commands": node_exec.MAX_COMMANDS,
        }

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        action = self.action()
        nodes = self.selected()
        try:
            operation = LabLifecycle(request.user).nodes_action(
                self.lab.pk, action, self.values(nodes)
            )
        except DomainError as exc:
            if action == "run":
                context = {
                    **self.dialog_context(exc.message),
                    "commands": request.POST.get("commands", ""),
                }
                return vary_on_htmx(render(request, self.template_name, context, status=422))
            return _acted(request, self.lab, exc.message, "error")
        if action == "run":
            return self.running(request, operation)
        names = ", ".join(node.name for node in nodes)
        return _acted(request, self.lab, f"{ACTIONS[action][1]} requested for {names}")

    def values(self, nodes: list[Node]) -> dict:
        """The form as the data of ``nodes_action``: a time limit that is not a number is
        passed as typed, for the service to refuse it."""
        post = self.request.POST
        timeout = post.get("timeout", "")
        return {
            "nodes": [node.pk for node in nodes],
            "extract_configs": post.get("extract_configs") == "on",
            "comment": post.get("comment", ""),
            "commands": post.get("commands", ""),
            "timeout": int(timeout) if timeout.isdigit() else timeout,
        }

    def running(self, request: HttpRequest, operation: Operation) -> HttpResponse:
        """The dialog on the outputs of a Run command; ``lab-action`` shows it in the head."""
        response = render_run(request, self.lab, operation)
        response["HX-Trigger"] = "lab-action"
        return response


def render_run(request: HttpRequest, lab: Lab, operation: Operation) -> HttpResponse:
    """The dialog of a Run command: waiting, or the answer of each node."""
    job = operation.jobs.filter(type=Job.Type.NODE_EXEC).first()
    state = job_outcome(operation).state if job is not None else "failed"
    context = {
        "lab": lab,
        "operation": operation,
        "state": state,
        "error": (job.error if job is not None else "") or "The command could not run.",
        "answers": node_exec.outputs(job) if job is not None and state == "done" else [],
        "commands": operation.options.get("commands") or [],
    }
    return vary_on_htmx(render(request, "lab/nodes_run_modal.html", context))


class LabNodesRunView(LabAccessMixin, View):
    """The outputs of a Run command of the user, asked again until the daemon answered."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int, operation_id: int) -> HttpResponse:
        operation = Operation.objects.filter(
            pk=operation_id, lab=self.lab, user=request.user, kind=Operation.Kind.NODE_EXEC
        ).first()
        if operation is None:
            return HttpResponse(status=404)
        return render_run(request, self.lab, operation)
