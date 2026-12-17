"""The login of a node and of a stack instance, once, for the Nodes tab, the REST API and the
MCP tools: write access on the lab, in any lab state.

``LoginCrud(user)`` finds the node or the instance in the lab, checks the values with the form
of the login dialog (``NodeLoginForm``) and the rules of ``node_login.check_values``, and saves
them with ``set_node_login`` or ``set_stack_login``. A refusal is an ``Invalid`` carrying the
bound form, so the dialog shows it on its field. An empty username goes back to the login of
the template (a node) or of the stack (an instance). No answer holds the password.
"""

from collections.abc import Mapping

from apps.core.args import text_arg
from apps.core.errors import NotFound, invalid_form
from apps.labs.forms import NodeLoginForm
from apps.labs.services.access import Access, lab_for, node_of
from apps.labs.services.instance_crud import InstanceCrud
from apps.labs.services.node_login import LoginChange, LoginRefused, set_node_login
from apps.labs.services.stack_login import StackLoginChange, set_stack_login


class LoginCrud:
    """What ``user`` may change on the logins of the nodes and instances of labs."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    @staticmethod
    def _form(data: Mapping) -> NodeLoginForm:
        """Return the login form of ``data`` (``username``, ``password``), checked."""
        form = NodeLoginForm(
            {"username": text_arg(data, "username"), "password": text_arg(data, "password")}
        )
        if not form.is_valid():
            raise invalid_form(form, "The login was not saved.")
        return form

    def node(self, lab_id, node_ref):
        """Return the node ``node_ref`` of the lab (write access); 404 for an app."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        node = node_of(lab, node_ref)
        if node.template.is_app:
            raise NotFound("An app has no login.")
        return node

    def instance(self, lab_id, ref):
        """Return the stack instance ``ref`` (name or id) of the lab (write access)."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        return InstanceCrud(self.user)._instance(lab, ref)

    def set_node(self, lab_id, node_ref, data: Mapping) -> LoginChange:
        """Save the login of a node: ``username`` and ``password``."""
        node = self.node(lab_id, node_ref)
        form = self._form(data)
        try:
            return set_node_login(
                node, form.cleaned_data["username"], form.cleaned_data["password"], self.user
            )
        except LoginRefused as error:
            form.add_error(error.field, str(error))
            raise invalid_form(form, "The login was not saved.") from None

    def set_instance(self, lab_id, ref, data: Mapping) -> StackLoginChange:
        """Save the login of a stack instance: ``username`` and ``password``."""
        instance = self.instance(lab_id, ref)
        form = self._form(data)
        try:
            return set_stack_login(
                instance, form.cleaned_data["username"], form.cleaned_data["password"], self.user
            )
        except LoginRefused as error:
            form.add_error(error.field, str(error))
            raise invalid_form(form, "The login was not saved.") from None
