"""Start dialog of a lab (``POST /labs/<id>/start``, ``#m-start``).

GET returns the dialog for HTMX (``#modal-container``): the configuration each node boots
with, and the images of the lab that have a newer version in their registry, checked when the
dialog opens (lab setting "Image updates at start"). A lab that cannot start (host offline) gets
the reason up front and Start disabled. Opened directly, it goes back to the lab page. The
library images the host does not hold yet are named: the start transfers them (callout
"N images will be transferred"). One with no archive in the library cannot be sent: it is
named apart, with the start refused unless it pulls a new copy first (``unsendable_images``),
and only when the check of the dialog found a newer version to pull (``split_transfers``).
Such an image whose registry did not answer is named there only, with the reason of the
check: "the start uses the copy in the library" is for the images that have one.
While one such image blocks the start, Start is disabled with the reason next to it
(``refused``); ticking the box of its new version enables it again: each change of the boxes
posts them to ``start/check`` (``LabStartCheckView``), which draws the footer again.

POST starts the lab (``start_lab``). The image choice follows the dialog: with the lab setting
"Update images at start" on, every new version is pulled and the dialog asks nothing; with it
off, the switch "Pull the new versions before starting" and one box per image pick the pulls.
A refused start comes back in the dialog (HTMX, status 422) or as a message on the lab page.
"""

from collections.abc import Sequence

from django.conf import settings
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.template.defaultfilters import pluralize
from django.views import View

from apps.accounts.roles import Role
from apps.catalog.images.services.archive import archive_file
from apps.catalog.models import Image, Template
from apps.core.edition import StartLimit, call
from apps.core.errors import Conflict
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin, user_has_role
from apps.hosts.facts import INOTIFY_FIX
from apps.labs.models import Lab
from apps.labs.services.access import Access
from apps.labs.services.apply_now import VM_KINDS
from apps.labs.services.console_text import boot_warnings
from apps.labs.services.lifecycle_crud import LabLifecycle
from apps.labs.services.topology.validation import references_on_host
from apps.labs.views.common import done, lab_url, node_rows
from apps.operations.services import start_blocker, start_updates


def images_to_transfer(lab: Lab) -> list[Image]:
    """Return the ready library images of ``lab`` not loaded on its host yet, by reference.

    The start sends them to the host (``references_on_host``); an image missing from the
    library is a validation error, not a transfer.
    """
    references = set(lab.nodes.values_list("image_reference", flat=True))
    references -= references_on_host(lab.host)
    return list(
        Image.objects.live()
        .filter(status=Image.Status.READY, reference__in=references)
        .order_by("reference")
    )


def split_transfers(
    lab: Lab, images: list[Image], pullable: set[str]
) -> tuple[list[Image], list[Image], list[Image]]:
    """Split ``images_to_transfer`` into those the start sends, those it sends only once
    pulled, and those it cannot send.

    An image with no archive in the library reaches the host only through a new pull at
    start, so only when the check of this dialog found a newer version in its registry
    (``pullable``; a registry that did not answer keeps none): with "Update images at start"
    on it is then a transfer, else only when ticked in the dialog (``unsendable_images``
    refuses the start otherwise). Without a version to pull it cannot be sent at all.
    """
    sendable, unsendable, unpullable = [], [], []
    for image in images:
        if archive_file(image) is not None:
            sendable.append(image)
        elif image.reference not in pullable:
            unpullable.append(image)
        elif lab.update_images_at_start:
            sendable.append(image)
        else:
            unsendable.append(image)
    return sendable, unsendable, unpullable


def transfer_too_big(lab: Lab, transfers: list[Image]) -> int | None:
    """Return the free disk space of the host in bytes when the ``transfers`` do not fit.

    A warning only: the daemon checks the space again and fails a transfer that does
    not fit. None when they fit or the host did not report its disk.
    """
    free = lab.host.host_facts.disk_free_bytes if lab.host_id else None
    needed = sum(image.size_bytes or 0 for image in transfers)
    if free is None or not needed or needed <= free:
        return None
    return int(free)


def refused(unsendable: Sequence, unpullable: Sequence) -> str:
    """Return why the dialog keeps Start disabled, or ``""``.

    One image the start cannot send is enough for ``unsendable_images`` to refuse it, so the
    dialog says so next to Start instead of after the click. An image it sends only once pulled
    (``unsendable``) is enabled back when its box is ticked (``LabStartCheckView`` draws the
    footer again); one it cannot pull (``unpullable``) keeps Start disabled. The start keeps its
    own refusal.
    """
    if unpullable:
        count = len(unpullable)
        return f"{count} image{pluralize(count)} cannot be transferred: the lab cannot start."
    if unsendable:
        return (
            f"Tick {pluralize(len(unsendable), 'the image,the images')} that cannot be"
            ' transferred under "Pull the new versions before starting" to start.'
        )
    return ""


