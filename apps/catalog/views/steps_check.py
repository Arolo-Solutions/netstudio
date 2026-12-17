"""What the server does for the steps editor of the stack and pack pages while it is edited.

- ``POST /packs/steps-check``: the live check (below).
- ``POST /packs/steps-values``: the side panel "Values for the steps" of the stack page.
- ``POST /packs/<id>/steps-files``: the files of a pack that no step being edited sends.
- ``POST /packs/step-args``: the arguments the text of a command is cut into.
- ``POST /packs/step-keep``: what the kept values of a request give on its example answer.

Live check: the editor posts its form (the steps JSON and, on a stack, the members, secrets and
settings typed so far) a moment after each change; the answer is the problems of each step, keyed
by its place (``steps[2].steps[0]``), that the editor shows on the cards, and what the editor
draws of the steps (``steps_values.editor_state``): the collapsed line of each step, the runs it
folds, the count of its toolbar, the values kept before each step. The checks are the
ones of the save (``services/steps_check.py``): the form stays the judge when it is saved.
``?for=stack`` checks against the stack page, otherwise the steps are checked as a pack's
(``?pack=<id>``: the values offered name its files). The answer also carries the values the
"Insert a value" menu offers and the member keys (``steps_values``), which follow what is typed.
Administrators only, like the pack and stack pages.
"""

import json
import re

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views import View

from apps.catalog.forms.stack import StackForm, steps_context
from apps.catalog.models import Pack
from apps.catalog.services import keep_path, pack_layout, packs, steps_check, steps_values
from apps.catalog.services.step_text import content_type_for, preview_args
from apps.core.mixins import RoleRequiredMixin


def pack_catalog(pack: Pack | None) -> dict:
    """The data of the steps editor on the page of ``pack`` (none for a new pack): no member nor
    secret (a pack is written before the stack), the files of the pack."""
    files = [(p["name"], f["name"]) for p in packs.editor_packs(pack) for f in p["files"]]
    return steps_values.catalog([], [], [], files)


class StepsCheckView(RoleRequiredMixin, View):
    """The problems of the posted steps, step by step, and the values the editor offers."""

    def post(self, request: HttpRequest) -> JsonResponse:
        """Check the ``steps`` of the post as the stack or pack form does on save."""
        stack_form = StackForm(request.POST) if request.GET.get("for") == "stack" else None
        if stack_form is not None:
            catalog = stack_form.steps_catalog()
        else:
            pack_id = request.GET.get("pack", "")
            pack = Pack.objects.filter(pk=pack_id).first() if pack_id.isdigit() else None
            catalog = pack_catalog(pack)
        extra = {"values": catalog["values"], "members": catalog["members"]}
        steps, error = steps_check.parse(request.POST.get("steps", ""))
        if error:
            general = [f"The steps are not valid JSON ({error})."]
            state = steps_values.editor_state([])
            return JsonResponse({"steps": {}, "general": general, **state, **extra})
        # What the editor draws of the steps as posted, before the check reads them.
        extra |= steps_values.editor_state(steps)
        if stack_form is not None:
            context = steps_context(*stack_form.provisioning_names())
            _, lines = steps_check.problems(steps, context)
        else:
            _, lines = steps_check.problems(steps, commands_first=True)
        return JsonResponse({**steps_check.by_step(lines), **extra})


class StepsValuesView(RoleRequiredMixin, View):
    """The side panel "Values for the steps" of the stack page, for the posted form, and the
    count of its Provisioning tab."""

    def post(self, request: HttpRequest) -> HttpResponse:
        """Render the values the steps can read: members, secrets, settings, kept values."""
        members, secrets, declared = StackForm(request.POST).provisioning_names()
        steps, _ = steps_check.parse(request.POST.get("steps", ""))
        settings = [s["name"] for s in declared]
        context = steps_values.panel_groups(members, secrets, settings, steps or [])
        # The count of the Provisioning tab, swapped out of band.
        context["steps_count"] = steps_check.top_count(request.POST.get("steps", ""))
        return render(request, "stack/partials/steps_values.html", context)


class PackStepsFilesView(RoleRequiredMixin, View):
    """The files of a pack that no posted step sends, each with the step that would send it."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Render the table of the unused files (nothing when the steps are not JSON)."""
        pack = get_object_or_404(Pack, pk=pk)
        steps, error = steps_check.parse(request.POST.get("steps", ""))
        unused = [] if error else pack_layout.file_groups(pack, steps)["unused"]
        files = [
            {"name": f.name, "size": f.size, "content_type": content_type_for(f.name)}
            for f in unused
        ]
        return render(request, "pack/partials/steps_files.html", {"pack": pack, "unused": files})


class StepArgsView(RoleRequiredMixin, View):
    """The arguments of the posted ``command`` text, as the terminal of a command step shows
    them under the text (the server cuts it, no shell runs it)."""

    def post(self, request: HttpRequest) -> HttpResponse:
        """Render the arguments, or say the text cannot be cut."""
        try:
            context = {"args": preview_args(request.POST.get("command", "")), "error": False}
        except ValueError:
            context = {"args": [], "error": True}
        return render(request, "pack/partials/step_args.html", context)


#: The id prefix of the lists of a Keep tab, as the editor makes it (``se-keep-ab12cd``).
_PREFIX = re.compile(r"[A-Za-z0-9_-]{1,40}")


class StepKeepView(RoleRequiredMixin, View):
    """What the kept values of a request give on its example answer, read as the daemon reads
    them (``keep_path``), and the lists the example fills for the sentence of the Keep tab."""

    def post(self, request: HttpRequest) -> HttpResponse:
        """Render the results and the lists for the posted ``example`` and ``keep`` (JSON)."""
        try:
            keeps = json.loads(request.POST.get("keep", "") or "[]")
        except ValueError:
            keeps = []
        prefix = request.POST.get("prefix", "")
        context = keep_path.try_keeps(request.POST.get("example", ""), keeps)
        context["prefix"] = prefix if _PREFIX.fullmatch(prefix) else "se-keep"
        return render(request, "pack/partials/step_keep.html", context)
