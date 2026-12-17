"""Helpers shared by the lab views: tabs, the lab page context, the redirects after a save."""

from django.conf import settings
from django.db.models import Max, Prefetch
from django.http import HttpRequest
from django.urls import reverse

from apps.accounts.roles import Role
from apps.core.htmx import end_with_reload
from apps.core.mixins import user_has_role
from apps.core.tables import Table
from apps.gateway.services.display import lab_gateways
from apps.gateway.services.ssh import lab_ssh_commands
from apps.gitsync.views.context import lab_remote, packs_tab_context, settings_panel_context
from apps.hosts.metrics.services import DEFAULT_RANGE, RANGES, lab_usage
from apps.hosts.models import Host, NodeSample
from apps.labs.forms import LabNetworkForm, LabSettingsForm, ShareAddForm, ShareModeForm
from apps.labs.forms.share import EVERYONE, SELECTED
from apps.labs.models import Lab, LabShare, Node, NodeVolume, PortForward
from apps.labs.services import netmap
from apps.labs.services.access import Access, is_administrator, satisfies
from apps.labs.services.clab import render_clab_yaml, startup_file_paths
from apps.labs.services.forwards import effect_text, forward_label
from apps.labs.services.hand_run import hand_run_callout
from apps.labs.services.labs import can_manage_shares, share_candidates, share_rows
from apps.labs.services.readiness import ready_summary
from apps.labs.services.stacks import forward_access, grouped_by_stack, is_web
from apps.labs.views.configs_tab import configs_context, extract_blocker
from apps.labs.views.list import CREATOR_ROLES
from apps.operations.config_results import ASKS_ON_FAILURE, FAILED_OPTION
from apps.operations.models import HOLDS_LAB, Job, Operation
from apps.operations.services import active_operation
from apps.operations.services.activity import lab_operations, log_lines, operation_steps
from apps.operations.services.labs import RESTARTABLE, is_automatic
from apps.operations.services.redeploy import NOTIFIED_OPTION
from apps.operations.services.volumes import deletion_replaces, on_host
from apps.operations.views.common import PAGE_SIZE
from apps.terminals.services.sessions import console_method, node_blocker

#: Tabs of the lab page, in display order. Map is the default tab.
TABS = (
    ("map", "Map"),
    ("nodes", "Nodes"),
    ("topology", "Topology"),
    ("access", "Access"),
    ("configs", "Configurations"),
    ("packs", "Packs"),
    ("activity", "Activity"),
    ("settings", "Settings"),
)
DEFAULT_TAB = "map"


def selected_tab(request: HttpRequest) -> str:
    """Return the tab asked for in ``?tab=``, or the default one."""
    tab = request.GET.get("tab", "")
    return tab if tab in dict(TABS) else DEFAULT_TAB


def posted(request: HttpRequest, *, lists: tuple = (), flags: tuple = ()) -> dict:
    """Read a form post into the dict a CRUD service takes (``labs.services.crud``).

    ``lists`` are the multi-value fields (a list each), ``flags`` the checkboxes (a boolean
    each: ticked when the field is posted).
    """
    data = {key: value for key, value in request.POST.items() if key not in lists}
    for key in lists:
        data[key] = request.POST.getlist(key)
    for key in flags:
        data[key] = key in request.POST
    return data


def lab_url(lab: Lab, tab: str = "") -> str:
    """Return the URL of the page of ``lab``, on ``tab`` when given."""
    url = reverse("labs:detail", args=[lab.pk])
    return f"{url}?tab={tab}" if tab else url


#: Go to ``url`` with a success ``message`` (``HX-Redirect`` for HTMX).
done = end_with_reload


def node_rows(lab: Lab) -> list:
    """Return the nodes of the Nodes tab with their template, volumes, forwards and configs.

    Each shown forward carries ``access``, its ready-to-copy access string, and each
    node ``terminal_blocker``, why its Terminal button is off ("" when it opens), with
    ``console_method`` and ``console_blocker`` for its Console button (none when the method is
    empty).
    """
    nodes = (
        lab.nodes.select_related("template", "startup_version", "stack__stack")
        .prefetch_related(
            # The access string of a rule names the service of its port (forward_service).
            "template__services",
            Prefetch(
                "volumes",
                queryset=NodeVolume.objects.exclude(status=NodeVolume.Status.REMOVE_PENDING),
            ),
            Prefetch(
                "port_forwards",
                queryset=PortForward.objects.exclude(
                    status=PortForward.Status.PENDING_REMOVE
                ).order_by("host_port"),
            ),
        )
        .annotate(latest_version=Max("configs__version"))
        .order_by("name")
    )
    address = lab.host.shown_address
    nodes = list(nodes)
    for node in nodes:
        for forward in node.port_forwards.all():
            forward.access = forward_access(forward, address)
            forward.label = forward_label(forward)
        # The Terminal button of each node: why it is off.
        node.terminal_blocker = node_blocker(lab, node)
        # The Console of the node: its serial console or its CLI.
        node.console_method = console_method(node)
        node.console_blocker = node_blocker(lab, node, console=True)
    return grouped_by_stack(nodes, address)


