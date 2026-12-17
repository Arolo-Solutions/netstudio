"""Push a library image to one or several hosts in advance.

Each selected host gets its own ``image_push`` operation through
``operations.services.send_image``, which checks the archive, the daemon and the free
disk of the last report. The dialog lists every host with why it can or cannot
receive the image.
"""

from dataclasses import dataclass

from apps.catalog.models import Image


@dataclass(frozen=True)
class HostChoice:
    """One host of the dialog: whether the image can be pushed to it, and why not."""

    host: object
    present: bool
    sending: bool
    refused: str

    @property
    def selectable(self) -> bool:
        """True when the host can be ticked."""
        return not (self.present or self.sending or self.refused)

    @property
    def badge(self) -> tuple[str, str]:
        """CSS class and label of the badge of the row."""
        if self.present:
            return "badge--green", "Present"
        if self.sending:
            return "badge--blue", "Sending"
        if self.refused:
            return "badge--rose", "Cannot receive it"
        return "badge--gray", "Not present"


def host_choices(image: Image) -> list[HostChoice]:
    """Return every host with whether ``image`` can be pushed to it."""
    from apps.hosts.models import Host, HostImage
    from apps.operations.models import Operation
    from apps.operations.services import ImageTransferRefused, check_send

    present = set(
        HostImage.objects.filter(image=image, present=True).values_list("host_id", flat=True)
    )
    sending = set(
        Operation.objects.filter(
            image=image, kind=Operation.Kind.IMAGE_PUSH, status__in=Operation.ACTIVE_STATUSES
        ).values_list("host_id", flat=True)
    )
    choices = []
    for host in Host.objects.order_by("name"):
        refused = ""
        if host.pk not in present and host.pk not in sending:
            try:
                check_send(image, host)
            except ImageTransferRefused as exc:
                refused = str(exc)
        choices.append(HostChoice(host, host.pk in present, host.pk in sending, refused))
    return choices


def push_image(image: Image, host_pks: list[int], user) -> tuple[list[str], list[str]]:
    """Queue the transfer of ``image`` to the hosts ``host_pks``.

    Return the names of the hosts queued and the reasons of the hosts refused (the checks run
    again: the free space or the daemon may have changed since the dialog opened).
    """
    from apps.operations.services import ImageTransferRefused, send_image

    choices = {choice.host.pk: choice for choice in host_choices(image)}
    queued, refused = [], []
    for pk in host_pks:
        choice = choices.get(pk)
        if choice is None:
            continue
        if choice.present:
            refused.append(f"{image.reference} is already on {choice.host.name}.")
            continue
        try:
            send_image(image, choice.host, user)
        except ImageTransferRefused as exc:
            refused.append(str(exc))
            continue
        queued.append(choice.host.name)
    return queued, refused
