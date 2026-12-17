"""REST endpoints of the public API ``/api/v1/``, thin over the actions.

Each view reads its input (path, query string, JSON or multipart body), calls one action of
``apps.api.services.actions`` and answers JSON. Long operations answer 202 with the
operation; ``GET /operations/<id>`` follows it.
"""

from django.http import HttpRequest, HttpResponse
from django.utils.http import content_disposition_header

from apps.api.services import serialize
from apps.api.services.actions import access as access_actions
from apps.api.services.actions import (
    configs,
    git,
    images,
    instances,
    lifecycle,
    packs,
    reads,
    shares,
    topology,
)
from apps.api.services.actions import hosts as host_actions
from apps.api.services.actions import labs as lab_actions
from apps.api.services.actions.me import me
from apps.api.services.actions.server_settings import get_settings
from apps.api.services.actions.ssh import all_ssh, lab_ssh
from apps.api.services.errors import BadRequest
from apps.api.views.base import (
    CONFIG_BODY_LIMIT,
    IMPORT_BODY_LIMIT,
    ApiView,
    ok,
    paginate,
)


def _form_body(view: ApiView) -> tuple[dict, object]:
    """Return the values and the ``file`` of a multipart body, or the JSON object and None."""
    request = view.request
    if request.content_type == "multipart/form-data":
        return {key: request.POST.get(key) for key in request.POST}, request.FILES.get("file")
    return view.json(), None


class MeView(ApiView):
    """``GET /me``: the user and the token."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return who the token acts as."""
        return ok(me(self.caller))


class SettingsView(ApiView):
    """``GET /settings``: the server settings, administrators; secrets only as set or not."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the groups of settings."""
        return ok(get_settings(self.caller))


class HostListView(ApiView):
    """``GET /hosts`` and ``POST /hosts`` (register a host, administrators)."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the hosts the caller may pick (in full for administrators)."""
        return ok({"results": host_actions.list_hosts(self.caller)})

    def post(self, request: HttpRequest) -> HttpResponse:
        """Register a host; the answer holds its enrollment token, shown this once."""
        return ok(host_actions.create(self.caller, self.json()), 201)