def host_warnings(lab: Lab, nodes: list) -> dict:
    """Return what the host of ``lab`` cannot run, from its last facts.

    ``host_container``: the host is a container, where some images fail to unpack.
    ``kvm_nodes``: the nodes of a VM-based kind (``VM_KINDS``) on a host whose daemon reported
    no ``/dev/kvm``. ``inotify_nodes``: the Cisco XRd of the lab when the inotify limits of the
    host are below what they need together (``HostFacts.inotify_short``). They warn only: the
    start stays possible. A daemon that does not report these facts gives no warning.
    """
    facts = lab.host.host_facts
    kvm_nodes = [node.name for node in nodes if node.template.kind in VM_KINDS]
    xrd_nodes = [node.name for node in nodes if node.template.kind == Template.Kind.CISCO_XRD]
    return {
        "host_container": facts.in_container,
        "host_virtualization": facts.virtualization,
        "kvm_nodes": kvm_nodes if facts.no_kvm else [],
        "inotify_nodes": xrd_nodes if facts.inotify_short(len(xrd_nodes)) else [],
        "inotify_limits": (facts.inotify_instances, facts.inotify_watches),
        "inotify_fix": INOTIFY_FIX,
    }


def start_button(reason: str, limit: StartLimit | None) -> dict:
    """Return what the footer shows: ``refused``, why Start is disabled (``reason``, else the
    ``limit`` of the edition), and ``anyway``, the button of who may go over the limit."""
    over = limit is not None and not reason
    return {
        "refused": limit.refused if over and not limit.anyway else reason,
        "anyway": over and limit.anyway,
    }


class LabStartView(LabAccessMixin, View):
    """The start dialog and the start itself (write access)."""

    access = Access.WRITE

    def render_dialog(self, request: HttpRequest, error: str = "", status: int = 200):
        """Render the dialog, with the update check run now.

        When the lab cannot start (``start_blocker``: host offline...), the dialog says why up
        front with Start disabled, and checks no registry.
        """
        blocker = start_blocker(self.lab, request.user)
        updates = None if blocker else start_updates(self.lab)
        pullable, failures = set(), {}
        if updates is not None:
            failures = {failure.image.reference: failure.message for failure in updates.failures}
            pullable = set(updates.references) - set(failures)
        transfers, unsendable, unpullable = split_transfers(
            self.lab, [] if blocker else images_to_transfer(self.lab), pullable
        )
        unpulled = {image.reference for image in unpullable}
        nodes = node_rows(self.lab)
        limit = None if blocker else call(settings.EDITION.start_limit, self.lab, request.user)
        context = {
            "lab": self.lab,
            "nodes": nodes,
            **host_warnings(self.lab, nodes),
            "ascii_warnings": [] if blocker else boot_warnings(self.lab),
            "updates": updates,
            "transfers": transfers,
            "transfer_too_big": transfer_too_big(self.lab, transfers),
            "unsendable": unsendable,
            "unpullable": [
                (image, failures.get(image.reference, "").rstrip(".")) for image in unpullable
            ],
            "check_failures": [
                failure
                for failure in (updates.failures if updates else [])
                if failure.image.reference not in unpulled
            ],
            "admin": user_has_role(request.user, (Role.ADMINISTRATOR,)),
            "blocker": blocker,
            **start_button(refused(unsendable, unpullable), limit),
            "limit": limit,
            "error": "" if blocker else error,
        }
        return vary_on_htmx(render(request, "lab/start_modal.html", context, status=status))

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the dialog for HTMX, else go to the lab page."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab))
        return self.render_dialog(request)

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Start the lab with the image updates chosen in the dialog."""
        try:
            LabLifecycle(request.user).start(
                self.lab.pk,
                {"update_images": chosen_updates(self.lab, request)},
                anyway=request.POST.get("anyway") == "on",
            )
        except Conflict as exc:
            if is_htmx(request):
                return self.render_dialog(request, str(exc), status=422)
            messages.error(request, str(exc))
            return redirect(lab_url(self.lab))
        return done(request, lab_url(self.lab), f"Start requested for {self.lab.name}")


def chosen_updates(lab: Lab, request: HttpRequest) -> list[str] | None:
    """Return the references to pull, or None to follow the lab setting."""
    if lab.update_images_at_start:
        return None
    if request.POST.get("pull_updates") != "on":
        return []
    return request.POST.getlist("update")


class LabStartCheckView(LabAccessMixin, View):
    """``POST /labs/<id>/start/check``: the footer of the start dialog for the boxes ticked now.

    The dialog names the images the start cannot send unless it pulls them first (``needed``,
    from ``split_transfers`` when it opened); while one of them is not ticked, ``refused`` keeps
    Start disabled with the reason. No registry is checked again: the start itself keeps its own
    refusal (``unsendable_images``).
    """

    access = Access.WRITE
    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the footer of the dialog."""
        chosen = chosen_updates(self.lab, request)
        missing = [
            reference
            for reference in request.POST.getlist("needed")
            if chosen is not None and reference not in chosen
        ]
        limit = call(settings.EDITION.start_limit, self.lab, request.user)
        context = {**start_button(refused(missing, []), limit), "blocker": ""}
        return render(request, "lab/partials/start_foot.html", context)
