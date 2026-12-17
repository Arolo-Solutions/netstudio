"""The CRUD of the port forward rules of a lab, once, for the UI, the REST API and the MCP tools:
add, remove, and discard the pending changes.

``ForwardCrud(user)`` needs write access on the lab. ``data`` is a plain dict (``node`` a name or
an id, ``protocol``, ``node_port``, ``host_port`` null to allocate one, ``description``); the
values are checked by the form of the add dialog. On a deployed lab a change is pending until the
next start or Apply now.
"""

from collections.abc import Mapping

from apps.core.errors import Conflict, Invalid, NotFound, invalid_form
from apps.labs.forms import PortForwardForm
from apps.labs.models import PortForward
from apps.labs.services.access import Access, lab_for, node_of
from apps.labs.services.forwards import (
    ForwardChange,
    ForwardRefused,
    NewForward,
    change_forwards,
    discard_all,
    discard_forward,
    set_forward_web,
)


def _text(value) -> str:
    """Return ``value`` as the text a form field takes (empty for None)."""
    return "" if value is None else str(value)


class ForwardCrud:
    """What ``user`` may change on the port forwards of labs."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def _rule(self, lab, forward_id) -> PortForward:
        """Return the rule ``forward_id`` of ``lab`` (404 otherwise)."""
        try:
            pk = int(forward_id)
        except TypeError, ValueError:
            raise NotFound("No such port forward in this lab.") from None
        rule = PortForward.objects.select_related("node").filter(pk=pk, lab=lab).first()
        if rule is None:
            raise NotFound("No such port forward in this lab.")
        return rule

    def add(self, lab_id, data: Mapping) -> ForwardChange:
        """Add a rule, with the checks of the add dialog. ``change.added[0]`` is the rule,
        ``change.pending`` says it waits for the next start or Apply now."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        node = node_of(lab, data.get("node"))
        form = PortForwardForm(
            {
                "node": str(node.pk),
                "protocol": _text(data.get("protocol")) or PortForward.Protocol.TCP,
                "node_port": _text(data.get("node_port")),
                "host_port": _text(data.get("host_port")),
                "description": _text(data.get("description")),
                "web": _text(data.get("web")),
            },
            lab=lab,
        )
        if not form.is_valid():
            raise invalid_form(form, "The port forward was not saved.")
        cleaned = form.cleaned_data
        new = NewForward(
            node=cleaned["node"],
            node_port=cleaned["node_port"],
            protocol=cleaned["protocol"],
            host_port=cleaned["host_port"],
            description=cleaned["description"].strip(),
            web=cleaned["web"],
        )
        try:
            return change_forwards(lab, adds=[new], user=self.user)
        except ForwardRefused as error:
            field = error.field or "__all__"
            form.add_error(error.field, str(error))
            raise Invalid(
                str(error), details={"fields": {field: [str(error)]}}, form=form
            ) from None

    def set_web(self, lab_id, forward_id, web) -> PortForward:
        """Say whether a rule is a web app of the lab gateway (``none``, ``http``, ``https``),
        at once, in any lab state (issue #4)."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        rule = self._rule(lab, forward_id)
        try:
            return set_forward_web(rule, _text(web), self.user)
        except ForwardRefused as error:
            raise Invalid(str(error), details={"fields": {"web": [str(error)]}}) from None

    def remove(self, lab_id, forward_id) -> tuple[PortForward, bool]:
        """Remove a rule: deleted, or ``pending_remove`` on a deployed lab. Returns the rule and
        whether its removal is pending."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        rule = self._rule(lab, forward_id)
        try:
            change = change_forwards(lab, removes=[rule], user=self.user)
        except ForwardRefused as error:
            raise Conflict(str(error), code="refused") from None
        removed = change.removed[0] if change.removed else rule
        return rule, removed.status == PortForward.Status.PENDING_REMOVE

    def discard(self, lab_id, forward_id) -> tuple[PortForward, str]:
        """Put the pending change of one rule back as it is deployed. Returns the rule
        and the status it had (``pending_add`` or ``pending_remove``)."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        rule = self._rule(lab, forward_id)
        try:
            return rule, discard_forward(rule, self.user)
        except ForwardRefused as error:
            raise Conflict(str(error), code="refused") from None

    def discard_all(self, lab_id) -> int:
        """Discard every pending change of the lab; return how many there were (409 ``refused``
        when there is none)."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        count = discard_all(lab, self.user)
        if not count:
            raise Conflict("There is no pending change to discard.", code="refused")
        return count
