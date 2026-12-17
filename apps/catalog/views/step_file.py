"""File of a request in the steps editor (provisioning, steps of a stack or a pack).

The editor asks the server for its Pack and File lists (``GET /packs/step-file``) instead of
building them: the packs it may offer (``packs``: the ids of the packs ticked on a stack, or the
pack of the page), the pack picked (``pack``) and the file of the step (``file``). Picking
another pack swaps the block again (htmx), with that pack's files. The editor reads the file
picked from the ``change`` of the ``file`` select. Administrators only, like the pack pages.
"""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views import View

from apps.catalog.models import Pack
from apps.catalog.services import packs
from apps.catalog.services.step_text import content_type_for
from apps.core.mixins import RoleRequiredMixin


def _ids(text: str) -> list[int]:
    """The pack ids of a comma-separated query value; anything else is left out."""
    return [int(part) for part in text.split(",") if part.strip().isdigit()]


class StepFileView(RoleRequiredMixin, View):
    """The Pack and File lists of a request that sends a file of a pack."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the two lists for the packs, pack and file of the query."""
        wanted = _ids(request.GET.get("packs", ""))
        offered = [
            data
            for pack in Pack.objects.filter(pk__in=wanted).order_by("name")
            for data in packs.editor_packs(pack)
        ]
        file = request.GET.get("file", "")
        picked = request.GET.get("pack", "")
        chosen = next((p for p in offered if str(p["id"]) == picked), None)
        if chosen is None:
            # The pack that holds the file of the step, else the only pack offered.
            chosen = next(
                (p for p in offered if any(f["name"] == file for f in p["files"])),
                offered[0] if len(offered) == 1 else None,
            )
        files = chosen["files"] if chosen else []
        kept = file if any(f["name"] == file for f in files) else ""
        context = {
            "offered": offered,
            "chosen": chosen,
            "files": files,
            "file": kept,
            "content_type": (request.GET.get("content_type") or content_type_for(kept))
            if kept
            else "",
            "packs_value": ",".join(str(p["id"]) for p in offered),
        }
        return render(request, "pack/partials/step_file.html", context)
