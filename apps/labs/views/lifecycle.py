"""Lab lifecycle actions, live progress and activity of the lab page.

POST actions ``/labs/<id>/stop|pause|resume|force-stop|restart-node`` and
``/labs/<id>/configs/extract`` call the services of ``apps.operations``; the start is
``apps/labs/views/start.py``. The dialogs (stop, destroy, force
stop, restart a node, extract configurations) are the GET of their
action, for HTMX; opened directly, they go to the lab page. A refused action
(``LabActionRefused``) comes back as an error toast; a user without write access gets a 403
(``LabAccessMixin``).

An accepted action fires ``lab-action``: the head of the page (``#lab-live``) and the tab
reload. While an operation runs, the head polls ``/labs/<id>/live`` every 2 s with the id of
the operation it shows; when that operation ends, the answer carries the end notification and
``lab-done``, which reloads the tab.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import BadRequest, Conflict, NotFound
from apps.core.htmx import (
    end_with_event,
    hx_notify,
    hx_trigger,
    is_htmx,
    vary_on_htmx,
)
from apps.core.mixins import LabAccessMixin
from apps.hosts.models import Host
from apps.labs.models import Lab, Node
from apps.labs.services.access import Access
from apps.labs.services.boot_files import restart_config
from apps.labs.services.config_crud import ConfigCrud
from apps.labs.services.instance_crud import InstanceCrud
from apps.labs.services.lifecycle_crud import LabLifecycle
from apps.labs.services.peers import link_peers, restarts_by_default
from apps.labs.views.common import head_context, head_key, lab_url, live_operation, posted
from apps.operations.models import Operation
from apps.operations.services import (
    LabActionRefused,
    active_operation,
)
from apps.operations.services.labs import EXTRACTABLE, MAX_COMMENT, deployed_name
from apps.operations.services.notify import end_message
from apps.operations.views.common import render_operation

#: Columns of the Activity tab table (the expanded row spans them).
ACTIVITY_COLUMNS = 6


def _acted(request: HttpRequest, lab: Lab, message: str, status: str = "success") -> HttpResponse:
    """Answer an action: toast, dialog closed and ``lab-action`` for HTMX, else a redirect."""
    if not is_htmx(request):
        if status == "success":
            messages.success(request, message)
        else:
            messages.error(request, message)
        return redirect(lab_url(lab))
    return end_with_event("lab-action", message, status)


class _LabActionView(LabAccessMixin, View):
    """One lifecycle action of a lab (write access). ``template_name`` is its dialog."""

    access = Access.WRITE
    template_name = ""

    def dialog_context(self) -> dict:
        """Return the context of the dialog."""
        return {"lab": self.lab}

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the dialog for HTMX; opened directly, go to the lab page."""
        if not self.template_name or not is_htmx(request):
            return redirect(lab_url(self.lab))
        return vary_on_htmx(render(request, self.template_name, self.dialog_context()))

    def act(self, request: HttpRequest) -> str:
        """Run the action and return the message of the toast."""
        raise NotImplementedError

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Run the action; a refusal is an error toast, not a failure of the request."""
        try:
            message = self.act(request)
        except (LabActionRefused, Conflict) as exc:
            return _acted(request, self.lab, str(exc), "error")
        return _acted(request, self.lab, message)


class LabStopView(_LabActionView):
    """Stop the lab: Pause or Destroy (default), with the extraction option.

    A paused lab can only be destroyed, without extraction (its nodes are stopped).
    """

    template_name = "lab/stop_modal.html"

    def dialog_context(self) -> dict:
        """Return the number of nodes whose configuration can be extracted."""
        extractable = self.lab.nodes.filter(template__config_extraction=True).count()
        return {"lab": self.lab, "extractable": extractable, "node_count": self.lab.nodes.count()}

    def act(self, request: HttpRequest) -> str:
        """Queue the pause or the destroy chosen in the dialog."""
        mode = "pause" if request.POST.get("mode") == "pause" else "destroy"
        data = posted(request, flags=("extract_configs",)) | {"mode": mode}
        LabLifecycle(request.user).stop(self.lab.pk, data)
        if mode == "pause":
            return f"Pause requested for {self.lab.name}"
        return f"Stop requested for {self.lab.name}"


class LabPauseView(_LabActionView):
    """Pause the lab; the stop dialog posts its Pause choice to ``stop``."""

    def act(self, request: HttpRequest) -> str:
        """Queue the pause."""
        data = posted(request, flags=("extract_configs",)) | {"mode": "pause"}
        LabLifecycle(request.user).stop(self.lab.pk, data)
        return f"Pause requested for {self.lab.name}"


class LabResumeView(_LabActionView):
    """Resume a paused lab, straight from its button."""

    def act(self, request: HttpRequest) -> str:
        """Queue the resume."""
        LabLifecycle(request.user).resume(self.lab.pk)
        return f"Resume requested for {self.lab.name}"


class LabForceStopView(_LabActionView):
    """Force stop: the lab is stopped at once, the host cleaned when it can be."""

    template_name = "lab/force_stop_modal.html"

    def act(self, request: HttpRequest) -> str:
        """Mark the lab stopped and queue the cleanup."""
        LabLifecycle(request.user).force_stop(self.lab.pk)
        return f"{self.lab.name} marked stopped, cleanup scheduled"


class _InstanceActionView(_LabActionView):
    """An action on one stack instance of the lab (``instance`` in the POST)."""

    def instance(self, request: HttpRequest):
        """Return the instance named in the POST, or 404."""
        return get_object_or_404(
            self.lab.stacks.select_related("stack"), pk=_int(request.POST.get("instance"))
        )


class LabProvisionView(_InstanceActionView):
    """Provision a tool now: the ``Provision`` button of the instance panel."""

    def act(self, request: HttpRequest) -> str:
        """Queue the provisioning, or say why not."""
        instance = self.instance(request)
        InstanceCrud(request.user).provision(self.lab.pk, instance.pk)
        return f"Provisioning of {instance.name} requested"


class LabForgetKeptView(_InstanceActionView):
    """Forget the values the steps of a tool kept, without a reset."""

    def act(self, request: HttpRequest) -> str:
        """Forget them, or say why not."""
        instance = self.instance(request)
        names = InstanceCrud(request.user).forget(self.lab.pk, instance.pk)
        if not names:
            return f"{instance.name} keeps no value"
        return f"{instance.name}: {', '.join(names)} forgotten, fetched again at the next Provision"


class LabResetInstanceView(_InstanceActionView):
    """Back to the start state of a tool: empty volumes, kept values forgotten, run again."""

    template_name = "lab/reset_instance_modal.html"

    def dialog_context(self) -> dict:
        """Return the instance the dialog is about (``?instance=``)."""
        instance = get_object_or_404(
            self.lab.stacks.select_related("stack"),
            pk=_int(self.request.GET.get("instance") or self.request.POST.get("instance")),
        )
        return {
            "lab": self.lab,
            "instance": instance,
            "running": self.lab.state != Lab.State.STOPPED,
        }

    def act(self, request: HttpRequest) -> str:
        """Queue the reset, or say why not."""
        instance = self.instance(request)
        operation = InstanceCrud(request.user).reset(self.lab.pk, instance.pk)
        if operation is None:
            return f"{instance.name} starts empty at the next start of {self.lab.name}"
        return f"{instance.name} is being recreated: back to its start state"


class LabProvisionSettingsView(_InstanceActionView):
    """Set the settings the stack declares for the instance (the form of the panel)."""

    def act(self, request: HttpRequest) -> str:
        """Keep the posted values; they apply at the next provisioning."""
        instance = self.instance(request)
        values = {
            key.removeprefix("setting_"): value
            for key, value in request.POST.items()
            if key.startswith("setting_")
        }
        InstanceCrud(request.user).set_settings(self.lab.pk, instance.pk, {"values": values})
        return f"Settings of {instance.name} saved: they apply at the next provisioning"


class LabPacksView(_LabActionView):
    """Choose the packs of the lab (Packs tab): add, remove, move, pin a version. Each
    instance receives the section of its stack. No Git link needed."""

    def act(self, request: HttpRequest) -> str:
        """Apply the change; the tab reloads."""
        try:
            return self.apply(request)
        except NotFound as exc:
            raise LabActionRefused(str(exc)) from exc

    def apply(self, request: HttpRequest) -> str:
        """Run the action of the POST and return the toast."""
        try:
            return (
                InstanceCrud(request.user)
                .pack_action(
                    self.lab.pk,
                    request.POST.get("action", ""),
                    _int(request.POST.get("pack")),
                    instance=request.POST.get("instance", ""),
                    ref=request_ref(request),
                )
                .message
            )
        except BadRequest as exc:
            raise LabActionRefused(str(exc)) from exc


class LabPackVersionView(_LabActionView):
    """The version of a pack of the lab, in a dialog (the Packs tab): its tags and branches (the
    last fetch of its repository), a commit, read them again."""

    template_name = "lab/pack_version_modal.html"

    def dialog_context(self) -> dict:
        """The pack, its current pin and the versions to choose from."""
        from apps.labs.services import lab_packs

        pack_id = self.request.GET.get("pack") or self.request.POST.get("pack")
        link = get_object_or_404(self.lab.pack_links, pack_id=_int(pack_id))
        row = next(r for r in lab_packs.version_rows(self.lab) if r["link"].pk == link.pk)
        return {"lab": self.lab, "row": row}

    def act(self, request: HttpRequest) -> str:
        """Pin the version chosen; a pack taken off meanwhile is an error toast."""
        try:
            return LabPacksView.apply(self, request)
        except NotFound as exc:
            raise LabActionRefused(str(exc)) from exc

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Refresh the list of tags and branches, or read the followed branch again, and show
        the dialog again with the new list; pin the version chosen otherwise."""
        if request.POST.get("action") not in ("refs", "update"):
            return super().post(request, lab_id)
        try:
            message = LabPacksView.apply(self, request)
        except (LabActionRefused, NotFound, Conflict) as exc:
            return _acted(request, self.lab, str(exc), "error")
        if request.POST.get("action") == "update" or not is_htmx(request):
            return _acted(request, self.lab, message)
        return vary_on_htmx(render(request, self.template_name, self.dialog_context()))