def lab_volumes(lab: Lab):
    """Return the volumes of the apps of ``lab`` (removed ones left out), node first."""
    return (
        lab.volumes.filter(node__isnull=False)
        .exclude(status=NodeVolume.Status.REMOVE_PENDING)
        .select_related("node")
        .order_by("node__name", "name")
    )


def removed_volumes(lab: Lab):
    """Return the volumes removed from the topology but still on the host, by name.

    The Settings tab and the volume lists leave them out (``lab_volumes``), but deleting the
    lab removes them from the host too (``volumes.delete_jobs``): the delete text names them.
    """
    return on_host(lab.volumes.filter(status=NodeVolume.Status.REMOVE_PENDING)).order_by(
        "docker_name"
    )


def live_operation(lab: Lab) -> Operation | None:
    """Return the operation of the progress panel: the active one, else the failed last one.

    A failed lab shows the operation that failed, so that its log says why.
    """
    operation = active_operation(lab)
    if operation is None and lab.state == Lab.State.FAILED:
        operation = (
            Operation.objects.filter(HOLDS_LAB, lab=lab, status=Operation.Status.FAILED)
            .select_related("user")
            .order_by("-created_at", "-id")
            .first()
        )
    return operation


def head_key(lab: Lab, operation: Operation | None) -> str:
    """Return what the head of the lab page depends on, to tell when it must be redrawn.

    The state (unknown while the host is offline) and the operation of the progress panel:
    a lab started or stopped from another tab or by another user changes one of them. So does
    the "3 / 5 nodes ready" of a running lab.
    """
    state = "unknown" if lab.host_unreachable else lab.state
    summary = ready_summary(lab)
    ready = f".{summary['ready']}-{summary['total']}" if summary else ""
    return f"{state}.{operation.pk if operation else 0}{ready}"


#: Jobs after which the nodes of a lab are up: a deploy (start, Apply now) or a resume.
NODES_UP_JOBS = (Job.Type.LAB_DEPLOY, Job.Type.LAB_START_NODES)


def up_since(lab: Lab):
    """Return when the nodes of ``lab`` came up, for the Up chip, or None.

    None unless the lab runs (running or degraded) on a host that is not offline.
    The end of the last deploy or resume, not the start request: image pulls and loads
    before the deploy are not uptime. A lab with no such job (seeded) falls back to its
    last start.
    """
    if lab.state not in RESTARTABLE or lab.host_unreachable:
        return None
    finished = (
        Job.objects.filter(operation__lab=lab, type__in=NODES_UP_JOBS, status=Job.Status.SUCCEEDED)
        .order_by("-finished_at")
        .values_list("finished_at", flat=True)
        .first()
    )
    return finished or lab.last_started_at


def head_context(request: HttpRequest, lab: Lab, access: str) -> dict:
    """Return the context of the head of the lab page: state, actions and progress panel."""
    operation = live_operation(lab)
    context = {
        "head_key": head_key(lab, operation),
        "ready_summary": ready_summary(lab),
        "lab": lab,
        "up_since": up_since(lab),
        "can_write": satisfies(access, Access.WRITE),
        "can_delete": satisfies(access, Access.ADMIN),
        "node_count": lab.nodes.count(),
        "pending_forwards": lab.pending_forward_changes if lab.is_deployed else 0,
        "forward_count": lab.port_forwards.count(),
        "address": lab.host.shown_address,
        "user_is_admin": is_administrator(request.user),
        "can_create": user_has_role(request.user, CREATOR_ROLES),
        "degraded": degraded_context(lab) if lab.state == Lab.State.DEGRADED else None,
        "live_op": operation,
        "busy": operation is not None and operation.is_active,
        "failed_stop": _failed_stop(lab, operation),
        "host_online": lab.host.status == Host.Status.ONLINE,
        "head_git": lab_remote(lab),
        "hand_run": hand_run_callout(lab),
    }
    context["extract_blocker"] = extract_blocker(lab, context["busy"], context["host_online"])
    # Stop, Pause and Restart node cancel an automatic run after a start; others wait.
    context["blocks_stop"] = context["busy"] and not is_automatic(operation)
    # Delete stays open while the operation in progress only waits for an offline host: the
    # deletion replaces it (a waiting force stop).
    context["delete_busy"] = context["busy"] and not deletion_replaces(lab, operation)
    context["has_extraction"] = lab.nodes.filter(template__config_extraction=True).exists()
    if operation is not None:
        context["live_steps"] = operation_steps(operation)
        context["live_lines"] = log_lines(operation.log)
        context.update(redeploy_context(request, operation))
    return context


