"""The reads of the instance panel, once, for the UI, the REST API and the MCP tools: a
container log, the folders and files of a volume.

``ReadCrud(user)`` needs write access on the lab (a log or a file may hold what a reader must not
see). A request asks the daemon, so it is an ``Operation`` that holds nothing (``apps.operations.
services.reads``); ``result`` gives where it stands (``pending``, ``done`` or ``failed``) and its
data, and a file is taken once with ``take_file``. A refusal (``ReadRefused``: a lab that does not
run, a host that is offline, a path outside a volume) is a ``Conflict`` ``refused``.
"""

from collections.abc import Callable
from typing import Any

from django.core.exceptions import PermissionDenied

from apps.core.errors import Conflict, Forbidden, NotFound
from apps.labs.models import Node, NodeVolume
from apps.labs.services.access import Access, lab_for, node_of
from apps.operations.models import Operation
from apps.operations.services import reads

KINDS = {
    "logs": (Operation.Kind.CONTAINER_LOGS,),
    "volume": (Operation.Kind.VOLUME_BROWSE,),
}


def refusals(call: Callable[[], Any]) -> Any:
    """Run ``call`` and turn the refusals of the read services into ``DomainError``."""
    try:
        return call()
    except reads.ReadRefused as error:
        raise Conflict(str(error), code="refused") from None
    except PermissionDenied as error:
        raise Forbidden(str(error) or "Not allowed.") from None


class ReadCrud:
    """What ``user`` may read from the containers and volumes of labs."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def logs(self, lab_id, node_ref, lines: int = 200) -> Operation:
        """Ask the daemon for the last ``lines`` (among ``reads.LINE_CHOICES``) of the log of the
        container of a node. Returns the request."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        node: Node = node_of(lab, node_ref)
        return refusals(lambda: reads.request_logs(lab, node, self.user, lines))

    def volume(self, lab_id, volume_id, path: str = "/", *, file: bool = False) -> Operation:
        """Ask the daemon for the entries of the folder ``path`` of a volume, or for the file
        ``path`` (``file``, 1 MB at most). Returns the request."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        ask = reads.request_file if file else reads.request_listing
        try:
            volume_pk = int(volume_id)
        except TypeError, ValueError:
            raise NotFound("No volume matches the given id.") from None
        return refusals(lambda: ask(lab, volume_pk, path, self.user))

    def request(self, lab_id, operation_id, kind: str) -> Operation:
        """Return the read request ``operation_id`` of this user on this lab (404 otherwise);
        ``kind`` is ``logs`` or ``volume``."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        try:
            pk = int(operation_id)
        except TypeError, ValueError:
            raise NotFound("No such request.") from None
        operation = reads.request_of(lab, self.user, pk, KINDS[kind])
        if operation is None:
            raise NotFound("No such request.")
        return operation

    def result(self, lab_id, operation_id, kind: str) -> reads.Outcome:
        """Return where a read request stands and, when it is over, its data (a log without its
        terminal escape sequences)."""
        outcome = reads.outcome(self.request(lab_id, operation_id, kind))
        data = dict(outcome.data)
        if "text" in data:
            data["text"] = reads.strip_ansi(str(data["text"]))
        outcome.data = data
        return outcome

    def take_file(self, lab_id, operation_id) -> tuple[str, bytes]:
        """Return the name and bytes of a finished file read, once (404 when it is not over, was
        taken or is too old: ask again)."""
        operation = self.request(lab_id, operation_id, "volume")
        taken = reads.take_file(operation)
        if taken is None:
            raise NotFound("The file is not available any more: ask for it again.")
        return taken

    def volume_of(self, lab_id, volume_id) -> NodeVolume:
        """Return a volume of the lab (write access), 404 otherwise."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        volume = (
            NodeVolume.objects.select_related("node").filter(pk=volume_id, node__lab=lab).first()
        )
        if volume is None:
            raise NotFound("No volume matches the given id.")
        return volume
