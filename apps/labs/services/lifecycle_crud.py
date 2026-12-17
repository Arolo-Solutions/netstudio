"""The lifecycle commands of a lab, once, for the UI, the REST API and the MCP tools.

``LabLifecycle(user)`` checks write access on the lab and queues the operation of
``apps.operations.services``: start, stop (destroy or pause), resume, force stop,
refresh, apply now (redeploy). Each returns the ``Operation``; the
client follows it (the UI polls the head of the lab page, the API has ``GET /operations/<id>``
and ``wait_operation``).

A refusal of the services (``LabActionRefused``: a state that does not allow it, a host that is
offline...) is a ``Conflict`` with the code ``refused``; a ``PermissionDenied`` is a ``Forbidden``.
Commands on one node (restart, stop, start) are here too, and on several nodes at once (the
selection of the Nodes tab: start, stop, restart, extract, run a command), each checked once here
for the page, the REST API and the MCP tools; the extraction of one node or of every node is
``ConfigCrud.extract``.
"""

from collections.abc import Callable, Iterable, Mapping

from django.core.exceptions import PermissionDenied

from apps.core.args import bool_arg, list_arg, text_arg
from apps.core.errors import BadRequest, Conflict, Forbidden, NotFound
from apps.labs.models import Lab, Node, NodeVolume
from apps.labs.services.access import Access, lab_for, node_of
from apps.labs.services.peers import link_peers
from apps.operations.models import Operation
from apps.operations.services import (
    LabActionRefused,
    cancel_after_extraction,
    clear_volume,
    extract_configs,
    force_stop_lab,
    go_on_without_configs,
    pause_lab,
    redeploy_lab,
    refresh_lab,
    restart_node,
    resume_lab,
    start_lab,
    start_node,
    stop_lab,
    stop_node,
)
from apps.operations.services.labs import MAX_COMMENT, restart_nodes, start_nodes, stop_nodes

STOP_MODES = ("destroy", "pause")
#: The actions on several nodes at once (``LabLifecycle.nodes_action``).
NODES_ACTIONS = ("start", "stop", "restart", "extract", "run")


def run(call: Callable[[], Operation]) -> Operation:
    """Run a lifecycle service; a refusal is a ``Conflict``, a permission error a ``Forbidden``."""
    try:
        return call()
    except LabActionRefused as error:
        raise Conflict(str(error), code="refused") from None
    except PermissionDenied as error:
        raise Forbidden(str(error) or "Not allowed.") from None