def request_ref(request: HttpRequest) -> str:
    """The version typed or chosen in the POST: a typed commit (``ref_typed``) wins over the
    list (``ref``), as in the studio panel."""
    return (request.POST.get("ref_typed") or request.POST.get("ref") or "").strip()


class LabRefreshView(_LabActionView):
    """Refresh the state: the daemon of the host sends its inventory now.

    The inventory drives the drift check of the lab; an offline host answers
    when its daemon is back. The ``lab_refresh`` operation shows on the lab Activity tab and
    blocks no other action.
    """

    def act(self, request: HttpRequest) -> str:
        """Queue the ``lab_refresh`` operation: a host report followed by the inventory."""
        LabLifecycle(request.user).refresh(self.lab.pk)
        host = Host.objects.get(pk=self.lab.host_id)
        if host.status != Host.Status.ONLINE:
            status = host.get_status_display().lower()
            return f"{host.name} is {status}: {self.lab.name} is refreshed when its daemon is back"
        # The answer comes back as the host inventory: the head redraws when the state changes.
        return (
            f"State refresh requested for {self.lab.name}: the page shows any change"
            " within a few seconds"
        )


class LabRestartNodeView(_LabActionView):
    """Restart one node of a running or degraded lab."""

    template_name = "lab/restart_modal.html"

    def dialog_context(self, error: str = "") -> dict:
        """Return the nodes to choose from; ``?node=<id>`` (the map) chooses one first."""
        nodes = list(self.lab.nodes.select_related("template", "startup_version").order_by("name"))
        selected = _int(self.request.GET.get("node") or self.request.POST.get("node"))
        chosen = next((node for node in nodes if node.pk == selected), nodes[0] if nodes else None)
        # What the restart does with the startup configuration.
        config = None
        if chosen is not None and not chosen.is_app:
            config = restart_config(chosen, deployed_name(self.lab))
        host = Host.objects.get(pk=self.lab.host_id)
        # Said up front, as the start dialog does; the stored node states are then not shown,
        # they may no longer be true.
        blocker = ""
        if host.status != Host.Status.ONLINE:
            status = host.get_status_display().lower()
            blocker = (
                f"Host {host.name} is {status}: nodes restart once its daemon is online again."
            )
        # A node whose container exited lost its links with its netns: the daemon recreates
        # them, on the node and its peers, as it starts the node.
        # A node stopped from NetStudio has its links parked, not gone.
        exited = (
            chosen is not None
            and chosen.runtime_state == Node.RuntimeState.EXITED
            and not chosen.is_held_stopped
        )
        # Its running peers get a new interface: those that do not forward over it until
        # they restart (cEOS) are checked to restart after it.
        peers = []
        if exited and not blocker:
            peers = [(peer, restarts_by_default(peer)) for peer in link_peers(chosen)]
        return {
            "lab": self.lab,
            "nodes": nodes,
            "error": error,
            "selected": chosen.pk if chosen is not None else None,
            "restart_config": config,
            "blocker": blocker,
            "exited": chosen if exited and not blocker else None,
            "peers": peers,
        }

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Restart the chosen node; an unknown node comes back in the dialog (422)."""
        node = Node.objects.filter(lab=self.lab, pk=_int(request.POST.get("node"))).first()
        if node is None:
            if not is_htmx(request):
                messages.error(request, "Choose a node of the lab.")
                return redirect(lab_url(self.lab))
            context = self.dialog_context("Choose a node of the lab.")
            return vary_on_htmx(render(request, self.template_name, context, status=422))
        peers = request.POST.getlist("restart_peers")
        try:
            LabLifecycle(request.user).restart_node(self.lab.pk, node.pk, {"restart_peers": peers})
        except Conflict as exc:
            return _acted(request, self.lab, str(exc), "error")
        return _acted(request, self.lab, f"Restart requested for {node.name}")


class _OneNodeView(_LabActionView):
    """Stop or Start one node: a dialog to choose it among the nodes it applies to.

    ``?node=<id>`` (the map, the Nodes tab) chooses one first. ``eligible`` says which nodes the
    action applies to; the service refuses the others with the reason.
    """

    verb = ""

    def eligible(self, node: Node) -> bool:
        """True when the action applies to ``node``."""
        raise NotImplementedError

    def dialog_context(self, error: str = "") -> dict:
        """Return the nodes to choose from, the chosen one and why nothing can be done now."""
        all_nodes = self.lab.nodes.select_related("template", "startup_version").order_by("name")
        nodes = [node for node in all_nodes if self.eligible(node)]
        selected = _int(self.request.GET.get("node") or self.request.POST.get("node"))
        chosen = next((node for node in nodes if node.pk == selected), nodes[0] if nodes else None)
        host = Host.objects.get(pk=self.lab.host_id)
        blocker = ""
        if host.status != Host.Status.ONLINE:
            status = host.get_status_display().lower()
            blocker = (
                f"Host {host.name} is {status}: nodes {self.verb} once its daemon is online again."
            )
        elif not nodes:
            blocker = self.no_node
        return {
            "lab": self.lab,
            "nodes": nodes,
            "error": error,
            "chosen": chosen,
            "blocker": blocker,
        }

    def act_on(self, node: Node, request: HttpRequest) -> str:
        """Queue the action on ``node`` and return the message of the toast."""
        raise NotImplementedError

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Act on the chosen node; an unknown node comes back in the dialog (422)."""
        node = (
            Node.objects.select_related("template")
            .filter(lab=self.lab, pk=_int(request.POST.get("node")))
            .first()
        )
        if node is None:
            if not is_htmx(request):
                messages.error(request, "Choose a node of the lab.")
                return redirect(lab_url(self.lab))
            context = self.dialog_context("Choose a node of the lab.")
            return vary_on_htmx(render(request, self.template_name, context, status=422))
        try:
            message = self.act_on(node, request)
        except (LabActionRefused, Conflict) as exc:
            return _acted(request, self.lab, str(exc), "error")
        return _acted(request, self.lab, message)


