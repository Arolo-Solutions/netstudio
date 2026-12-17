"""Cabling studio page (``/labs/<id>/studio``).

Read access opens it; the topology is editable only with write access on a lab that is not
deployed, otherwise the studio opens locked. The page embeds the lab topology, the
templates and the studio configuration as JSON for ``static/js/studio/``, which saves through
``PUT /labs/<id>/topology``.

The top bar also has Validate, the YAML preview and, with write access, the lifecycle
button of the lab state: Start (Retry start for a failed lab), which saves the unsaved changes
and opens the start dialog of the lab page, or Stop (Destroy for a paused lab), which opens the
stop dialog. Both are disabled while an operation runs.
"""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views import View

from apps.accounts.roles import Role
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.services.access import Access, role_of, satisfies
from apps.labs.services.apply_now import APPLYABLE
from apps.labs.services.studio import (
    palette_groups,
    palette_stacks,
    palette_templates,
    studio_config,
    studio_packs,
)
from apps.labs.services.topology import lab_payload
from apps.labs.views.common import live_operation
from apps.operations.services.labs import is_automatic


class LabStudioView(LabAccessMixin, View):
    """The studio of one lab."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the studio with the topology, the palette and the configuration."""
        lab = self.lab
        can_write = satisfies(self.lab_access, Access.WRITE)
        templates = palette_templates(lab, request.user)
        stacks = palette_stacks(lab, request.user)
        palette_stack_rows = [stack for stack in stacks if stack["enabled"]]
        config = studio_config(lab, can_write, request.user)
        operation = live_operation(lab)
        context = {
            "lab": lab,
            "can_write": can_write,
            "viewer": role_of(request.user) == Role.VIEWER,
            "locked": config["locked"],
            "busy": operation is not None and operation.is_active,
            # Stop cancels an automatic run after a start; others wait.
            "blocks_stop": operation is not None
            and operation.is_active
            and not is_automatic(operation),
            "can_apply": can_write and lab.state in APPLYABLE,
            "groups": palette_groups(templates, with_stacks=bool(palette_stack_rows)),
            "palette_stacks": palette_stack_rows,
            "studio_topology": lab_payload(lab),
            "studio_templates": templates,
            "studio_stacks": stacks,
            # The packs panel of the lab, drawn by the server (StudioPacksView).
            "packs": studio_packs(lab, can_write),
            "studio_config": config,
        }
        return render(request, "lab/studio.html", context)


class StudioPacksView(LabAccessMixin, View):
    """``GET /labs/<id>/studio/packs``: the Packs group of the studio inspector, drawn by the
    server (``lab/partials/studio_packs.html``): the panel of the lab, or with ``?instance=<id>``
    the packs of a saved stack instance, with ``?stack=<slug>`` those of an instance not saved
    yet. Its buttons post to the Packs tab action (``labs:packs``), which answers
    ``lab-action``: the group reads itself again. Opened directly: the studio."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the group for htmx; opened directly, go to the studio."""
        if not is_htmx(request):
            return redirect("labs:studio", lab_id=self.lab.pk)
        context = studio_packs(
            self.lab,
            satisfies(self.lab_access, Access.WRITE),
            instance=request.GET.get("instance", ""),
            stack=request.GET.get("stack", ""),
        )
        return vary_on_htmx(render(request, "lab/partials/studio_packs.html", context))