def _failed_stop(lab: Lab, operation: Operation | None) -> bool:
    """True when ``lab`` is failed by a stop or a pause: retry the stop, not the start."""
    return (
        lab.state == Lab.State.FAILED
        and operation is not None
        and operation.kind in (Operation.Kind.LAB_STOP, Operation.Kind.LAB_PAUSE)
    )


def redeploy_context(request: HttpRequest, operation: Operation) -> dict:
    """Return what the progress panel shows of an Apply now, a stop or a pause.

    ``extract_failed``: the nodes whose extraction failed, while the operation waits for the
    user; ``waiting_stop``: True when it is a stop or a pause.
    ``redeploy_notice``: True for a person notified of the redeploy (shared lab), who did not
    ask for it.
    """
    if operation.kind not in ASKS_ON_FAILURE:
        return {}
    options = operation.options or {}
    waiting = operation.status == Operation.Status.WAITING_USER
    notified = options.get(NOTIFIED_OPTION) or []
    return {
        "extract_failed": (options.get(FAILED_OPTION) or {}) if waiting else {},
        "waiting_stop": operation.kind != Operation.Kind.LAB_REDEPLOY,
        "redeploy_notice": operation.is_active and request.user.pk in notified,
    }


def activity_context(request: HttpRequest, lab: Lab) -> dict:
    """Return the operations of the Activity tab, one page of them."""
    # A pager only: the tab swaps itself.
    table = Table(
        request,
        id="lab-activity",
        columns=(),
        page_size=PAGE_SIZE,
        target="#tab-content",
        swap="innerHTML",
        keep=("tab",),
    )
    return {"operations": table.paginate(lab_operations(lab)), "table": table}


#: The bar over the selection of the Nodes tab: action, button, icon (views/nodes_action.py).
NODE_ACTIONS = (
    ("start", "Start…", "play"),
    ("stop", "Stop…", "stop"),
    ("restart", "Restart…", "refresh"),
    ("run", "Run command…", "terminal"),
    ("extract", "Extract configs…", "down"),
)


def lab_context(request: HttpRequest, lab: Lab, access: str, tab: str, **extra) -> dict:
    """Return the context of the lab page and of the tab ``tab``.

    On the Configurations tab, ``node_name`` (else ``?node=``) picks the node shown.
    """
    node_name = extra.pop("node_name", None)
    can_write = satisfies(access, Access.WRITE)
    context = {
        **head_context(request, lab, access),
        "tabs": TABS,
        "tab": tab,
        "tab_template": f"lab/partials/tab_{tab}.html",
    }
    if tab == "activity":
        context.update(activity_context(request, lab))
    if tab == "map":
        context["map_config"] = map_config(lab)
        context["legend"] = netmap.legend_state(lab, context["ready_summary"])
    if tab == "nodes":
        context["nodes"] = node_rows(lab)
        context["terminal_idle"] = settings.TERMINAL_IDLE_MINUTES
        # The selection and the bar of actions on several nodes.
        context["node_select"] = can_write and lab.is_deployed and bool(context["nodes"])
        context["node_actions"] = NODE_ACTIONS
        context.update(usage_context(lab))
    if tab == "topology":
        context["clab_yaml"] = render_clab_yaml(lab, startup_file_paths(lab))
    if tab == "access":
        context.update(access_context(lab))
    if tab == "configs":
        context.update(configs_context(lab, node_name or request.GET.get("node", ""), can_write))
    if tab == "packs":
        context.update(
            packs_tab_context(lab, can_write, user_has_role(request.user, [Role.ADMINISTRATOR]))
        )
    if tab == "settings":
        context.update(settings_context(request, lab, can_write))
    context.update(extra)
    return context