class LabStopNodeView(_OneNodeView):
    """Stop one running node, with "Save its configuration before stopping"."""

    template_name = "lab/stop_node_modal.html"
    verb = "stop"
    no_node = "No node runs: nothing to stop."

    def eligible(self, node: Node) -> bool:
        """A running node stops."""
        return node.runtime_state == Node.RuntimeState.RUNNING

    def act_on(self, node: Node, request: HttpRequest) -> str:
        """Queue the stop, after the extraction when it is checked."""
        extract = request.POST.get("extract_configs") == "on"
        LabLifecycle(request.user).stop_node(self.lab.pk, node.pk, {"extract_configs": extract})
        return f"Stop requested for {node.name}"


class LabStartNodeView(_OneNodeView):
    """Start one node stopped from NetStudio."""

    template_name = "lab/start_node_modal.html"
    verb = "start"
    no_node = "No node was stopped from NetStudio: a node that stopped on its own is restarted."

    def eligible(self, node: Node) -> bool:
        """A node stopped from NetStudio starts."""
        return node.is_held_stopped

    def dialog_context(self, error: str = "") -> dict:
        """Add what the start does with the startup configuration."""
        context = super().dialog_context(error)
        chosen = context["chosen"]
        context["restart_config"] = (
            restart_config(chosen, deployed_name(self.lab))
            if chosen is not None and not chosen.is_app
            else None
        )
        return context

    def act_on(self, node: Node, request: HttpRequest) -> str:
        """Queue the start."""
        LabLifecycle(request.user).start_node(self.lab.pk, node.pk)
        return f"Start requested for {node.name}"


