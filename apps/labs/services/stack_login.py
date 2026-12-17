"""The login of a stack instance, changed from the Nodes tab in any lab state.

The login of a stack (``Stack.login``) is the default login of its tool, shown to the users of a
lab. Once a user changes the password in the tool, the lab shows the login of the instance
instead (``LabStack.login_username`` and its password). It is shown only: nothing signs in with
it and the tool is not changed. An empty username goes back to the login of the stack. The
change is logged as a finished ``topology_save`` operation, without the password.
"""

import logging
from dataclasses import dataclass

from django.db import transaction

from apps.labs.models import LabStack
from apps.labs.services.node_login import check_values, record_login

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StackLoginChange:
    """What ``set_stack_login`` did: ``changed`` is False when the login was already that one."""

    instance: LabStack
    changed: bool


def set_stack_login(instance: LabStack, username: str, password: str, user) -> StackLoginChange:
    """Store ``username`` / ``password`` as the login of ``instance``, in any lab state.

    Raises ``LoginRefused`` (nothing written).
    """
    username, password = check_values(username, password)
    with transaction.atomic():
        instance = (
            LabStack.objects.select_for_update()
            .select_related("lab__host", "stack")
            .get(pk=instance.pk)
        )
        if instance.login_username == username and instance.login_password == password:
            return StackLoginChange(instance=instance, changed=False)
        instance.login_username = username
        instance.login_password = password
        instance.save(update_fields=["login_username", "login_password_encrypted", "updated_at"])
        _record(instance, user)
    logger.info("Lab %s: login of %s changed by %s", instance.lab_id, instance.name, user)
    return StackLoginChange(instance=instance, changed=True)


def _record(instance: LabStack, user) -> None:
    """Log the change of the login of an instance, without the password."""
    if instance.login_username:
        line = f"Login of {instance.name} changed: {instance.login_username}."
    else:
        line = f"Login of {instance.name} back to the login of {instance.stack.name}."
    record_login(instance.lab, line, user)