def usage_context(lab: Lab) -> dict:
    """Return the resource use of the nodes of ``lab``, shown while it is deployed.

    ``lab_sampled``: the host ever reported a node of the lab; without it the Nodes tab says so
    in one line instead of two empty charts.
    """
    if not lab.is_deployed:
        return {}
    return {
        "lab_usage": lab_usage(lab),
        "lab_sampled": NodeSample.objects.filter(lab=lab).exists(),
        "ranges": list(RANGES.values()),
        "default_range": DEFAULT_RANGE,
    }


def degraded_context(lab: Lab) -> dict:
    """Return what the degraded callout shows: the nodes not running, the last drift.

    ``down`` lists the nodes whose container is not running (name, container, state; the
    container name is containerlab's ``clab-<lab>-<node>``), ``refresh`` the last state
    refresh the inventory recorded, if any.
    """
    down = [
        {
            "name": node.name,
            "container": f"clab-{lab.name}-{node.name}" if node.container_id else "",
            "state": node.runtime_state,
        }
        for node in lab.nodes.exclude(runtime_state=Node.RuntimeState.RUNNING).order_by("name")
    ]
    refresh = lab.operations.filter(kind="state_refresh").order_by("-id").first()
    return {"down": down, "refresh": refresh}


def access_context(lab: Lab) -> dict:
    """Return the rules of the Access tab with their access strings."""
    address = lab.host.shown_address
    rules = lab.port_forwards.select_related("node", "node__template").prefetch_related(
        "node__template__services"
    )
    rows = []
    gateways = lab_gateways(lab)
    ssh = lab_ssh_commands(lab)
    # The address of each tool first: the forwards of the web members.
    rules = rules.select_related("node__stack__stack")
    for rule in sorted(
        rules.order_by("node__name", "node_port", "protocol"),
        key=lambda rule: not is_web(rule.node),
    ):
        command = forward_access(rule, address)
        rows.append(
            {
                "rule": rule,
                "status": rule.status,
                "access": command,
                "label": forward_label(rule),
                "gateway": gateways.get(rule.pk),
                "ssh": ssh.get(rule.pk, ""),
            }
        )
    return {
        "forwards": rows,
        "gateway_on": bool(settings.GATEWAY_DOMAIN),
        "can_add_forward": lab.nodes.filter(mgmt_on=True).exists(),
        "effect_text": effect_text(lab),
        "pending_add": PortForward.Status.PENDING_ADD,
        "pending_remove": PortForward.Status.PENDING_REMOVE,
    }


def map_config(lab: Lab) -> dict:
    """Return what ``static/js/labmap.js`` needs to draw the map of ``lab``.

    ``key`` is the ``key`` of ``map-state.json`` when the page was drawn: the map asks the page
    head and the legend to redraw (``lab-state``) when the polled one differs.
    """
    busy = active_operation(lab) is not None
    state = "unknown" if lab.host_unreachable else lab.state
    return {
        "name": lab.name,
        "mapUrl": reverse("labs:map", args=[lab.pk]),
        "stateUrl": reverse("labs:map-state", args=[lab.pk]),
        "layoutUrl": reverse("labs:map-layout", args=[lab.pk]),
        "panelUrl": reverse("labs:map-panel", args=[lab.pk]),
        "key": netmap.lab_key(state, busy, ready_summary(lab) if netmap.is_live(lab) else None),
    }


def settings_context(request: HttpRequest, lab: Lab, can_write: bool) -> dict:
    """Return the forms and shares of the Settings tab."""
    manage = can_write and can_manage_shares(request.user, lab)
    context = {
        "form": LabSettingsForm(instance=lab),
        "network_form": LabNetworkForm(instance=lab),
        "gateway": gateway(lab),
        "volumes": lab_volumes(lab),
        "removed_volumes": removed_volumes(lab),
        **shares_context(request, lab, manage),
        **settings_panel_context(lab, can_write),
    }
    return context


def shares_context(request: HttpRequest, lab: Lab, manage: bool, **extra) -> dict:
    """Return the context of the Shares panel."""
    context = {
        "lab": lab,
        "shares": share_rows(lab),
        "manage_shares": manage,
        "share_form": ShareAddForm(),
        "mode_form": ShareModeForm(
            initial={
                "mode": EVERYONE if lab.everyone_access else SELECTED,
                "everyone_access": lab.everyone_access or LabShare.Access.READ,
            },
            auto_id="share-%s",
        ),
        "access_choices": LabShare.Access.choices,
    }
    if manage:
        context["candidates"] = share_candidates(lab)
    context.update(extra)
    return context


def gateway(lab: Lab) -> str:
    """Return the gateway of the management network, or ``""`` (``Lab.mgmt_gateway``)."""
    return lab.mgmt_gateway