class LabExtractView(_LabActionView):
    """Extract configurations now, without stopping (``#m-extract``).

    The dialog ("Extract all configurations") takes an optional comment and names the nodes
    that are not running, which fail. A POST with ``node`` extracts that node only (Extract
    now of the Configurations tab, node table and map panel), without a dialog.
    """

    template_name = "lab/extract_modal.html"

    def dialog_context(self) -> dict:
        """Return the nodes that extract, those not running, and why nothing can run now."""
        nodes = list(self.lab.nodes.filter(template__config_extraction=True).order_by("name"))
        selected = _int(self.request.GET.get("node"))
        node = next((item for item in nodes if item.pk == selected), None)
        if node is not None:
            nodes = [node]
        down = [item.name for item in nodes if item.runtime_state not in ("running", "unknown")]
        host = Host.objects.get(pk=self.lab.host_id)
        blocker = ""
        if self.lab.state not in EXTRACTABLE:
            state = self.lab.get_state_display().lower()
            blocker = f"{self.lab.name} is {state}: only a running lab extracts."
        elif host.status != Host.Status.ONLINE:
            status = host.get_status_display().lower()
            blocker = f"Host {host.name} is {status}: extract once its daemon is online again."
        elif active_operation(self.lab) is not None:
            blocker = "An operation is in progress on this lab: wait for it to end."
        elif not nodes:
            blocker = "No router or firewall of this lab extracts its configuration."
        return {
            "lab": self.lab,
            "node": node,
            "nodes": nodes,
            "down": down,
            "blocker": blocker,
            "max_comment": MAX_COMMENT,
        }

    def act(self, request: HttpRequest) -> str:
        """Queue the extraction of the chosen node, or of every node that extracts."""
        data = {"node": request.POST.get("node"), "comment": request.POST.get("comment", "")}
        try:
            operation, node = ConfigCrud(request.user).extract(self.lab.pk, data)
        except NotFound:
            raise LabActionRefused("Choose a node of the lab.") from None
        if node is not None:
            return f"Extraction started for {node.name}"
        count = len(operation.options.get("nodes") or [])
        return f"Extraction started for {count} node{'s' if count != 1 else ''}"