class LabLifecycle:
    """What ``user`` may start, stop and apply on labs (write access)."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def _lab(self, lab_id) -> Lab:
        """Return the lab, the user having write access."""
        return lab_for(self.user, lab_id, Access.WRITE)

    def start(self, lab_id, data: Mapping | None = None, *, anyway: bool = False) -> Operation:
        """Start a lab. ``update_images``: the references whose new version to pull
        first; missing or null follows the lab setting "Update images at start".
        ``anyway``: the start dialog asked to go over a limit of the edition."""
        lab = self._lab(lab_id)
        updates: Iterable[str] | None = list_arg(data or {}, "update_images")
        if updates is not None and not all(isinstance(item, str) for item in updates):
            raise BadRequest("update_images must be a list of image references.")
        return run(lambda: start_lab(lab, self.user, update_images=updates, anyway=anyway))

    def stop(self, lab_id, data: Mapping | None = None) -> Operation:
        """Stop a lab: ``mode`` ``destroy`` (default) or ``pause``, ``extract_configs``
        to save the configurations first. A paused lab is destroyed without extraction."""
        data = data or {}
        lab = self._lab(lab_id)
        mode = text_arg(data, "mode", "destroy")
        if mode not in STOP_MODES:
            raise BadRequest("mode must be destroy or pause.")
        extract = bool_arg(data, "extract_configs") and lab.state != Lab.State.PAUSED
        if mode == "pause":
            return run(lambda: pause_lab(lab, self.user, extract_configs=extract))
        return run(lambda: stop_lab(lab, self.user, extract_configs=extract))

    def resume(self, lab_id) -> Operation:
        """Resume a paused lab."""
        lab = self._lab(lab_id)
        return run(lambda: resume_lab(lab, self.user))

    def force_stop(self, lab_id) -> Operation:
        """Mark the lab stopped at once and queue the cleanup of the host."""
        lab = self._lab(lab_id)
        return run(lambda: force_stop_lab(lab, self.user))

    def refresh(self, lab_id) -> Operation:
        """Ask the daemon of the host for its inventory now."""
        lab = self._lab(lab_id)
        return run(lambda: refresh_lab(lab, self.user))

    def apply(self, lab_id, data: Mapping | None = None) -> Operation:
        """Apply the pending port forward changes now: the lab is redeployed;
        ``extract_configs`` (default true) saves the configurations first."""
        lab = self._lab(lab_id)
        extract = bool_arg(data or {}, "extract_configs", True)
        return run(lambda: redeploy_lab(lab, self.user, extract_configs=extract))

    def continue_without_configs(self, lab_id) -> Operation:
        """Answer an Apply now, a stop or a pause that waits after a failed extraction: go on
        without the configurations that could not be saved."""
        lab = self._lab(lab_id)
        return run(lambda: go_on_without_configs(lab, self.user))

    def cancel_after_extraction(self, lab_id) -> Operation:
        """Answer an Apply now, a stop or a pause that waits after a failed extraction: cancel
        it, nothing is stopped and the lab keeps running."""
        lab = self._lab(lab_id)
        return run(lambda: cancel_after_extraction(lab, self.user))

    def clear_volume(self, lab_id, volume_id) -> Operation:
        """Delete the data of one volume of an app of a stopped or draft lab: it starts empty
        at the next start. Returns the operation."""
        lab = self._lab(lab_id)
        try:
            pk = int(volume_id)
        except TypeError, ValueError:
            raise NotFound("No volume matches the given id.") from None
        volume = NodeVolume.objects.select_related("node").filter(pk=pk, lab=lab).first()
        if volume is None:
            raise NotFound("No volume matches the given id.")
        return run(lambda: clear_volume(volume, self.user))

    # Commands on one node.

    def restart_node(self, lab_id, node_ref, data: Mapping | None = None) -> Operation:
        """Restart one node of a running or degraded lab. ``restart_peers``: the names or ids of
        the nodes linked to it that restart with it (a node whose container exited gets its links
        back, and its running peers get a new interface)."""
        lab = self._lab(lab_id)
        node = node_of(lab, node_ref)
        wanted = {str(item) for item in list_arg(data or {}, "restart_peers") or []}
        peers = [peer for peer in link_peers(node) if {str(peer.pk), peer.name} & wanted]
        return run(lambda: restart_node(lab, node, self.user, peers))

    def stop_node(self, lab_id, node_ref, data: Mapping | None = None) -> Operation:
        """Stop one running node; ``extract_configs`` saves its configuration first."""
        lab = self._lab(lab_id)
        node = node_of(lab, node_ref)
        extract = bool_arg(data or {}, "extract_configs")
        return run(lambda: stop_node(lab, node, self.user, extract_configs=extract))

    # Commands on several nodes: the selection of the Nodes tab.

    @staticmethod
    def _nodes(lab: Lab, data: Mapping) -> list[Node]:
        """Return the nodes ``nodes`` of ``data`` names (names or ids, at least one)."""
        refs = list_arg(data, "nodes")
        if not refs or not all(
            isinstance(ref, str | int) and not isinstance(ref, bool) for ref in refs
        ):
            raise BadRequest("Select at least one node: nodes is a list of node names or ids.")
        return [node_of(lab, ref) for ref in refs]

    def nodes_action(self, lab_id, action: str, data: Mapping) -> Operation:
        """Run ``action`` (``NODES_ACTIONS``) on the nodes ``nodes`` of a running lab, as one
        operation: ``start`` (nodes stopped from NetStudio), ``stop`` (``extract_configs`` saves
        their configurations first), ``restart`` (one after the other; the linked peers of an
        exited node restart with it from the action on that node only), ``extract`` (those whose
        template extracts, ``comment`` on the versions) or ``run`` (``exec_nodes``)."""
        match action:
            case "start":
                lab = self._lab(lab_id)
                nodes = self._nodes(lab, data)
                return run(lambda: start_nodes(lab, nodes, self.user))
            case "stop":
                lab = self._lab(lab_id)
                nodes = self._nodes(lab, data)
                extract = bool_arg(data, "extract_configs")
                return run(lambda: stop_nodes(lab, nodes, self.user, extract_configs=extract))
            case "restart":
                lab = self._lab(lab_id)
                nodes = self._nodes(lab, data)
                return run(lambda: restart_nodes(lab, nodes, self.user))
            case "extract":
                lab = self._lab(lab_id)
                nodes = self._nodes(lab, data)
                comment = text_arg(data, "comment", limit=MAX_COMMENT)
                return run(lambda: extract_configs(lab, self.user, nodes=nodes, comment=comment))
            case "run":
                return self.exec_nodes(lab_id, data)
        raise BadRequest(f"action must be one of {', '.join(NODES_ACTIONS)}.")

    def exec_nodes(self, lab_id, data: Mapping) -> Operation:
        """Run commands on nodes of a running lab (the Run command of the Nodes tab, review
        2026-11-09): ``nodes`` (names or ids), ``commands`` (a list, or one text, one command per
        line), ``timeout`` (30, 60, 120 or 300 s). Routers in their CLI over SSH with the node
        login, apps in a shell of their container; secrets of the lab masked in the outputs."""
        from apps.operations.services.node_exec import DEFAULT_TIMEOUT, TIMEOUT_CHOICES, run_command

        lab = self._lab(lab_id)
        nodes = self._nodes(lab, data)
        commands = data.get("commands")
        if isinstance(commands, list) and all(isinstance(c, str) for c in commands):
            text = "\n".join(commands)
        elif isinstance(commands, str):
            text = commands
        else:
            raise BadRequest("commands must be a list of commands or a text.")
        timeout = data.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(timeout, bool) or timeout not in TIMEOUT_CHOICES:
            choices = ", ".join(map(str, TIMEOUT_CHOICES))
            raise BadRequest(f"timeout must be one of {choices} seconds.")
        return run(lambda: run_command(lab, nodes, self.user, text, timeout))

    def start_node(self, lab_id, node_ref) -> Operation:
        """Start one node that was stopped from NetStudio."""
        lab = self._lab(lab_id)
        node = node_of(lab, node_ref)
        return run(lambda: start_node(lab, node, self.user))
