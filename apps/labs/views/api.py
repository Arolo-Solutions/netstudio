"""Studio and map JSON API: ``topology`` (PUT), ``validate``, ``clab-preview``,
``map.json``, ``map-state.json``.

The studio sends its topology payload as a JSON body, with the CSRF token in ``X-CSRFToken``.
Answers:

- ``PUT topology``: 200 ``{topology_version, ids, topology, errors, warnings, summary}``
  (``ids`` maps each client id to its new row id; ``topology`` is the stored topology after
  the save, in the payload format, so the studio shows the host ports allocated and the
  pending states);
  400 ``{error}`` for a body that is not a payload; 409
  ``{error, code}`` when someone saved since ``expected_version`` (``conflict``, with the
  current ``topology_version``) or when the lab is deployed and more than its forwards changed
  (``read_only``); 422 ``{error, errors, warnings}`` for a blocking error, nothing written.
- ``POST validate``: 200 ``{errors, warnings, summary}``, nothing written; 400 as above.
  ``summary`` (``topology.summary``): issue counts, start verdict, nodes per category, memory
  estimate, pending forwards, the images of each node (``image_choices``, the studio only:
  the REST API and the MCP tools do not get it). A field typed as text that cannot be read is an
  error of that field: blocking, so the save answers 422 while one is left.
- ``POST clab-preview``: 200 ``{yaml}``, the ``.clab.yml`` of the payload as a save would store
  it (YAML preview), nothing written; 400, 409 ``read_only`` and 422 as the save.
- ``map.json``: NetMap data (``labs.services.netmap.build``), ``?mgmt=1`` adds the management
  network; each node carries the ``menu`` of its right-click actions for the user.
  ``map-state.json``: the live state for the polling of the map page, menus included.
"""

import json

from django.http import HttpRequest, JsonResponse
from django.views import View

from apps.core.errors import BadRequest, Conflict, DomainError, Invalid
from apps.core.mixins import LabAccessMixin
from apps.labs.services import netmap
from apps.labs.services.access import Access, satisfies
from apps.labs.services.topology_crud import TopologyCrud


def _payload(request: HttpRequest) -> dict:
    """Parse the JSON body as a studio payload; raises ``BadRequest`` on a bad body."""
    try:
        data = json.loads(request.body or b"null")
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BadRequest(f"The body is not JSON: {error}.") from None
    if not isinstance(data, dict):
        raise BadRequest("The payload must be a JSON object.")
    return data


def _error(message: str, status: int, **extra) -> JsonResponse:
    """Return ``{"error": message, ...}`` with ``status``."""
    return JsonResponse({"error": message, **extra}, status=status)


def _refused(error: DomainError) -> JsonResponse:
    """Answer a refusal of ``TopologyCrud``: ``{error}``, plus ``code`` for a conflict, plus its
    details (the current ``topology_version``, the ``errors`` and ``warnings`` of a validation)."""
    extra = dict(error.details or {})
    if isinstance(error, Conflict):
        extra = {"code": error.code, **extra}
    return _error(error.message, error.status, **extra)


class TopologySaveView(LabAccessMixin, View):
    """``PUT /labs/<id>/topology``: save the studio payload (``save_topology``)."""

    access = Access.WRITE
    http_method_names = ["put"]

    def put(self, request: HttpRequest, lab_id: int) -> JsonResponse:
        """Save, or answer why nothing was written."""
        try:
            answer = TopologyCrud(request.user).save(self.lab.pk, _payload(request), images=True)
            return JsonResponse(answer)
        except (BadRequest, Conflict, Invalid) as error:
            return _refused(error)


class TopologyValidateView(LabAccessMixin, View):
    """``POST /labs/<id>/validate``: validate the studio payload without writing."""

    access = Access.WRITE
    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> JsonResponse:
        """Return the validation result of the payload."""
        try:
            result = TopologyCrud(request.user).validate(
                self.lab.pk, _payload(request), images=True
            )
        except BadRequest as error:
            return _refused(error)
        return JsonResponse({key: result[key] for key in ("errors", "warnings", "summary")})


class ClabPreviewView(LabAccessMixin, View):
    """``POST /labs/<id>/clab-preview``: the ``.clab.yml`` of the payload, nothing written.

    Read access gets the stored file from ``clab.yml`` instead: it cannot change the topology.
    """

    access = Access.WRITE
    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> JsonResponse:
        """Return the file a save of the payload would deploy, or why there is none."""
        try:
            text = TopologyCrud(request.user).preview_clab(self.lab.pk, _payload(request))
        except (BadRequest, Conflict, Invalid) as error:
            return _refused(error)
        return JsonResponse({"yaml": text})


class MapLayoutView(LabAccessMixin, View):
    """``POST /labs/<id>/map/layout``: keep the positions tidied on the map for everyone.

    Body ``{"positions": {"node-12": {"x": 10, "y": 20}}}``; answers the number of nodes moved.
    """

    access = Access.WRITE
    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> JsonResponse:
        """Save the positions, or answer why nothing was written."""
        try:
            body = json.loads(request.body or b"{}")
            saved = netmap.save_positions(self.lab, body.get("positions"))
        except (ValueError, AttributeError) as error:
            message = str(error) if isinstance(error, netmap.LayoutError) else "Bad request body."
            return _error(message, 400)
        return JsonResponse({"saved": saved})


class MapDataView(LabAccessMixin, View):
    """``GET /labs/<id>/map.json``: the lab map in NetMap data."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> JsonResponse:
        """Return the map, with the management network when ``?mgmt=1``."""
        with_mgmt = request.GET.get("mgmt", "") in ("1", "true", "on")
        can_write = satisfies(self.lab_access, Access.WRITE)
        return JsonResponse(netmap.build(self.lab, with_mgmt=with_mgmt, can_write=can_write))


class MapStateView(LabAccessMixin, View):
    """``GET /labs/<id>/map-state.json``: live state of the nodes, links and lab."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> JsonResponse:
        """Return the live state, node menus included; never cached, it is polled."""
        data = netmap.state(self.lab, can_write=satisfies(self.lab_access, Access.WRITE))
        response = JsonResponse(data)
        response["Cache-Control"] = "no-store"
        return response