class HostDetailView(ApiView):
    """``GET``, ``PATCH`` and ``DELETE /hosts/<id>`` (changes: administrators)."""

    http_method_names = ["get", "patch", "delete"]

    def get(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Return one host."""
        return ok(host_actions.get_host(self.caller, host_id))

    def patch(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Change its settings."""
        return ok(host_actions.update(self.caller, host_id, self.json()))

    def delete(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Delete it (409 while labs are assigned to it)."""
        return ok(host_actions.delete(self.caller, host_id))


class HostMaintenanceView(ApiView):
    """``POST /hosts/<id>/maintenance`` (administrators): ``{"maintenance": true}``."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Put the host in maintenance or end it."""
        return ok(host_actions.maintenance(self.caller, host_id, self.json()))


class HostRefreshView(ApiView):
    """``POST /hosts/<id>/refresh`` (administrators): a fresh report of its daemon."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Queue the check; 202 with the operation."""
        return ok(host_actions.refresh_host(self.caller, host_id), 202)


class HostPruneView(ApiView):
    """``POST /hosts/<id>/prune`` (administrators): ``{"types": [...]}``."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Queue the prune."""
        return ok(host_actions.prune(self.caller, host_id, self.json()), 202)


class ImageListView(ApiView):
    """``GET /images``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the image library as the caller sees it."""
        return ok({"results": images.list_images(self.caller)})


class ImagePullView(ApiView):
    """``POST /images/pull`` (administrators)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> HttpResponse:
        """Start the pull."""
        return ok(images.pull_image(self.caller, self.json()), 202)


class LabListView(ApiView):
    """``GET /labs`` (paginated, the lab list filters) and ``POST /labs`` (create)."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return one page of the labs the caller can read."""
        labs, row = lab_actions.list_labs(self.caller, request.GET)
        return ok(paginate(request, labs, row))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Create a draft lab."""
        return ok(lab_actions.create(self.caller, self.json()), 201)


class LabImportView(ApiView):
    """``POST /labs/import``: multipart ``file`` (``.clab.yml`` or zip) or JSON ``text``."""

    http_method_names = ["post"]
    body_limit = IMPORT_BODY_LIMIT

    def post(self, request: HttpRequest) -> HttpResponse:
        """Import the topology as a new draft lab."""
        data, upload = _form_body(self)
        return ok(lab_actions.import_(self.caller, data, upload), 201)


class LabImportIntoView(ApiView):
    """``POST /labs/<id>/import``: a file into the lab, as the Import of its menu; ``dry_run``
    answers what it would change."""

    http_method_names = ["post"]
    body_limit = IMPORT_BODY_LIMIT

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Import the file into the lab (or preview it)."""
        data, upload = _form_body(self)
        return ok(lab_actions.import_into(self.caller, lab_id, data, upload))


class LabDetailView(ApiView):
    """``GET``, ``PATCH``, ``DELETE /labs/<id>``."""

    http_method_names = ["get", "patch", "delete"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the lab."""
        return ok(lab_actions.get_lab(self.caller, lab_id))

    def patch(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Change its settings."""
        return ok(lab_actions.update(self.caller, lab_id, self.json()))

    def delete(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Delete it (or queue its deletion while its host cleans up); ``?forget=1``: without
        its host, which is not online."""
        forget = request.GET.get("forget") in ("1", "true")
        result = lab_actions.delete(self.caller, lab_id, forget=forget)
        return ok(result, 200 if result["deleted"] else 202)


class LabDuplicateView(ApiView):
    """``POST /labs/<id>/duplicate``: ``{"name", "host"}`` (both optional)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Create the copy."""
        return ok(lab_actions.duplicate(self.caller, lab_id, self.json(required=False)), 201)


class LabExportView(ApiView):
    """``GET /labs/<id>/export``: the Export zip."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the zip as an attachment."""
        name, data = lab_actions.export(self.caller, lab_id)
        response = HttpResponse(data, content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{name}.zip"'
        return response


class LabClabYamlView(ApiView):
    """``GET /labs/<id>/clab.yml``: the generated topology file."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the file."""
        name, text = lab_actions.clab_yaml(self.caller, lab_id)
        response = HttpResponse(text, content_type="application/yaml; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{name}.clab.yml"'
        return response


class LabSshConfigView(ApiView):
    """``GET /labs/<id>/ssh-config``: the SSH client file of the lab (read access)."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the file, as text."""
        response = HttpResponse(
            lab_ssh(self.caller, lab_id), content_type="text/plain; charset=utf-8"
        )
        response["Content-Disposition"] = f'attachment; filename="lab-{lab_id}.conf"'
        return response


class SshConfigView(ApiView):
    """``GET /ssh-config``: the SSH client file of every lab the caller can read."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the file, as text."""
        response = HttpResponse(all_ssh(self.caller), content_type="text/plain; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="all.conf"'
        return response


class TopologyView(ApiView):
    """``GET`` and ``PUT /labs/<id>/topology`` (the studio payload)."""

    http_method_names = ["get", "put"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the stored topology."""
        return ok(topology.get(self.caller, lab_id))

    def put(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Save a payload, version checked."""
        return ok(topology.save(self.caller, lab_id, self.json()))


def _expected(request: HttpRequest) -> dict:
    """Return ``{"expected_version": n}`` from the query string of a ``DELETE`` (or nothing)."""
    raw = request.GET.get("expected_version")
    if raw in (None, ""):
        return {}
    try:
        return {"expected_version": int(raw)}
    except ValueError:
        raise BadRequest("expected_version must be an integer.") from None


class NodeListView(ApiView):
    """``POST /labs/<id>/nodes``: add a node of a template (``template``, ``name``...)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Add the node; 201 with what changed and the new ``topology_version``."""
        return ok(topology.add_node(self.caller, lab_id, self.json()), 201)


class NodeView(ApiView):
    """``PATCH /labs/<id>/nodes/<node>`` (``fields``) and ``DELETE`` (with its links)."""

    http_method_names = ["patch", "delete"]

    def patch(self, request: HttpRequest, lab_id: int, node: str) -> HttpResponse:
        """Change fields of the node."""
        return ok(topology.set_node(self.caller, lab_id, {**self.json(), "node": node}))

    def delete(self, request: HttpRequest, lab_id: int, node: str) -> HttpResponse:
        """Remove the node, its links, forwards and volumes (``?expected_version=``)."""
        args = {**_expected(request), "node": node}
        return ok(topology.remove_node(self.caller, lab_id, args))


class LinkListView(ApiView):
    """``POST /labs/<id>/links`` (add) and ``DELETE /labs/<id>/links?a_node=&b_node=``
    (remove the link between two nodes, ``a_interface`` and ``b_interface`` when several)."""

    http_method_names = ["post", "delete"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Add the link; each interface defaults to the first free one of its node."""
        return ok(topology.add_link(self.caller, lab_id, self.json()), 201)

    def delete(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Remove the one link the query names."""
        keys = ("a_node", "b_node", "a_interface", "b_interface")
        args = {key: request.GET[key] for key in keys if request.GET.get(key)}
        return ok(topology.remove_link(self.caller, lab_id, {**args, **_expected(request)}))


class LinkView(ApiView):
    """``DELETE /labs/<id>/links/<link>``: remove a link by its id."""

    http_method_names = ["delete"]

    def delete(self, request: HttpRequest, lab_id: int, link: int) -> HttpResponse:
        """Remove the link (``?expected_version=``)."""
        args = {**_expected(request), "link": link}
        return ok(topology.remove_link(self.caller, lab_id, args))


class ValidateView(ApiView):
    """``POST /labs/<id>/validate``: a payload, or no body for the stored topology."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the validation result; nothing is written."""
        data = self.json(required=False)
        return ok(topology.check(self.caller, lab_id, data or None))


class LabActionView(ApiView):
    """``POST /labs/<id>/start|stop|pause|resume|apply|force-stop|refresh``, and
    ``continue|cancel`` (the answers to an operation waiting after a failed extraction)."""

    http_method_names = ["post"]
    action = ""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Queue the action; 202 with the operation."""
        data = self.json(required=False)
        match self.action:
            case "start":
                result = lifecycle.start(self.caller, lab_id, data)
            case "stop":
                result = lifecycle.stop(self.caller, lab_id, data)
            case "pause":
                result = lifecycle.pause(self.caller, lab_id, data)
            case "resume":
                result = lifecycle.resume(self.caller, lab_id)
            case "apply":
                result = lifecycle.apply(self.caller, lab_id, data)
            case "force-stop":
                result = lifecycle.force_stop(self.caller, lab_id)
            case "refresh":
                result = lifecycle.refresh(self.caller, lab_id)
            case "continue":
                result = lifecycle.continue_without_configs(self.caller, lab_id)
            case "cancel":
                # Nothing is queued: the operation ends now.
                return ok(lifecycle.cancel_after_extraction(self.caller, lab_id))
            case _:
                raise BadRequest("Unknown action.")
        return ok(result, 202)


class NodeActionView(ApiView):
    """``POST /labs/<id>/nodes/<node>/restart|stop|start``: one node of the lab."""

    http_method_names = ["post"]
    action = ""

    def post(self, request: HttpRequest, lab_id: int, node: str) -> HttpResponse:
        """Queue the action on the node; 202 with the operation."""
        data = self.json(required=False)
        return ok(lifecycle.node_action(self.caller, lab_id, node, self.action, data), 202)


class NodesActionView(ApiView):
    """``POST /labs/<id>/node-actions``: ``{"action", "nodes", ...}`` on several nodes at once."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Queue the action on the nodes; 202 with the operation."""
        return ok(lifecycle.nodes_action(self.caller, lab_id, self.json()), 202)


class NodeLoginView(ApiView):
    """``PUT /labs/<id>/nodes/<node>/login``: ``{"username", "password"}``, any lab state."""

    http_method_names = ["put"]

    def put(self, request: HttpRequest, lab_id: int, node: str) -> HttpResponse:
        """Save the login of the node; the password is not returned."""
        return ok(access_actions.set_node_login(self.caller, lab_id, node, self.json()))


class InstanceLoginView(ApiView):
    """``PUT /labs/<id>/instances/<instance>/login``: ``{"username", "password"}``."""

    http_method_names = ["put"]

    def put(self, request: HttpRequest, lab_id: int, instance: str) -> HttpResponse:
        """Save the login shown for the instance; the password is not returned."""
        return ok(access_actions.set_instance_login(self.caller, lab_id, instance, self.json()))


class LabExecView(ApiView):
    """``POST /labs/<id>/exec``: run commands on nodes; 202 with the operation."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Queue the commands; the outputs come with the operation once it ended."""
        return ok(lifecycle.exec_nodes(self.caller, lab_id, self.json()), 202)


class LabMetricsView(ApiView):
    """``GET /labs/<id>/metrics?range=1h|24h|7d|custom&from=&to=``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the CPU and memory series of the nodes."""
        response = ok(lab_actions.metrics(self.caller, lab_id, request.GET))
        response["Cache-Control"] = "no-store"
        return response


class LabStateView(ApiView):
    """``GET /labs/<id>/state``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the live state."""
        response = ok(lifecycle.state(self.caller, lab_id))
        response["Cache-Control"] = "no-store"
        return response


class LabAccessView(ApiView):
    """``GET /labs/<id>/access``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the rules with their access strings and the node logins."""
        return ok(access_actions.get(self.caller, lab_id))


class ForwardListView(ApiView):
    """``GET`` and ``POST /labs/<id>/forwards``."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the rules."""
        return ok({"results": access_actions.get(self.caller, lab_id)["forwards"]})

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Add a rule."""
        return ok(access_actions.add_forward(self.caller, lab_id, self.json()), 201)


class ForwardDiscardView(ApiView):
    """``POST /labs/<id>/forwards/discard`` (every pending change) and
    ``POST /labs/<id>/forwards/<forward_id>/discard`` (one)."""

    http_method_names = ["post"]

    def post(
        self, request: HttpRequest, lab_id: int, forward_id: int | None = None
    ) -> HttpResponse:
        """Put the pending rule changes back as they are deployed."""
        if forward_id is None:
            return ok(access_actions.discard_forwards(self.caller, lab_id))
        return ok(access_actions.discard_forward(self.caller, lab_id, forward_id))


class ForwardDetailView(ApiView):
    """``PATCH`` (``{"web": ...}``) and ``DELETE /labs/<id>/forwards/<forward_id>``."""

    http_method_names = ["patch", "delete"]

    def patch(self, request: HttpRequest, lab_id: int, forward_id: int) -> HttpResponse:
        """Change whether the rule is a web app of the lab gateway."""
        web = self.json().get("web")
        return ok(access_actions.set_forward_web(self.caller, lab_id, forward_id, web))

    def delete(self, request: HttpRequest, lab_id: int, forward_id: int) -> HttpResponse:
        """Remove the rule (pending on a deployed lab)."""
        return ok(access_actions.remove_forward(self.caller, lab_id, forward_id))


class ConfigListView(ApiView):
    """``GET /labs/<id>/configs``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the saved versions of each router and firewall."""
        return ok(configs.list_configs(self.caller, lab_id))


class NodeConfigUploadView(ApiView):
    """``POST /labs/<id>/nodes/<node>/configs``: multipart ``file`` or JSON ``content``."""

    http_method_names = ["post"]
    body_limit = CONFIG_BODY_LIMIT

    def post(self, request: HttpRequest, lab_id: int, node: str) -> HttpResponse:
        """Save the file as the next version."""
        data, upload = _form_body(self)
        result = configs.upload_config(self.caller, lab_id, node, data, upload)
        return ok(result, 201 if result["created"] else 200)


class NodeConfigDiffView(ApiView):
    """``GET /labs/<id>/nodes/<node>/configs/diff?old=&new=`` (version numbers or ``latest``)."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int, node: str) -> HttpResponse:
        """Return the two versions and the unified diff from ``old`` to ``new``."""
        old, new = request.GET.get("old") or None, request.GET.get("new") or "latest"
        return ok(configs.diff_configs(self.caller, lab_id, node, old, new))


class ConfigZipView(ApiView):
    """``GET /labs/<id>/configs/zip``: the latest version of every node."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the zip as an attachment."""
        name, data = configs.configs_zip(self.caller, lab_id)
        response = HttpResponse(data, content_type="application/zip")
        response["Content-Disposition"] = content_disposition_header(True, f"{name}-configs.zip")
        return response


class NodeConfigView(ApiView):
    """``GET`` and ``DELETE /labs/<id>/nodes/<node>/configs/<version>`` (a number or ``latest``)."""

    http_method_names = ["get", "delete"]

    def get(self, request: HttpRequest, lab_id: int, node: str, version: str) -> HttpResponse:
        """Return the version with its text."""
        return ok(configs.get_config(self.caller, lab_id, node, version))

    def delete(self, request: HttpRequest, lab_id: int, node: str, version: str) -> HttpResponse:
        """Delete the version and its file."""
        return ok(configs.delete_config(self.caller, lab_id, node, version))


class NodeConfigActionView(ApiView):
    """``POST /labs/<id>/nodes/<node>/configs/<version>/pin|ascii-copy``."""

    http_method_names = ["post"]
    action = ""

    def post(self, request: HttpRequest, lab_id: int, node: str, version: str) -> HttpResponse:
        """Pin or unpin the version, or save its ASCII copy."""
        if self.action == "pin":
            return ok(
                configs.pin_config(self.caller, lab_id, node, version, self.json(required=False))
            )
        return ok(configs.ascii_copy(self.caller, lab_id, node, version))


class NodeStartupView(ApiView):
    """``PUT /labs/<id>/nodes/<node>/startup``: ``{"startup": "latest|template|<version>"}``."""

    http_method_names = ["put"]

    def put(self, request: HttpRequest, lab_id: int, node: str) -> HttpResponse:
        """Choose what the node boots with at the next start."""
        return ok(configs.set_startup(self.caller, lab_id, node, self.json()))


class ConfigResetView(ApiView):
    """``POST /labs/<id>/configs/reset``: every node boots with its template default."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Reset the startup choice of every node."""
        return ok(configs.reset_startup(self.caller, lab_id))


class ExtractView(ApiView):
    """``POST /labs/<id>/extract``: ``{"node", "comment"}`` (both optional)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Queue the extraction."""
        return ok(configs.extract(self.caller, lab_id, self.json(required=False)), 202)


class GitStatusView(ApiView):
    """``GET /labs/<id>/git`` (``?fetch=1`` refreshes a stale status)."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the Git status."""
        fetch = request.GET.get("fetch") in ("1", "true")
        return ok(git.status(self.caller, lab_id, fetch=fetch))


class GitActionView(ApiView):
    """``POST /labs/<id>/git/commit|push|pull``."""

    http_method_names = ["post"]
    action = ""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Start the Git operation; 202 with the operation."""
        data = self.json(required=False)
        match self.action:
            case "commit":
                result = git.commit(self.caller, lab_id, data)
            case "push":
                result = git.push(self.caller, lab_id)
            case "pull":
                result = git.pull(self.caller, lab_id, data)
            case _:
                raise BadRequest("Unknown action.")
        return ok(result, 202)


class OperationView(ApiView):
    """``GET /operations/<id>`` (``?log_lines=`` up to 2000, default 200)."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, operation_id: int) -> HttpResponse:
        """Return the operation, its steps and its last log lines."""
        try:
            tail = min(2000, max(0, int(request.GET.get("log_lines", 200))))
        except ValueError:
            raise BadRequest("log_lines must be an integer.") from None
        response = ok(lifecycle.get_operation(self.caller, operation_id, log_tail=tail))
        response["Cache-Control"] = "no-store"
        return response


class OperationListView(ApiView):
    """``GET /operations`` (administrators, paginated): the Activity page filters ``q``,
    ``target``, ``kind``, ``result``, ``user``, ``period``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return one page of the operations, newest first."""
        rows = lifecycle.activity_rows(self.caller, request.GET)
        return ok(paginate(request, rows, serialize.operation_row))


class LabOperationsView(ApiView):
    """``GET /labs/<id>/operations`` (paginated, newest first)."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return one page of the activity of the lab."""
        rows = lifecycle.lab_operation_rows(self.caller, lab_id)
        return ok(paginate(request, rows, serialize.operation_row))


class SharesView(ApiView):
    """``GET``, ``PUT`` (replace all) and ``POST`` (add one) ``/labs/<id>/shares``."""

    http_method_names = ["get", "put", "post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Share the lab with a user or a team (admin access on the lab); 201."""
        return ok(shares.add(self.caller, lab_id, self.json()), 201)

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the shares."""
        return ok(shares.get(self.caller, lab_id))

    def put(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Replace the shares (admin access on the lab)."""
        return ok(shares.put(self.caller, lab_id, self.json()))


class ShareView(ApiView):
    """``PATCH /labs/<id>/shares/<share_id>`` (``access``) and ``DELETE``."""

    http_method_names = ["patch", "delete"]

    def patch(self, request: HttpRequest, lab_id: int, share_id: int) -> HttpResponse:
        """Change the access the share gives."""
        return ok(shares.set_access(self.caller, lab_id, share_id, self.json()))

    def delete(self, request: HttpRequest, lab_id: int, share_id: int) -> HttpResponse:
        """Remove the share."""
        return ok(shares.remove(self.caller, lab_id, share_id))


class ShareEveryoneView(ApiView):
    """``PUT /labs/<id>/shares/everyone``: ``{"everyone_access": "read"|"write"|"admin"|null}``."""

    http_method_names = ["put"]

    def put(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Open the lab to everyone at a level, or to the listed users and teams only."""
        return ok(shares.set_everyone(self.caller, lab_id, self.json()))


class InstanceListView(ApiView):
    """``GET /labs/<id>/instances``: the stack instances with their provisioning state;
    ``POST``: drop an instance of a stack (``stack``, ``name``), as the studio does."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the instances."""
        return ok(instances.list_instances(self.caller, lab_id))

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Add the instance and its members to the topology; 201."""
        return ok(topology.add_instance(self.caller, lab_id, self.json()), 201)


class InstanceView(ApiView):
    """``GET /labs/<id>/instances/<instance>`` (a name or an id); ``DELETE``: remove it from
    the topology with its members."""

    http_method_names = ["get", "delete"]

    def get(self, request: HttpRequest, lab_id: int, instance: str) -> HttpResponse:
        """Return one instance."""
        return ok(instances.get_instance(self.caller, lab_id, instance))

    def delete(self, request: HttpRequest, lab_id: int, instance: str) -> HttpResponse:
        """Remove the instance, its members, their links, forwards and volumes."""
        args = {**_expected(request), "instance": instance}
        return ok(topology.remove_instance(self.caller, lab_id, args))


class InstanceActionView(ApiView):
    """``POST /labs/<id>/instances/<instance>/provision|reset``: 202 with the operation;
    ``.../forget``: 200 with the names of the kept values forgotten."""

    http_method_names = ["post"]
    action = ""

    def post(self, request: HttpRequest, lab_id: int, instance: str) -> HttpResponse:
        """Provision the tool, or put it back to its start state."""
        if self.action == "provision":
            return ok(instances.provision(self.caller, lab_id, instance), 202)
        if self.action == "forget":
            return ok(instances.forget(self.caller, lab_id, instance))
        return ok(instances.reset(self.caller, lab_id, instance), 202)


class InstanceSettingsView(ApiView):
    """``PUT /labs/<id>/instances/<instance>/settings``."""

    http_method_names = ["put"]

    def put(self, request: HttpRequest, lab_id: int, instance: str) -> HttpResponse:
        """Keep the settings of the instance."""
        return ok(instances.set_settings(self.caller, lab_id, instance, self.json()))


class LabPacksView(ApiView):
    """``GET``, ``PUT /labs/<id>/packs``: the packs of the lab."""

    http_method_names = ["get", "put"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """The packs of the lab in order, with their version and the instances they reach."""
        return ok(instances.lab_packs(self.caller, lab_id))

    def put(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Choose the packs of the lab (``packs``: ids in the order they run)."""
        return ok(instances.set_lab_packs(self.caller, lab_id, self.json()))


class LabPacksApplyView(ApiView):
    """``POST /labs/<id>/packs/apply``: Apply the packs; 202 with the first provisioning."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Queue the provisioning of the instances the packs of the lab reach."""
        return ok(instances.apply_lab_packs(self.caller, lab_id), status=202)


class LabPackView(ApiView):
    """``POST /labs/<id>/packs/<pack_id>/add|remove|up|down|include|exclude|pin|update``."""

    http_method_names = ["post"]
    action = ""

    def post(self, request: HttpRequest, lab_id: int, pack_id: int) -> HttpResponse:
        """Change the packs of the lab."""
        data = self.json(required=False)
        return ok(instances.lab_pack_action(self.caller, lab_id, pack_id, self.action, data))


class PackRefsView(ApiView):
    """``POST /labs/<id>/packs/<pack_id>/refs``: the branches and tags of its repository."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int, pack_id: int) -> HttpResponse:
        """Read the repository of the pack again."""
        return ok(instances.pack_refs(self.caller, lab_id, pack_id))


class NodeLogsView(ApiView):
    """``POST /labs/<id>/nodes/<node>/logs``: ``{"lines"}``; 202 with the read request."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int, node: str) -> HttpResponse:
        """Ask the daemon for the log of the container."""
        return ok(reads.logs(self.caller, lab_id, node, self.json(required=False)), 202)


class VolumeClearView(ApiView):
    """``POST /labs/<id>/volumes/<volume_id>/clear``: 202 with the operation."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, lab_id: int, volume_id: int) -> HttpResponse:
        """Queue the clear of the volume."""
        return ok(lifecycle.clear_volume(self.caller, lab_id, volume_id), 202)


class VolumeReadView(ApiView):
    """``POST /labs/<id>/volumes/<volume_id>/list|read``: ``{"path"}``; 202 with the request."""

    http_method_names = ["post"]
    file = False

    def post(self, request: HttpRequest, lab_id: int, volume_id: int) -> HttpResponse:
        """Ask the daemon for a folder, or for a file."""
        data = self.json(required=False)
        return ok(reads.volume(self.caller, lab_id, volume_id, data, file=self.file), 202)


class ReadResultView(ApiView):
    """``GET /labs/<id>/reads/<operation_id>?kind=logs|volume&wait=<seconds>``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int, operation_id: int) -> HttpResponse:
        """Return where the read request stands."""
        try:
            wait = float(request.GET.get("wait") or 0)
        except ValueError:
            raise BadRequest("wait must be a number of seconds.") from None
        kind = request.GET.get("kind") or "logs"
        response = ok(reads.result(self.caller, lab_id, operation_id, kind, wait=wait))
        response["Cache-Control"] = "no-store"
        return response


class ReadDownloadView(ApiView):
    """``GET /labs/<id>/reads/<operation_id>/download``: the file of a finished read, once."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int, operation_id: int) -> HttpResponse:
        """Send the bytes."""
        name, data = reads.take_file(self.caller, lab_id, operation_id)
        response = HttpResponse(data, content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition_header(True, name)
        response["Cache-Control"] = "no-store"
        return response


class StackListView(ApiView):
    """``GET /stacks`` (administrators): ``?q=`` and ``?state=enabled|disabled``;
    ``POST``: create a stack from its definition text and steps."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the stacks."""
        query, state = request.GET.get("q", ""), request.GET.get("state", "")
        return ok(packs.list_stacks(self.caller, query, state))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Create a stack: 201 with it."""
        return ok(packs.save_stack(self.caller, self.json()), 201)


class StackView(ApiView):
    """``GET``, ``PUT`` and ``DELETE /stacks/<id>``."""

    http_method_names = ["get", "put", "delete"]

    def get(self, request: HttpRequest, stack_id: int) -> HttpResponse:
        """Return one stack."""
        return ok(packs.get_stack(self.caller, stack_id))

    def put(self, request: HttpRequest, stack_id: int) -> HttpResponse:
        """Change a stack: its definition text, steps and the identity fields given."""
        return ok(packs.save_stack(self.caller, self.json(), stack_id))

    def delete(self, request: HttpRequest, stack_id: int) -> HttpResponse:
        """Delete a stack no lab uses."""
        return ok(packs.delete_stack(self.caller, stack_id))


class StackEnabledView(ApiView):
    """``PUT /stacks/<id>/enabled``: ``{"enabled": true}``."""

    http_method_names = ["put"]

    def put(self, request: HttpRequest, stack_id: int) -> HttpResponse:
        """Show or hide the stack in the studio palette."""
        return ok(packs.set_stack_enabled(self.caller, stack_id, self.json()))


class PackListView(ApiView):
    """``GET`` and ``POST /packs`` (administrators)."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the packs; ``?stack=<slug>`` narrows them."""
        return ok(packs.list_packs(self.caller, request.GET.get("stack", "")))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Create a pack."""
        return ok(packs.save_pack(self.caller, self.json()), 201)


class PackView(ApiView):
    """``GET``, ``PUT`` and ``DELETE /packs/<id>``."""

    http_method_names = ["get", "put", "delete"]

    def get(self, request: HttpRequest, pack_id: int) -> HttpResponse:
        """Return the pack with its files."""
        return ok(packs.get_pack(self.caller, pack_id))

    def put(self, request: HttpRequest, pack_id: int) -> HttpResponse:
        """Change a pack that is not read from Git."""
        return ok(packs.save_pack(self.caller, self.json(), pack_id))

    def delete(self, request: HttpRequest, pack_id: int) -> HttpResponse:
        """Delete a pack no stack or lab applies."""
        return ok(packs.delete_pack(self.caller, pack_id))


class PackFileListView(ApiView):
    """``POST /packs/<id>/files``: multipart ``file`` or JSON ``content``."""

    http_method_names = ["post"]
    body_limit = CONFIG_BODY_LIMIT

    def post(self, request: HttpRequest, pack_id: int) -> HttpResponse:
        """Add a file to the pack, or replace the one of the same name."""
        uploads = (
            request.FILES.getlist("file") if request.content_type == "multipart/form-data" else []
        )
        if len(uploads) > 1:
            return ok(packs.put_pack_files(self.caller, pack_id, uploads))
        data, upload = _form_body(self)
        result = packs.put_pack_file(self.caller, pack_id, data, upload)
        return ok(result, 201 if result["created"] else 200)


class PackFileView(ApiView):
    """``GET`` (the bytes) and ``DELETE /packs/<id>/files/<file_id>``."""

    http_method_names = ["get", "delete"]

    def get(self, request: HttpRequest, pack_id: int, file_id: int) -> HttpResponse:
        """Send the file."""
        name, data = packs.get_pack_file(self.caller, pack_id, file_id)
        response = HttpResponse(data, content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition_header(True, name)
        return response

    def delete(self, request: HttpRequest, pack_id: int, file_id: int) -> HttpResponse:
        """Remove the file."""
        return ok(packs.delete_pack_file(self.caller, pack_id, file_id))


class PackActionView(ApiView):
    """``POST /packs/<id>/read-version|move-to-git``."""

    http_method_names = ["post"]
    action = ""

    def post(self, request: HttpRequest, pack_id: int) -> HttpResponse:
        """Read one more version of a Git pack, or attach a pack to a Git source."""
        data = self.json(required=False)
        if self.action == "read-version":
            return ok(packs.read_pack_version(self.caller, pack_id, data))
        return ok(packs.move_pack_to_git(self.caller, pack_id, data))


class PackSourceListView(ApiView):
    """``GET``, ``POST /pack-sources``: the Git sources of packs, no credential."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the sources."""
        return ok(packs.list_sources(self.caller))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Add a source; the token is taken, never returned."""
        return ok(packs.create_source(self.caller, self.json()), 201)


class PackSourceView(ApiView):
    """``GET``, ``PATCH``, ``DELETE /pack-sources/<id>``."""

    http_method_names = ["get", "patch", "delete"]

    def get(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Return the source, no credential."""
        return ok(packs.get_source(self.caller, source_id))

    def patch(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Change the fields given, then read the source again."""
        return ok(packs.update_source(self.caller, source_id, self.json()))

    def delete(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Delete the source and its cache."""
        return ok(packs.delete_source(self.caller, source_id))


class PackSourceRefreshView(ApiView):
    """``POST /pack-sources/<id>/refresh``: the branches and tags, read again."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Read the repository again."""
        return ok(packs.refresh_source(self.caller, source_id))


class PackSourceFoldersView(ApiView):
    """``GET /pack-sources/<id>/folders?ref=``: the folders that are not a pack yet."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """List the folders that hold a ``pack.json``."""
        return ok(packs.source_folders(self.caller, source_id, request.GET.get("ref", "")))


class PackSourcePackView(ApiView):
    """``POST /pack-sources/<id>/packs``: ``{"folder", "ref"}``."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Add a folder of the source as a pack."""
        return ok(packs.add_source_pack(self.caller, source_id, self.json()), 201)