def _int(value: str | None) -> int | None:
    """Return ``value`` as an int, or None."""
    return int(value) if value and value.isdigit() else None


class LabLiveView(LabAccessMixin, View):
    """The head of the lab page (state, actions, progress panel), polled while it runs.

    Between operations the page asks every 15 s with ``?seen=<head key>``: the answer is a
    204 (nothing to swap) until the state or the operation changes, for instance a start
    from another tab, then the new head, which follows that operation.
    """

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the head for HTMX; ``?watch=`` names the operation the page was showing."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab))
        seen = request.GET.get("seen")
        if seen is not None and seen == head_key(self.lab, live_operation(self.lab)):
            # Nothing changed since the head was drawn: htmx keeps it (no swap on 204).
            return vary_on_htmx(HttpResponse(status=204))
        context = head_context(request, self.lab, self.lab_access)
        context["oob_counts"] = True
        response = vary_on_htmx(render(request, "lab/partials/live.html", context))
        watched = _int(request.GET.get("watch"))
        if watched is not None:
            operation = Operation.objects.filter(pk=watched, lab=self.lab).first()
            if operation is not None and not operation.is_active:
                message, status = end_message(operation)
                hx_notify(response, message, status, sticky=True)
                hx_trigger(response, "lab-done", header="HX-Trigger-After-Settle")
        return response


class LabOperationView(LabAccessMixin, View):
    """The expanded row of one operation of the Activity tab: its full log (read access)."""

    def get(self, request: HttpRequest, lab_id: int, operation_id: int) -> HttpResponse:
        """Render the row for HTMX; opened directly, go to the Activity tab."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "activity"))
        operation = get_object_or_404(Operation, pk=operation_id, lab=self.lab)
        url = reverse("labs:operation", args=[self.lab.pk, operation.pk])
        return render_operation(request, operation, url, ACTIVITY_COLUMNS)
