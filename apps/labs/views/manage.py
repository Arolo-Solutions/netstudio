"""Duplicate and delete a lab, clear a volume.

URLs: ``/labs/<id>/duplicate`` (GET dialog with the host choice, POST), ``/labs/<id>/delete``
and ``/labs/<id>/volumes/<vid>/clear`` (GET confirmation naming the volumes and their size,
POST). Opened directly, the dialogs go to the lab page.

- Duplicate: read access on the lab and a role that creates labs; the copy opens on its page.
- Delete: admin access (owner, administrators, admin shares), lab stopped or draft.
  The lab page goes back to the lab list: the lab is deleted at once when nothing of it is on
  the host, else once the host has cleaned up.
- Clear: write access, lab stopped or draft; the tab reloads (``lab-action``).
"""

from django.core.exceptions import PermissionDenied
from django.db.models import Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import Conflict, Invalid
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin, user_has_role
from apps.labs.forms import LabDuplicateForm
from apps.labs.models import Node, NodeVolume
from apps.labs.services.access import Access
from apps.labs.services.crud import LabCrud
from apps.labs.services.duplicate import copy_name
from apps.labs.services.labs import host_choices
from apps.labs.services.lifecycle_crud import LabLifecycle
from apps.labs.views.common import done, lab_url, lab_volumes, posted, removed_volumes
from apps.labs.views.lifecycle import _acted, _LabActionView
from apps.labs.views.list import CREATOR_ROLES
from apps.operations.models import Operation
from apps.operations.services import (
    active_operation,
    can_forget,
)
from apps.operations.services.volumes import delete_jobs, deletion_replaces


class LabDuplicateView(LabAccessMixin, View):
    """Duplicate the lab on the same host or another one.

    Write access: the copy carries the encrypted licenses of the nodes; a reader gets a 403.
    """

    access = Access.WRITE
    template_name = "lab/duplicate_modal.html"

    def check_role(self, request: HttpRequest) -> None:
        """Only administrators and lab users create labs; a viewer gets a 403."""
        if not user_has_role(request.user, CREATOR_ROLES):
            raise PermissionDenied("Your role cannot create labs.")

    def render_modal(self, request: HttpRequest, form, status: int = 200) -> HttpResponse:
        """Render the dialog with the host choices and the apps whose volumes start empty."""
        apps = sorted({volume.node.name for volume in lab_volumes(self.lab)})
        fixed = self.lab.nodes.filter(
            mgmt_on=True, mgmt_mode=Node.MgmtMode.FIXED, mgmt_ipv4__isnull=False
        ).order_by("name")
        choices = host_choices(request.user)
        same = next((choice for choice in choices if choice.host.pk == self.lab.host_id), None)
        context = {
            "lab": self.lab,
            "form": form,
            "host_choices": choices,
            "volume_apps": apps,
            "fixed_nodes": [f"{node.name} {node.mgmt_ipv4}" for node in fixed],
            # The same host is the default, unless it takes no new lab now.
            "same_host_closed": same is not None and not same.open,
            # The rules of an edition keep it, or every host, from this user.
            "same_host_denied": same is None,
            "no_allowed_host": not choices,
        }
        return vary_on_htmx(render(request, self.template_name, context, status=status))

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the dialog for HTMX, the name and the host of the lab proposed."""
        self.check_role(request)
        if not is_htmx(request):
            return redirect(lab_url(self.lab))
        form = LabDuplicateForm(
            initial={"name": copy_name(self.lab), "host": self.lab.host_id}, user=request.user
        )
        return self.render_modal(request, form)

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Create the copy and open it; errors come back in the dialog (422)."""
        self.check_role(request)
        form = LabDuplicateForm(request.POST, user=request.user)
        try:
            copy = LabCrud(request.user).duplicate(self.lab.pk, posted(request))
        except Invalid as error:
            form = error.form
        else:
            message = f"Lab duplicated as {copy.name} (draft)"
            if copy.addresses_made_automatic:
                names = ", ".join(copy.addresses_made_automatic)
                message += (
                    f". Fixed management addresses outside the {copy.host.name} pool are now"
                    f" automatic: {names}"
                )
            for warning in copy.address_warnings:
                message += f". {warning}"
            return done(request, lab_url(copy), message)
        if not is_htmx(request):
            return redirect(lab_url(self.lab))
        return self.render_modal(request, form, status=422)


class LabDeleteView(_LabActionView):
    """Delete the lab with its configurations, files and volumes on the host.

    Admin access only: a write share gets the ``LabAdminOnly`` 403.
    """

    access = Access.ADMIN
    template_name = "lab/delete_modal.html"

    def dialog_context(self) -> dict:
        """Return the volumes the deletion removes, with their total size.

        ``removed_volumes``: those removed from the topology but still on the host, which the
        deletion removes too.

        ``deletable``: a stopped or draft lab with no operation in progress; else the
        dialog says what to do first, with no Delete button.

        ``waits_for_host``: something of the lab is on a host that is not online, so the
        deletion waits for its daemon; a lab with nothing on the host is deleted at once.
        """
        volumes = lab_volumes(self.lab)
        total = volumes.aggregate(total=Sum("size_bytes"))["total"]
        current = active_operation(self.lab)
        offline = can_forget(self.lab)
        waits = offline and bool(delete_jobs(self.lab))
        # A force stop (or, without the host, a deletion) that only waits for the host does
        # not block: the deletion replaces it.
        replaces = deletion_replaces(self.lab, current)
        return {
            "lab": self.lab,
            "volumes": volumes,
            "removed_volumes": removed_volumes(self.lab),
            "total": total,
            "waits_for_host": waits or (offline and replaces),
            "replaced": current if replaces else None,
            "deletable": self.lab.is_editable and (current is None or replaces),
        }

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Queue the deletion and go to the lab list; a refusal is an error toast."""
        name = self.lab.name
        forget = request.POST.get("forget") == "on"
        try:
            operation = LabCrud(request.user).delete(self.lab.pk, forget=forget)
        except Conflict as exc:
            return _acted(request, self.lab, str(exc), "error")
        if forget:
            message = f"Lab {name} deleted without its host: see the activity for what is left"
        elif operation.status == Operation.Status.SUCCEEDED:
            message = f"Lab {name} deleted"
        else:
            message = f"Deletion of {name} queued: the lab goes once its host is cleaned up"
        return done(request, reverse("core:home"), message)


class VolumeClearView(LabAccessMixin, View):
    """Clear one volume of an app: its data is deleted, it starts empty next time."""

    access = Access.WRITE
    template_name = "lab/clear_volume_modal.html"

    def get_volume(self, volume_id: int) -> NodeVolume:
        """Return the volume of this lab, or 404."""
        return get_object_or_404(
            NodeVolume.objects.select_related("node"), pk=volume_id, lab=self.lab
        )

    def get(self, request: HttpRequest, lab_id: int, volume_id: int) -> HttpResponse:
        """Render the confirmation for HTMX, naming the volume and its size."""
        volume = self.get_volume(volume_id)
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "nodes"))
        context = {"lab": self.lab, "volume": volume}
        return vary_on_htmx(render(request, self.template_name, context))

    def post(self, request: HttpRequest, lab_id: int, volume_id: int) -> HttpResponse:
        """Queue the clear; a refusal is an error toast."""
        volume = self.get_volume(volume_id)
        try:
            LabLifecycle(request.user).clear_volume(self.lab.pk, volume.pk)
        except Conflict as exc:
            return _acted(request, self.lab, str(exc), "error")
        return _acted(request, self.lab, f"Volume {volume.node.name}:{volume.name} cleared")
