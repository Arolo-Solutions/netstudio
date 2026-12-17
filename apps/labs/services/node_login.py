"""The login of a node, changed from the Nodes tab in any lab state.

The login (``Node.credentials_username`` and its password, Advanced section of the studio) is what
NetStudio signs in with: the web terminal, the access strings of the forwards and the
configuration extraction of the kinds containerlab saves over SSH or NETCONF (vrnetlab kinds,
XRd: the ``config.save`` payload carries it). It depends on the configuration of the
node, which a user changes on a running node, so it can change while the lab runs, unlike the
rest of the topology. It takes effect at once for those uses; the ``credentials:`` of
the generated ``.clab.yml`` follow at the next start.

An empty username goes back to the template login. The change bumps ``Lab.topology_version``
(a studio opened before gets a conflict instead of writing the old login back) and is logged as
a finished ``topology_save`` operation, without the password.
"""

import logging
from dataclasses import dataclass

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.core import events
from apps.labs.models import Lab, Node
from apps.labs.services.node_options import MAX_PASSWORD, MAX_USERNAME

logger = logging.getLogger(__name__)


class LoginRefused(Exception):
    """A login NetStudio refuses, with the field and the reason for the user."""

    def __init__(self, field: str, message: str) -> None:
        """Keep the form field the reason is about (``username`` or ``password``)."""
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class LoginChange:
    """What ``set_node_login`` did: ``changed`` is False when the login was already that one."""

    node: Node
    changed: bool


def check_login(node: Node, username: str, password: str) -> tuple[str, str]:
    """Return the login to store (username stripped, no password without username).

    Raises ``LoginRefused``: an app has no login, a value too long, a password without username.
    """
    if node.template.is_app:
        raise LoginRefused("username", f"{node.name} is an app: it has no login.")
    return check_values(username, password)


def check_values(username: str, password: str) -> tuple[str, str]:
    """Return the login to store (username stripped); ``LoginRefused`` for a value too long or
    a password without username. The rule of a node login and of a stack instance login."""
    username = username.strip()
    if len(username) > MAX_USERNAME:
        raise LoginRefused("username", f"Username: at most {MAX_USERNAME} characters.")
    if len(password) > MAX_PASSWORD:
        raise LoginRefused("password", f"Password: at most {MAX_PASSWORD} characters.")
    if password and not username:
        raise LoginRefused("username", "Enter the username of the password.")
    return username, password


def set_node_login(node: Node, username: str, password: str, user) -> LoginChange:
    """Store ``username`` / ``password`` as the login of ``node``, in any lab state.

    Raises ``LoginRefused`` (nothing written).
    """
    username, password = check_login(node, username, password)
    with transaction.atomic():
        lab = Lab.objects.select_for_update().select_related("host").get(pk=node.lab_id)
        node = Node.objects.select_for_update().select_related("template").get(pk=node.pk)
        if node.credentials_username == username and node.credentials_password == password:
            return LoginChange(node=node, changed=False)
        node.credentials_username = username
        node.credentials_password = password
        node.save(update_fields=["credentials_username", "credentials_password_encrypted"])
        Lab.objects.filter(pk=lab.pk).update(
            topology_version=F("topology_version") + 1, updated_at=timezone.now()
        )
        _record(lab, node, user)
    logger.info("Lab %s: login of %s changed by %s", lab.pk, node.name, user)
    return LoginChange(node=node, changed=True)


def login_effect(lab: Lab) -> str:
    """Return when a login change applies, for the dialog and the toast."""
    if lab.is_editable:
        return "Used by the terminal at once, and written to the node file at the next start."
    return (
        "Used at once by the terminal and the configuration extraction. It does not change the"
        " node: set the same login in its configuration. Written to the node file at the next"
        " start."
    )


def _record(lab: Lab, node: Node, user) -> None:
    """Log the change of a node login, without the password."""
    if node.credentials_username:
        line = f"Login of {node.name} changed: {node.credentials_username}."
    else:
        line = f"Login of {node.name} back to the template login."
    record_login(lab, line, user)


def record_login(lab: Lab, line: str, user) -> None:
    """Log a login change as a finished ``topology_save`` operation: ``line`` never
    holds the password."""
    from apps.operations.models import Operation

    events.record("lab.login_changed", f"Lab {lab.name}", user=user, changes=[("Change", "", line)])
    now = timezone.now()
    Operation.objects.create(
        kind=Operation.Kind.TOPOLOGY_SAVE,
        lab=lab,
        host=lab.host,
        user=user if user is not None and user.is_authenticated else None,
        status=Operation.Status.SUCCEEDED,
        started_at=now,
        finished_at=now,
        summary=line[:500],
        log=f"{line}\n",
    )
