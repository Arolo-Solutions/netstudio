"""SSH config of the labs: the forwards a user may see, as a client file.

The page, ``GET /labs/<id>/ssh-config``, ``GET /ssh-config`` and the MCP tool ``get_ssh_config``
call these two functions. Read access on a lab is enough: the Access tab already shows its host
and ports. Every lab the user can read is in the file of all labs, stopped ones too: a
stable file, where the block of a stopped lab simply does not answer.
"""

from django.utils import timezone

from apps.core.templatetags.ui import local_datetime
from apps.gateway.ssh_config import PORTS, Forward, assign_aliases, render_ssh_config, ssh_command
from apps.labs.models import Lab, PortForward


def _forwards(labs) -> list[Forward]:
    """Return the SSH and NETCONF forwards of ``labs`` (TCP, node port 22 or 830) whose lab
    has a host."""
    rules = (
        PortForward.objects.filter(
            lab__in=labs,
            lab__host__isnull=False,
            protocol=PortForward.Protocol.TCP,
            node_port__in=PORTS,
        )
        .select_related("lab__host", "node__template")
        .order_by("lab_id", "node__name", "node_port")
    )
    return [
        Forward(
            node_name=rule.node.name,
            lab_id=rule.lab_id,
            node_port=rule.node_port,
            host_address=rule.lab.host.shown_address,
            host_port=rule.host_port,
            user=rule.node.credentials_username or rule.node.template.credentials_username,
            key=rule.pk,
        )
        for rule in rules
    ]


def _stamp() -> str:
    """The time of the file, in the display time zone."""
    return local_datetime(timezone.now())


def lab_ssh_config(lab: Lab) -> str:
    """Return the client file of one lab (the caller has checked read access)."""
    host = lab.host.shown_address if lab.host_id else "no host"
    header = f"NetStudio: lab {lab.pk} {lab.name} ({host}), {_stamp()}"
    return render_ssh_config(_forwards(Lab.objects.filter(pk=lab.pk)), header)


def user_ssh_config(user) -> str:
    """Return the client file of every lab ``user`` can read."""
    header = f"NetStudio: every lab of {user.get_username()}, {_stamp()}"
    return render_ssh_config(_forwards(Lab.objects.visible_to(user)), header)


def lab_ssh_commands(lab: Lab) -> dict[int, str]:
    """Return ``{forward pk: "ssh <alias>"}`` for the SSH and NETCONF forwards of ``lab``: the
    command once the lab's SSH config is installed (Access tab, Gateway column)."""
    blocks = assign_aliases(_forwards(Lab.objects.filter(pk=lab.pk)))
    return {
        block.forward.key: ssh_command(block.alias, block.forward.node_port)
        for block in blocks
        if block.alias
    }
