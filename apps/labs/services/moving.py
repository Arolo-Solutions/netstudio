"""Whether a lab is moving to another host.

The move itself comes with an add-on package (``apps.core.edition``); the edits it must hold back
are here.
"""

from apps.labs.models import Lab


def moving_to(lab: Lab) -> str:
    """The name of the host ``lab`` is moving to while its move runs, else "".

    While it runs the lab takes no edit (topology, settings, port forwards): the switch writes
    the host ports and the management network from what the move started with.
    """
    from apps.operations.models import Operation

    operation = Operation.objects.filter(
        lab=lab, kind=Operation.Kind.LAB_MOVE, status__in=Operation.ACTIVE_STATUSES
    ).first()
    return (operation.options or {}).get("target_name", "another host") if operation else ""
