"""Lab lifecycle: start, stop (destroy), pause, resume, restart a node, force stop.

One function per user action. Each one checks the access of the user and the state of
the lab, creates the ``Operation`` and its jobs, and calls ``lab.transition_to()`` where the
action starts a transition. What the daemon reports is applied by the result handlers of
``apps.operations.lab_results``, which also end the transitions.

A lab has at most one lab operation queued, running or waiting for the user: every
action locks the lab row, refuses with ``LabBusy`` while one is active, and the partial unique
index of ``Operation`` catches what would still get through.

Job payloads follow ``tests/contract/labs.json`` (the daemon refuses unknown
keys): the containerlab name of the lab is ``name`` for the lab jobs and ``lab`` for
``node.restart`` and ``config.save``; only ``lab.deploy`` carries ``lab_id``. Once a lab has
been deployed, the jobs that act on it use the name it was deployed with (the payload of its
last ``lab.deploy``), so that a rename does not lose it.
"""

import base64
import ipaddress
import logging
from collections.abc import Iterable
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.images.services.archive import archive_file
from apps.catalog.models import Image
from apps.core.edition import call
from apps.core.mixins import user_has_role
from apps.hosts.models import Host, HostImage
from apps.labs.models import Lab, Node, NodeVolume
from apps.labs.services import forwards, readiness
from apps.labs.services.access import Access, has_access
from apps.labs.services.addressing import (
    AddressingError,
    allocate_lab_subnet,
    allocate_node_address,
    lock_host,
)
from apps.labs.services.boot_files import restart_config
from apps.labs.services.clab import render_clab_yaml, startup_file_paths
from apps.labs.services.configs import boot_config, startup_content
from apps.labs.services.external import external_blocker
from apps.labs.services.hand_run import destroy_command, destroy_conflict, start_conflict
from apps.labs.services.node_options import node_credentials
from apps.labs.services.peers import link_peers
from apps.labs.services.stack_render import StackSecretsError, lab_contexts, peer_warnings
from apps.labs.services.topology import validate
from apps.labs.services.topology.validation import management_subnet
from apps.operations.models import HOLDS_LAB, Job, Operation
from apps.operations.services.deploy_files import (
    license_deploy_files,
    node_deploy_files,
    seal_yaml,
)
from apps.operations.services.images import image_entry
from apps.operations.services.jobs import cancel_held_jobs
from apps.operations.services.operations import add_jobs, create_operation
from apps.operations.services.updates import (
    PULL_ALL,
    apply_start_updates,
    lab_images,
    missing_images,
    pull_missing_images,
    update_choice,
)

logger = logging.getLogger(__name__)

#: Most validation errors named in the message of a refused start.
MAX_ERRORS_SHOWN = 3
#: Why a lab without nodes does not start (a start checks that the lab is valid).
NO_NODE = "{lab} has no node: add nodes in the studio first."
#: Lab states a start leaves from.
STARTABLE = (Lab.State.DRAFT, Lab.State.STOPPED, Lab.State.FAILED)
#: Lab states a stop with destroy leaves from.
STOPPABLE = (Lab.State.RUNNING, Lab.State.DEGRADED, Lab.State.PAUSED, Lab.State.FAILED)
#: Lab states a pause leaves from.
PAUSABLE = (Lab.State.RUNNING, Lab.State.DEGRADED)
#: Lab states in which a node can be restarted.
RESTARTABLE = (Lab.State.RUNNING, Lab.State.DEGRADED)


class LabActionRefused(Exception):
    """The action cannot run on the lab now; the message says why, for the user."""


class LabBusy(LabActionRefused):
    """Another lab operation is queued, running or waiting for the user."""


# Shared steps.


def _check_write(lab: Lab, user) -> None:
    """Refuse a user without write access on ``lab``; ``None`` is NetStudio itself."""
    if user is not None and not has_access(user, lab, Access.WRITE):
        raise PermissionDenied("Write access to the lab is needed.")


def _check_admin(lab: Lab, user) -> None:
    """Refuse a user without admin access on ``lab`` (delete it); ``None`` is NetStudio."""
    if user is not None and not has_access(user, lab, Access.ADMIN):
        raise PermissionDenied("Admin access to the lab is needed.")


def _lock(lab: Lab) -> None:
    """Lock the row of ``lab`` until the end of the transaction and refresh its state."""
    locked = Lab.objects.select_for_update().get(pk=lab.pk)
    lab.state = locked.state
    lab.cleanup_pending = locked.cleanup_pending
    lab.mgmt_subnet = locked.mgmt_subnet
    lab.mgmt_external_id = locked.mgmt_external_id


def active_operation(lab: Lab) -> Operation | None:
    """Return the lab operation of ``lab`` queued, running or waiting for the user, if any."""
    return Operation.objects.filter(
        HOLDS_LAB, lab=lab, status__in=Operation.ACTIVE_STATUSES
    ).first()


def _check_idle(lab: Lab) -> None:
    """Raise ``LabBusy`` when another lab operation is active on ``lab``."""
    current = active_operation(lab)
    if current is not None:
        raise LabBusy(
            f"{current.get_kind_display()} is in progress on {lab.name}: wait for it to end."
        )


def is_automatic(operation: Operation) -> bool:
    """True for a run NetStudio queued on its own after a start, which Stop, Pause, and Stop,
    Start and Restart node cancel: "Enable management services" and the automatic provisioning
    of a tool.

    They wait for nodes to be healthy (up to 15 minutes), so a node that never boots would hold
    the lab. A provisioning the user asked for (Provision, Apply the packs) is not one.
    """
    if operation.kind == Operation.Kind.SERVICES_ENABLE:
        return True
    options = operation.options or {}
    return (
        operation.kind == Operation.Kind.TOOL_PROVISION
        and bool(options.get("auto"))
        and not options.get("apply")
    )


def _cancel_automatic(lab: Lab, action: str) -> None:
    """Cancel the automatic run that holds ``lab`` (lab row locked), the way a stop cancels a
    start: the jobs the daemon holds are failed, so that it stops them, and the run ends
    ``cancelled``, which also ends the automatic provisioning chain."""
    current = active_operation(lab)
    if current is None or not is_automatic(current):
        return
    reason = f"Cancelled by {action}."
    cancel_held_jobs(current, reason)
    current.append_log([reason])
    current.finish(Operation.Status.CANCELLED, reason)
    logger.info("Lab %s: operation %s cancelled by %s", lab.pk, current.pk, action)


def _check_state(lab: Lab, allowed: tuple[str, ...], action: str) -> None:
    """Refuse ``action`` unless the lab is in one of the ``allowed`` states."""
    if lab.state not in allowed:
        raise LabActionRefused(f"{lab.name} is {lab.get_state_display().lower()}: cannot {action}.")


def _check_host_online(host: Host, action: str) -> None:
    """Refuse ``action`` unless the daemon of the lab host is online.

    The status is read from the database: the caller's ``host`` may be stale.
    """
    host = Host.objects.get(pk=host.pk)
    if host.status == Host.Status.ERROR and host.error_message:
        # The reason of the error (isolation that cannot work, Docker down...) is the reason
        # of the refusal.
        raise LabActionRefused(
            f"Host {host.name} is in error, cannot {action}: {host.error_message}"
        )
    if host.status != Host.Status.ONLINE:
        raise LabActionRefused(
            f"Host {host.name} is {host.get_status_display().lower()}: cannot {action}."
        )


def _create(
    kind: str,
    lab: Lab,
    user,
    jobs: list[tuple[str, dict[str, Any]]],
    options: dict[str, Any] | None = None,
) -> Operation:
    """Create the lab operation; the partial unique index turns a race into ``LabBusy``."""
    try:
        with transaction.atomic():
            operation = create_operation(
                kind, host=lab.host, lab=lab, user=user, jobs=jobs, options=options
            )
    except IntegrityError as exc:
        raise LabBusy(f"Another operation is in progress on {lab.name}.") from exc
    who = user.get_username() if user is not None else "NetStudio"
    operation.append_log([f"{operation.get_kind_display()} of {lab.name} asked by {who}."])
    return operation


def deployed_name(lab: Lab) -> str:
    """Return the containerlab name the containers of ``lab`` have, or may have left, on its
    host: the name of its last ``lab.deploy`` a daemon took, else its name.

    Only while something of that deploy may still be on the host: after a successful
    ``lab.destroy`` under that name nothing of the lab is left there, and the lab is known by
    its own name again. A lab renamed once stopped must not keep its old name, which another
    lab may take since: the daemon destroys by name only.
    """
    job = (
        Job.objects.filter(operation__lab=lab, type=Job.Type.LAB_DEPLOY)
        .exclude(status=Job.Status.QUEUED)
        .order_by("-id")
        .first()
    )
    name = job.payload.get("name") if job is not None else None
    if not isinstance(name, str) or not name or name == lab.name:
        return lab.name
    destroyed = Job.objects.filter(
        operation__lab=lab,
        type=Job.Type.LAB_DESTROY,
        status=Job.Status.SUCCEEDED,
        payload__name=name,
        pk__gt=job.pk,
    ).exists()
    return lab.name if destroyed else name


def destroy_blocker(lab: Lab) -> str:
    """Return why ``lab.destroy`` of ``lab`` must not be sent, or "".

    A lab started by hand has its deployed name on the host, or
    another lab of the host has that name or is deployed under it (``name_taken``).
    """
    name = deployed_name(lab)
    return destroy_conflict(lab, name) or name_taken(lab, name)


def name_taken(lab: Lab, name: str) -> str:
    """Return why ``lab.destroy`` of ``name`` would hit another lab of the host of ``lab``, or "".

    Another lab holds ``name`` (deployed, or deployed before the destroy runs), or is deployed
    under it. Leftovers of ``lab`` under that name, if any, go when the other lab deploys or is
    destroyed: containerlab removes the containers of a name before deploying under it.
    """
    others = Lab.objects.filter(host_id=lab.host_id).exclude(pk=lab.pk)
    holder = others.filter(name=name).first()
    if holder is None:
        deployed = (
            Job.objects.filter(
                type=Job.Type.LAB_DEPLOY,
                payload__name=name,
                operation__lab__in=others.filter(state__in=Lab.DEPLOYED_STATES),
            )
            .exclude(status=Job.Status.QUEUED)
            .values_list("operation__lab", flat=True)
        )
        candidates = Lab.objects.filter(pk__in=deployed).order_by("name")
        holder = next((other for other in candidates if deployed_name(other) == name), None)
    if holder is None:
        return ""
    return (
        f"The lab {holder.name} now goes by the name {name} on the host: a stop of"
        f" {lab.name} under that name would remove the containers of {holder.name}."
    )


def _lab_payload(lab: Lab) -> dict[str, Any]:
    """Return the payload of ``lab.stop_nodes``, ``lab.start_nodes``, ``lab.inspect``..."""
    return {"name": deployed_name(lab)}


def destroy_payload(lab: Lab) -> dict[str, Any]:
    """Return the payload of ``lab.destroy`` of ``lab``: its name on the host and, for a daemon
    that checks it, its id.

    The job may wait in the queue while the host is offline, and the name go to another lab in
    the meantime: the daemon then finds that lab's id on the containers (``netstudio.lab``, set
    by the topology of a deploy) or on the lab bridge, and refuses. A daemon that does not
    report the check (``destroy_checks_lab_id``) refuses a key it does not know: it gets the
    name only, as before.
    """
    payload = {"name": deployed_name(lab)}
    if lab.host.host_facts.destroy_checks_lab_id:
        payload["lab_id"] = lab.pk
    return payload


def _config_save(lab: Lab) -> list[tuple[str, dict[str, Any]]]:
    """Return the ``config.save`` job of the nodes whose template extracts configurations.

    Empty when no node does. The versions are stored by ``config_results``.
    """
    nodes = list(
        lab.nodes.filter(template__config_extraction=True)
        .select_related("template")
        .order_by("name")
    )
    if not nodes:
        return []
    return [(Job.Type.CONFIG_SAVE, config_save_payload(deployed_name(lab), nodes))]


def config_save_payload(lab_name: str, nodes: Iterable[Node]) -> dict[str, Any]:
    """Return the ``config.save`` payload of ``nodes``: their names and their logins.

    The login (the node's, else its template's) is sent because it may have changed while the
    lab runs: containerlab signs in with it to save the vrnetlab kinds
    and XRd, instead of the ``credentials:`` of the file written at the start.
    """
    nodes = list(nodes)
    payload: dict[str, Any] = {"lab": lab_name, "nodes": [node.name for node in nodes]}
    logins = {node.name: login for node in nodes if (login := node_credentials(node))}
    if logins:
        payload["credentials"] = logins
    return payload


def _reset_runtime(lab: Lab) -> None:
    """Forget the containers of the nodes of ``lab``: nothing is left on the host."""
    lab.nodes.update(
        container_id="",
        runtime_state=Node.RuntimeState.UNKNOWN,
        runtime_seen_at=timezone.now(),
        user_stopped=False,
        **readiness.CLEARED,
    )


# Start.


def _first_subnet(lab: Lab, host: Host) -> ipaddress.IPv4Network:
    """Return the subnet of the first start: the block of the fixed addresses when free.

    Before the first start a fixed address is checked against the block of the host pool that
    holds it. When every fixed address of the lab is in one such block
    and no lab of the host overlaps it, that block is the lab subnet; otherwise the first free
    one (``allocate_lab_subnet``), and validation then reports the fixed addresses outside it.
    A block a lab started by hand or an external network of the host uses refuses the start:
    the bridge of the lab would overlap theirs and the deploy would fail.
    """
    fixed = lab.nodes.filter(
        mgmt_on=True, mgmt_mode=Node.MgmtMode.FIXED, mgmt_ipv4__isnull=False
    ).values_list("mgmt_ipv4", flat=True)
    blocks = {management_subnet(lab, ipaddress.IPv4Address(address)) for address in fixed}
    if len(blocks) == 1 and None not in blocks:
        (block,) = blocks
        used = Lab.objects.filter(host=host).exclude(mgmt_subnet="").exclude(pk=lab.pk)
        if not any(
            block.overlaps(ipaddress.ip_network(value, strict=False))
            for value in used.values_list("mgmt_subnet", flat=True)
        ):
            _check_block_free(lab, host, block)
            return block
    return allocate_lab_subnet(host)


def _check_block_free(lab: Lab, host: Host, block: ipaddress.IPv4Network) -> None:
    """Refuse the first start when a lab started by hand or an external network of ``host``
    uses ``block``, the subnet of the fixed addresses (``allocate_lab_subnet`` skips both)."""
    where = f"The fixed management addresses of {lab.name} are in {block}"
    for hand_run in host.unmanaged_labs.exclude(subnet=""):
        if _overlaps(block, hand_run.subnet):
            raise LabActionRefused(
                f"{where}, which the lab started by hand {hand_run.name} uses on the host: stop"
                f" it first ({destroy_command(hand_run)}), or change the addresses in the studio."
            )
    for network in host.external_networks.all():
        if _overlaps(block, network.subnet):
            raise LabActionRefused(
                f"{where}, which the external network {network.docker_network} of {host.name}"
                " uses: change the addresses in the studio."
            )


def _overlaps(block: ipaddress.IPv4Network, value: str) -> bool:
    """True when the subnet ``value`` (an invalid one counts as no subnet) overlaps ``block``."""
    try:
        return block.overlaps(ipaddress.ip_network(value, strict=False))
    except ValueError:
        return False


def _allocate_addresses(lab: Lab, host: Host) -> None:
    """Give the lab its subnet at the first start and every node on the network an address.

    On an external management network the subnet is the one of the network.
    """
    try:
        external = lab.mgmt_external
        if external is not None and lab.mgmt_subnet != external.subnet:
            lab.mgmt_subnet = external.subnet
            lab.save(update_fields=["mgmt_subnet", "updated_at"])
        if not lab.mgmt_subnet:
            lab.mgmt_subnet = str(_first_subnet(lab, host))
            lab.save(update_fields=["mgmt_subnet", "updated_at"])
            logger.info("Lab %s: management subnet %s", lab.pk, lab.mgmt_subnet)
        nodes = lab.nodes.filter(mgmt_on=True).order_by("name")
        for node in nodes:
            if node.mgmt_mode == Node.MgmtMode.FIXED and node.mgmt_ipv4:
                continue
            allocate_node_address(lab, node)
    except AddressingError as exc:
        raise LabActionRefused(str(exc)) from exc


def _check_valid(lab: Lab) -> None:
    """Refuse a lab whose topology has errors."""
    result = validate(lab)
    if result.ok:
        _check_secrets(lab)
        return
    messages = [issue.message for issue in result.errors[:MAX_ERRORS_SHOWN]]
    more = len(result.errors) - len(messages)
    text = " ".join(messages) + (f" And {more} more." if more > 0 else "")
    raise LabActionRefused(f"The topology of {lab.name} has errors: {text}")


def _check_secrets(lab: Lab) -> None:
    """Refuse a start whose stack secrets cannot be decrypted, before anything is queued."""
    try:
        lab_contexts(lab, secrets=True)
    except StackSecretsError as exc:
        raise LabActionRefused(str(exc)) from exc


def _startup_files(lab: Lab, paths: dict[str, str]) -> list[dict[str, str]]:
    """Return the ``files`` of ``lab.deploy``: path and base64 content."""
    files = []
    for node in lab.nodes.select_related("template", "startup_version").order_by("name"):
        if node.name not in paths:
            continue
        content = startup_content(node)
        if content is None:
            continue
        files.append(
            {"path": paths[node.name], "content": base64.b64encode(content).decode("ascii")}
        )
    return files


def _configs_part(nodes: list[tuple[str, str | None]]) -> str:
    """Return ``spine1 v6, leaf1 v5 (saved), fw1 (template default)``, or ``none``."""
    saved = [f"{name} {source}" for name, source in nodes if source and source != "default"]
    default = [name for name, source in nodes if source == "default"]
    parts = []
    if saved:
        parts.append(f"{', '.join(saved)} (saved)")
    if default:
        parts.append(f"{', '.join(default)} (template default)")
    return ", ".join(parts) or "none"


def configs_log(lab: Lab) -> str:
    """Return the ``configs:`` line of a start: what each node boots with.

    ``configs: spine1 v6, spine2 v4 (saved); apps: none``: the routers and firewalls, then the
    apps; a node that boots without a configuration is not listed.
    """
    routers: list[tuple[str, str | None]] = []
    apps: list[tuple[str, str | None]] = []
    for node in lab.nodes.select_related("template", "startup_version").order_by("name"):
        config = boot_config(node)
        if config is not None:
            source = f"v{config.version}"
        elif node.template.startup_config.strip():
            source = "default"
        else:
            source = None
        (apps if node.is_app else routers).append((node.name, source))
    return f"configs: {_configs_part(routers)}; apps: {_configs_part(apps)}"


def _deploy_payload(lab: Lab) -> dict[str, Any]:
    """Return the payload of ``lab.deploy`` (``labs.json``).

    The bridge name, subnet and gateway are in the ``mgmt`` section of the YAML: ``network``
    carries only ``outbound``. Host ports are not sent: the daemon maps a failed bind to
    ``host port already in use``.
    """
    paths = startup_file_paths(lab)
    files = _startup_files(lab, paths)
    written = {item["path"] for item in files}
    paths = {node: path for node, path in paths.items() if path in written}
    files += node_deploy_files(lab)
    licenses = license_deploy_files(lab)
    files += [sealed for _path, sealed in licenses.values()]
    volumes = lab.volumes.filter(
        node__isnull=False,
        status__in=[NodeVolume.Status.ACTIVE, NodeVolume.Status.CLEAR_PENDING],
    ).order_by("id")
    network: dict[str, Any] = {"outbound": lab.mgmt_outbound}
    if lab.is_external_mgmt:
        # The YAML names the external Docker network: used as is, no NAT.
        network = {"outbound": False, "external": True}
    payload = {
        "lab_id": lab.pk,
        "name": lab.name,
        # Stack placeholders resolved, secrets included: sealed below.
        "yaml": render_clab_yaml(
            lab,
            paths,
            {node: path for node, (path, _sealed) in licenses.items()},
            resolve=True,
            lab_label=True,
        ),
        "files": files,
        "network": network,
        "volumes": [
            {
                "id": volume.pk,
                "docker_name": volume.docker_name,
                "recreate": volume.status == NodeVolume.Status.CLEAR_PENDING,
            }
            for volume in volumes
        ],
    }
    return seal_yaml(payload, lab)


def _images_payload(lab: Lab) -> dict[str, Any] | None:
    """Return the payload of ``images.ensure`` for the live copies the nodes use."""
    references = set(lab.nodes.values_list("image_reference", flat=True))
    images = (
        Image.objects.live()
        .filter(status=Image.Status.READY, reference__in=references)
        .order_by("reference")
    )
    entries = [image_entry(image) for image in images]
    return {"images": entries} if entries else None


def start_jobs(lab: Lab, *, destroy_first: bool) -> list[tuple[str, dict[str, Any]]]:
    """Return the jobs of a start of ``lab``.

    ``lab.destroy`` first when ``destroy_first`` (something may be left on the host: a force
    stop not cleaned yet, or a failed lab) and no other lab has the name (``destroy_blocker``),
    then ``volumes.remove`` for the volumes removed
    from the topology whose removal could not be queued at the save, then
    ``images.ensure`` with the live copies of the library, ``lab.deploy`` and ``lab.inspect``.
    """
    from apps.operations.services.volumes import removal_jobs  # it imports this module

    jobs: list[tuple[str, dict[str, Any]]] = []
    # Never under a name another lab, or a lab started by hand, holds on the host.
    if destroy_first and not destroy_blocker(lab):
        jobs.append((Job.Type.LAB_DESTROY, destroy_payload(lab)))
    jobs.extend(removal_jobs(lab))
    images = _images_payload(lab)
    if images is not None:
        jobs.append((Job.Type.IMAGES_ENSURE, images))
    try:
        jobs.append((Job.Type.LAB_DEPLOY, _deploy_payload(lab)))
    except StackSecretsError as exc:
        raise LabActionRefused(str(exc)) from exc
    jobs.append((Job.Type.LAB_INSPECT, {"name": lab.name}))
    return jobs


def _pulled_at_start(image: Image, choice) -> bool:
    """True when the start pulls a new copy of ``image`` before its jobs.

    ``choice`` is ``Operation.options["update_images"]``; None for the start dialog, where the
    user may still tick "Pull the new versions before starting".
    """
    if not (image.update_available and image.source == Image.Source.REGISTRY):
        return False
    if choice is None:
        return True
    return choice == PULL_ALL or (isinstance(choice, list) and image.reference in choice)


def unsendable_images(lab: Lab, host: Host, choice=None, user=None) -> str:
    """Return why an image of ``lab`` cannot reach ``host``, or ``""``.

    A ``ready`` library copy without its archive on disk (lost from the image store, or made
    by ``seed_demo``) cannot be sent: the start would fail at the image transfer after the lab
    went to ``deploying``. It is refused up front, unless the host already holds the image or
    the start pulls a new copy of it first (``choice``, see ``_pulled_at_start``).

    The advice suits ``user``: the Images page for an administrator, an administrator to ask
    for anyone else (the page is theirs only); the "Pull the new versions" box only
    for an image the start dialog lists with it (a newer version in its registry).
    """
    references = set(lab.nodes.values_list("image_reference", flat=True))
    images = Image.objects.live().filter(status=Image.Status.READY, reference__in=references)
    present = set(
        HostImage.objects.filter(host=host, present=True).values_list("image_id", flat=True)
    )
    for image in images.order_by("reference"):
        if image.pk in present or _pulled_at_start(image, choice):
            continue
        if archive_file(image) is not None:
            continue
        return (
            f"{image.reference} is not on {host.name} and the library has no archive of it to"
            f" send: {_resend_advice(image, user)}"
        )
    return ""


def _resend_advice(image: Image, user) -> str:
    """Return how ``user`` gets ``image`` back in the library, for ``unsendable_images``."""
    admin = user is None or user_has_role(user, (Role.ADMINISTRATOR,))
    if image.source == Image.Source.REGISTRY:
        fix = (
            "pull it again from the Images page"
            if admin
            else "ask an administrator to pull it again"
        )
        if image.update_available:
            return f'{fix}, or tick it under "Pull the new versions before starting".'
        return f"{fix}."
    if admin:
        return "upload its archive again from the Images page."
    return "ask an administrator to upload its archive again."


def start_blocker(lab: Lab, user=None) -> str:
    """Return why ``lab`` cannot start now, for the start dialog, or ``""``.

    The checks that need no lock, run when the dialog opens so that it says so up front, with
    Start disabled, instead of after the click. ``start_lab`` runs them again. ``user`` is who
    opens the dialog: the advice on a missing image depends on their role.
    """
    if not lab.nodes.exists():
        return NO_NODE.format(lab=lab.name)
    host = Host.objects.get(pk=lab.host_id)
    if host.status == Host.Status.ERROR and host.error_message:
        return f"Host {host.name} is in error: {host.error_message}"
    if host.status != Host.Status.ONLINE:
        return (
            f"Host {host.name} is {host.get_status_display().lower()}: the lab can start once"
            " its daemon is online again."
        )
    return start_conflict(lab) or external_blocker(lab) or unsendable_images(lab, host, user=user)


def start_lab(
    lab: Lab, user, *, update_images: Iterable[str] | None = None, anyway: bool = False
) -> Operation:
    """Start ``lab``: operation ``lab_start``, lab ``deploying``.

    Checked at once: write access, state, at least one node, no other operation, host online,
    no lab started by hand with the same name or subnet on the host (``start_conflict``), every
    image sendable to the host (``unsendable_images``),
    management subnet and addresses allocated (the first start picks the block of the fixed
    addresses when it is free), topology valid. Raises ``LabActionRefused`` (``LabBusy``) or
    ``PermissionDenied``.

    ``anyway``: the user confirmed the start over a limit of the edition (``Edition.start_check``).
    ``update_images`` are the references the user chose to pull in the start dialog; None
    follows the lab setting "Update images at start" (``updates.update_choice``). When the lab
    uses registry images, the operation is created without jobs and the Celery task
    ``check_image_updates`` checks them, pulls the chosen updates, then creates the jobs
    (``continue_start``); otherwise the jobs (``start_jobs``) are created at
    once.
    """
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, STARTABLE, "start")
        if not lab.nodes.exists():
            raise LabActionRefused(NO_NODE.format(lab=lab.name))
        _check_idle(lab)
        host = lock_host(lab.host)
        lab.host = host
        _check_host_online(host, "start the lab")
        call(settings.EDITION.start_check, lab, user, anyway)
        if conflict := start_conflict(lab):
            raise LabActionRefused(conflict)
        _allocate_addresses(lab, host)
        _check_valid(lab)
        if blocker := external_blocker(lab):
            raise LabActionRefused(blocker)
        choice = update_choice(lab, update_images)
        unsendable = unsendable_images(lab, host, choice, user)
        if unsendable:
            raise LabActionRefused(unsendable)
        check_updates = bool(lab_images(lab)) or bool(missing_images(lab))
        destroy_first = lab.cleanup_pending or lab.state == Lab.State.FAILED
        options = {"update_images": choice, "destroy_first": destroy_first}
        jobs = [] if check_updates else start_jobs(lab, destroy_first=destroy_first)
        if jobs:
            options[forwards.PUBLISHED_OPTION] = forwards.published_ids(lab)
        operation = _create(Operation.Kind.LAB_START, lab, user, jobs, options)
        if jobs:
            operation.append_log([configs_log(lab)])
        if warnings := peer_warnings(lab):
            operation.append_log(warnings)
        lab.transition_to(Lab.State.DEPLOYING, reason=f"start, operation {operation.pk}")
        lab.last_started_at = timezone.now()
        lab.started_by = user
        lab.save(update_fields=["last_started_at", "started_by", "updated_at"])
        if check_updates:
            transaction.on_commit(lambda: _queue_update_check(operation.pk))
    logger.info("Lab %s start queued (operation %s)", lab.pk, operation.pk)
    return operation


def _queue_update_check(operation_id: int) -> None:
    """Queue the image update check of a start (``apps.operations.tasks``)."""
    from apps.operations.tasks import check_image_updates  # the tasks import this module

    check_image_updates.delay(operation_id)


def continue_start(operation_id: int) -> Operation | None:
    """Run the image updates of a start, then create its jobs.

    Called by the Celery task ``check_image_updates``. Nothing happens when the operation is
    over (a force stop cancelled it) or already has its jobs. Return the operation, or None.
    """
    operation = (
        Operation.objects.select_related("lab", "user", "lab__host").filter(pk=operation_id).first()
    )
    if operation is None or operation.lab is None or operation.kind != Operation.Kind.LAB_START:
        logger.warning("Start operation %s not found", operation_id)
        return None
    if operation.is_active and not operation.jobs.exists():
        problem = pull_missing_images(operation)
        if problem:
            # Read again under lock: a Stop may have cancelled this start during the pull, and
            # a new start may hold the lab; only a start still waiting for its jobs fails.
            from apps.operations.services.lost import fail_waiting_operation  # imports this

            fail_waiting_operation(operation_id, problem)
            operation.refresh_from_db()
            return operation
        apply_start_updates(operation)
    with transaction.atomic():
        operation = Operation.objects.select_for_update().get(pk=operation_id)
        lab = operation.lab
        _lock(lab)
        if not operation.is_active or operation.jobs.exists():
            logger.info("Start operation %s: nothing to continue", operation_id)
            return operation
        if lab.state != Lab.State.DEPLOYING:
            state = lab.get_state_display().lower()
            operation.append_log([f"{lab.name} is {state}: start dropped."])
            operation.finish(Operation.Status.CANCELLED, "The lab left the deploying state.")
            return operation
        destroy_first = bool(operation.options.get("destroy_first"))
        add_jobs(operation, start_jobs(lab, destroy_first=destroy_first))
        operation.options[forwards.PUBLISHED_OPTION] = forwards.published_ids(lab)
        operation.save(update_fields=["options", "updated_at"])
        operation.append_log(["Jobs of the start created.", configs_log(lab), *peer_warnings(lab)])
    logger.info("Lab %s: start jobs created (operation %s)", lab.pk, operation_id)
    return operation


# Stop, pause, resume, restart.


#: Per stop kind: the lab states it leaves from, the job after the extraction, the transition.
_STOP_KINDS = {
    Operation.Kind.LAB_STOP: (STOPPABLE, Job.Type.LAB_DESTROY, Lab.State.STOPPING, "stop"),
    Operation.Kind.LAB_PAUSE: (PAUSABLE, Job.Type.LAB_STOP_NODES, Lab.State.PAUSING, "pause"),
}


def _stop(kind: str, lab: Lab, user, extract_configs: bool) -> Operation:
    """Queue a stop with destroy or a pause of ``lab``, after the extraction when asked.

    Without extraction (or no node that extracts) the stop job is created at once and the lab
    moves to ``stopping`` / ``pausing``. With it, the operation starts with ``config.save``
    only (``Operation.MORE_JOBS_OPTION``) and the lab stays as it is: the stop job comes once
    every node is extracted (``after_stop_extraction``), or when the user goes on without the
    nodes that failed (the user chose Stop anyway rather than Cancel).
    """
    allowed, job_type, _state, action = _STOP_KINDS[kind]
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, allowed, action)
        _cancel_automatic(lab, f"a {action}")
        _check_idle(lab)
        if job_type == Job.Type.LAB_DESTROY and (conflict := destroy_blocker(lab)):
            raise LabActionRefused(conflict)
        jobs = _config_save(lab) if extract_configs else []
        options: dict[str, Any] = {"extract_configs": bool(jobs)}
        if jobs:
            options[Operation.MORE_JOBS_OPTION] = True
        operation = _create(kind, lab, user, jobs, options)
        if not jobs:
            _add_stop_job(operation, lab)
    logger.info("Lab %s %s queued (operation %s)", lab.pk, action, operation.pk)
    return operation


def _add_stop_job(operation: Operation, lab: Lab) -> None:
    """Create the destroy or stop nodes job of a stop or pause; the lab moves on."""
    _allowed, job_type, state, action = _STOP_KINDS[operation.kind]
    payload = destroy_payload(lab) if job_type == Job.Type.LAB_DESTROY else _lab_payload(lab)
    add_jobs(operation, [(job_type, payload)])
    fields = ["updated_at"]
    if operation.options.pop(Operation.MORE_JOBS_OPTION, None) is not None:
        fields.append("options")
    if operation.status == Operation.Status.WAITING_USER:
        operation.status = Operation.Status.RUNNING
        fields.append("status")
    operation.save(update_fields=fields)
    lab.transition_to(state, reason=f"{action}, operation {operation.pk}")


def still_stoppable(operation: Operation, lab: Lab) -> bool:
    """True when ``lab`` can still be stopped or paused; else the operation is cancelled."""
    if lab.state in _STOP_KINDS[operation.kind][0]:
        return True
    state = lab.get_state_display().lower()
    operation.append_log(
        [f"{lab.name} is {state}: {operation.get_kind_display().lower()} dropped."]
    )
    operation.finish(Operation.Status.CANCELLED, f"{lab.name} became {state}.")
    return False


def after_stop_extraction(operation: Operation, failed: dict[str, str]) -> None:
    """Go on after the ``config.save`` of a stop or pause: wait for the user if a node failed.

    Called by the ``config.save`` result handler, also when the job itself failed (every node
    then counts as failed). The lab keeps its state until the user answers.
    """
    lab = operation.lab
    _lock(lab)
    if not operation.is_active or not still_stoppable(operation, lab):
        return
    if failed:
        operation.status = Operation.Status.WAITING_USER
        operation.save(update_fields=["status", "updated_at"])
        operation.append_log(
            [
                f"Warning: no configuration from {', '.join(sorted(failed))}. The lab is not"
                f" stopped until the user goes on without it or cancels."
            ]
        )
        return
    _add_stop_job(operation, lab)


def go_on_stop(operation: Operation, lab: Lab) -> None:
    """The user stops anyway, without the configurations that failed (lab row locked)."""
    if still_stoppable(operation, lab):
        _add_stop_job(operation, lab)


def stop_lab(lab: Lab, user, *, extract_configs: bool = False) -> Operation:
    """Stop ``lab`` with destroy: operation ``lab_stop``, lab ``stopping``.

    Jobs: ``config.save`` when ``extract_configs`` (and a node extracts), then
    ``lab.destroy`` (``_stop``). Host ports, subnet and volumes stay reserved for the lab. The
    jobs wait in the host queue while the host is offline; force stop is the way out.
    """
    if lab.state == Lab.State.DEPLOYING:
        return _cancel_start(lab, user)
    return _stop(Operation.Kind.LAB_STOP, lab, user, extract_configs)


def _cancel_start(lab: Lab, user) -> Operation:
    """Stop a lab whose start is in progress: the start is cancelled, the lab destroyed.

    The jobs of the start the daemon holds are failed ("Cancelled by a stop"): its next
    heartbeat tells it to stop them (``stale_job_ids``). Then an operation ``lab_stop`` queues
    ``lab.destroy``, which the daemon runs once the start has let go of the lab. No
    configuration is extracted: the nodes are not all up. Host ports, subnet and volumes stay
    reserved.
    """
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, (Lab.State.DEPLOYING,), "stop")
        if conflict := destroy_blocker(lab):
            raise LabActionRefused(conflict)
        current = active_operation(lab)
        if current is not None:
            cancel_held_jobs(current, "Cancelled by a stop.")
            current.append_log(["Cancelled by a stop."])
            current.finish(Operation.Status.CANCELLED, "Cancelled by a stop.")
        operation = _create(Operation.Kind.LAB_STOP, lab, user, [], {"extract_configs": False})
        _add_stop_job(operation, lab)
    logger.info("Lab %s start cancelled by a stop (operation %s)", lab.pk, operation.pk)
    return operation


def pause_lab(lab: Lab, user, *, extract_configs: bool = False) -> Operation:
    """Pause ``lab``: operation ``lab_pause``, lab ``pausing``.

    Jobs: ``config.save`` when ``extract_configs``, then ``lab.stop_nodes`` (``_stop``).
    Containers are kept; pending port forwards are not applied.
    """
    return _stop(Operation.Kind.LAB_PAUSE, lab, user, extract_configs)


def resume_lab(lab: Lab, user) -> Operation:
    """Resume a paused ``lab``: operation ``lab_resume``, lab ``resuming``.

    Jobs: ``lab.start_nodes``, ``lab.inspect``. Needs the host online. The nodes stopped from
    NetStudio (``Node.user_stopped``) are left out of the start: they stay stopped.
    """
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, (Lab.State.PAUSED,), "resume")
        _check_idle(lab)
        # The host before the limits of an edition, as a start: two of them cannot deadlock.
        lab.host = lock_host(lab.host)
        _check_host_online(lab.host, "resume the lab")
        call(settings.EDITION.start_check, lab, user, False)
        payload = _lab_payload(lab)
        # A node stopped from NetStudio before the pause stays stopped.
        held = set(lab.nodes.filter(user_stopped=True).values_list("name", flat=True))
        jobs: list[tuple[str, dict[str, Any]]] = [(Job.Type.LAB_START_NODES, payload)]
        if held:
            others = sorted(set(lab.nodes.values_list("name", flat=True)) - held)
            jobs = [(Job.Type.LAB_START_NODES, {**payload, "nodes": others})] if others else []
        jobs.append((Job.Type.LAB_INSPECT, payload))
        operation = _create(Operation.Kind.LAB_RESUME, lab, user, jobs)
        lab.transition_to(Lab.State.RESUMING, reason=f"resume, operation {operation.pk}")
    logger.info("Lab %s resume queued (operation %s)", lab.pk, operation.pk)
    return operation


def restart_node(
    lab: Lab,
    node: Node,
    user,
    restart_peers: Iterable[Node] = (),
    *,
    kind: str = Operation.Kind.NODE_RESTART,
) -> Operation:
    """Restart one node of a running or degraded ``lab``: operation ``node_restart``.

    Jobs: ``node.restart``, then ``lab.inspect``, which sets the lab back to ``running`` when
    the node was the one down. The lab state does not change at the request. When the version
    the node boots with changed since the deploy, ``node.restart`` carries the new startup
    file (``boot_files.restart_config``). ``restart_peers`` (nodes linked
    to ``node``) go in ``restart_peers``: the daemon restarts those whose link it recreated after
    the node.

    ``kind`` ``node_start`` is the Start of a node stopped from NetStudio (``start_node``): the
    same job, whose stop finds the container stopped and whose start brings its parked links
    back.
    """
    action = "start" if kind == Operation.Kind.NODE_START else "restart"
    _check_write(lab, user)
    if node.lab_id != lab.pk:
        raise LabActionRefused(f"{node.name} is not a node of {lab.name}.")
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, RESTARTABLE, f"{action} {node.name}")
        _cancel_automatic(lab, f"a {action} of {node.name}")
        _check_idle(lab)
        _check_host_online(lab.host, f"{action} {node.name}")
        payload = _lab_payload(lab)
        restart: dict[str, Any] = {"lab": payload["name"], "node": node.name}
        config = restart_config(node, payload["name"])
        if config.files:
            restart["files"] = config.files
        peers = sorted({peer.name for peer in restart_peers})
        linked = {peer.name for peer in link_peers(node)}
        if not set(peers) <= linked:
            others = ", ".join(sorted(set(peers) - linked))
            raise LabActionRefused(f"{others} is not a running node linked to {node.name}.")
        if peers:
            restart["restart_peers"] = peers
        jobs = [(Job.Type.NODE_RESTART, restart), (Job.Type.LAB_INSPECT, payload)]
        operation = _create(kind, lab, user, jobs, {"node": node.name})
        if config.files:
            operation.append_log(
                [
                    f"{node.name} boots with {config.boots_with}, the host has"
                    f" {config.deployed.label}: written before the {action}."
                ]
            )
        if peers:
            operation.append_log(
                [f"Also restarts {', '.join(peers)} if its link to {node.name} is recreated."]
            )
        if config.changed and config.not_applied and not config.files:
            operation.append_log(
                [
                    f"{node.name} boots with {config.boots_with} at the next start only:"
                    f" {config.not_applied}."
                ]
            )
    logger.info("Lab %s: %s of %s queued (operation %s)", lab.pk, action, node.name, operation.pk)
    return operation


def stop_node(lab: Lab, node: Node, user, *, extract_configs: bool = False) -> Operation:
    """Stop one running node of a running or degraded ``lab``: ``node_stop``.

    Jobs: ``config.save`` of the node when ``extract_configs`` and its template extracts,
    ``lab.stop_nodes`` with ``nodes`` (containerlab parks its links), then
    ``lab.inspect``. The stop marks the node ``user_stopped`` (``apply_node_states``): the lab
    stays ``running``. A failed extraction fails the operation before the stop: the node keeps
    running (open questions 2026-11-03).
    """
    _check_write(lab, user)
    if node.lab_id != lab.pk:
        raise LabActionRefused(f"{node.name} is not a node of {lab.name}.")
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, RESTARTABLE, f"stop {node.name}")
        _cancel_automatic(lab, f"a stop of {node.name}")
        _check_idle(lab)
        _check_host_online(lab.host, f"stop {node.name}")
        node.refresh_from_db(fields=["runtime_state", "user_stopped"])
        if node.runtime_state != Node.RuntimeState.RUNNING:
            state = node.get_runtime_state_display().lower()
            raise LabActionRefused(f"{node.name} is {state}: only a running node stops.")
        payload = _lab_payload(lab)
        jobs: list[tuple[str, dict[str, Any]]] = []
        extract = extract_configs and node.template.config_extraction
        if extract:
            jobs.append((Job.Type.CONFIG_SAVE, config_save_payload(payload["name"], [node])))
        jobs += [
            (Job.Type.LAB_STOP_NODES, {**payload, "nodes": [node.name]}),
            (Job.Type.LAB_INSPECT, payload),
        ]
        options = {"node": node.name, "extract_configs": bool(extract)}
        operation = _create(Operation.Kind.NODE_STOP, lab, user, jobs, options)
    logger.info("Lab %s: stop of %s queued (operation %s)", lab.pk, node.name, operation.pk)
    return operation


def start_node(lab: Lab, node: Node, user) -> Operation:
    """Start a node stopped from NetStudio: ``node_start``, the job of a restart.

    Refused for a node that is not ``user_stopped`` and exited: a crashed node is restarted
    (Restart recreates its links).
    """
    node.refresh_from_db(fields=["runtime_state", "user_stopped"])
    if not node.is_held_stopped:
        raise LabActionRefused(f"{node.name} was not stopped from NetStudio: restart it instead.")
    return restart_node(lab, node, user, kind=Operation.Kind.NODE_START)


# Several nodes at once: the selection of the Nodes tab.


def _selection(lab: Lab, nodes: Iterable[Node]) -> list[Node]:
    """Return ``nodes`` sorted by name, each once; refuse an empty one or a node of another lab."""
    chosen = sorted({node.pk: node for node in nodes}.values(), key=lambda node: node.name)
    if not chosen:
        raise LabActionRefused("Select at least one node.")
    others = [node.name for node in chosen if node.lab_id != lab.pk]
    if others:
        raise LabActionRefused(f"{', '.join(others)} is not a node of {lab.name}.")
    return chosen


def _names(nodes: Iterable[Node]) -> str:
    return ", ".join(node.name for node in nodes)


def _node_options(nodes: list[Node]) -> dict[str, Any]:
    """The options naming the nodes of an operation: ``node`` for one (the title of the
    activity and of the progress panel), ``nodes`` for several."""
    if len(nodes) == 1:
        return {"node": nodes[0].name}
    return {"nodes": [node.name for node in nodes]}


def stop_nodes(
    lab: Lab, nodes: Iterable[Node], user, *, extract_configs: bool = False
) -> Operation:
    """Stop running nodes of a running or degraded ``lab``: one ``node_stop``.

    The jobs of a Stop node, for all of them: ``config.save`` of those whose template extracts
    when ``extract_configs``, one ``lab.stop_nodes`` with every node, then ``lab.inspect``. A
    node that is not running refuses the whole request: the dialog leaves it out first.
    """
    _check_write(lab, user)
    chosen = _selection(lab, nodes)
    what = f"stop {_names(chosen)}"
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, RESTARTABLE, what)
        _cancel_automatic(lab, f"a stop of {_names(chosen)}")
        _check_idle(lab)
        _check_host_online(lab.host, what)
        for node in chosen:
            node.refresh_from_db(fields=["runtime_state", "user_stopped"])
            if node.runtime_state != Node.RuntimeState.RUNNING:
                state = node.get_runtime_state_display().lower()
                raise LabActionRefused(f"{node.name} is {state}: only a running node stops.")
        payload = _lab_payload(lab)
        jobs: list[tuple[str, dict[str, Any]]] = []
        extracted = [node for node in chosen if extract_configs and node.template.config_extraction]
        if extracted:
            jobs.append((Job.Type.CONFIG_SAVE, config_save_payload(payload["name"], extracted)))
        jobs += [
            (Job.Type.LAB_STOP_NODES, {**payload, "nodes": [node.name for node in chosen]}),
            (Job.Type.LAB_INSPECT, payload),
        ]
        options = {**_node_options(chosen), "extract_configs": bool(extracted)}
        operation = _create(Operation.Kind.NODE_STOP, lab, user, jobs, options)
    logger.info("Lab %s: stop of %s queued (operation %s)", lab.pk, _names(chosen), operation.pk)
    return operation


def restart_nodes(
    lab: Lab, nodes: Iterable[Node], user, *, kind: str = Operation.Kind.NODE_RESTART
) -> Operation:
    """Restart nodes of a running or degraded ``lab``, one after the other: one
    ``node_restart`` with a ``node.restart`` job per node, then ``lab.inspect``.

    Each job carries the startup file its node boots with when it changed since the deploy, as
    a restart of one node does. ``kind`` ``node_start``: the Start of nodes stopped from
    NetStudio (each must be). The peers of an exited node are not restarted with it here: the
    dialog of one node offers that.
    """
    action = "start" if kind == Operation.Kind.NODE_START else "restart"
    _check_write(lab, user)
    chosen = _selection(lab, nodes)
    what = f"{action} {_names(chosen)}"
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, RESTARTABLE, what)
        _cancel_automatic(lab, f"a {action} of {_names(chosen)}")
        _check_idle(lab)
        _check_host_online(lab.host, what)
        if kind == Operation.Kind.NODE_START:
            for node in chosen:
                node.refresh_from_db(fields=["runtime_state", "user_stopped"])
                if not node.is_held_stopped:
                    raise LabActionRefused(
                        f"{node.name} was not stopped from NetStudio: restart it instead."
                    )
        payload = _lab_payload(lab)
        jobs: list[tuple[str, dict[str, Any]]] = []
        notes = []
        for node in chosen:
            restart: dict[str, Any] = {"lab": payload["name"], "node": node.name}
            config = restart_config(node, payload["name"])
            if config.files:
                restart["files"] = config.files
                notes.append(
                    f"{node.name} boots with {config.boots_with}, the host has"
                    f" {config.deployed.label}: written before the {action}."
                )
            jobs.append((Job.Type.NODE_RESTART, restart))
        jobs.append((Job.Type.LAB_INSPECT, payload))
        operation = _create(kind, lab, user, jobs, _node_options(chosen))
        if notes:
            operation.append_log(notes)
    logger.info(
        "Lab %s: %s of %s queued (operation %s)", lab.pk, action, _names(chosen), operation.pk
    )
    return operation


def start_nodes(lab: Lab, nodes: Iterable[Node], user) -> Operation:
    """Start nodes stopped from NetStudio: ``node_start``, the jobs of a restart."""
    return restart_nodes(lab, nodes, user, kind=Operation.Kind.NODE_START)


# Refresh the state.


def refresh_lab(lab: Lab, user) -> Operation:
    """Refresh the state of ``lab``: operation ``lab_refresh``, one ``host.facts`` job.

    The daemon answers with its report, then its inventory, whose drift check updates the lab.
    The operation is listed in the lab activity but does not hold the lab:
    it blocks no action and no action blocks it. A refresh of the lab still queued or running
    (offline host) is reused rather than doubled. A draft lab has nothing on the host.
    """
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        if lab.state == Lab.State.DRAFT:
            raise LabActionRefused(
                f"{lab.name} was never started: nothing of it is on the host to refresh."
            )
        current = Operation.objects.filter(
            lab=lab, kind=Operation.Kind.LAB_REFRESH, status__in=Operation.ACTIVE_STATUSES
        ).first()
        if current is not None:
            return current
        operation = _create(Operation.Kind.LAB_REFRESH, lab, user, [(Job.Type.HOST_FACTS, {})])
    logger.info("Lab %s: state refresh queued (operation %s)", lab.pk, operation.pk)
    return operation


# Extract now.


#: Lab states in which configurations can be extracted without stopping: the nodes run.
EXTRACTABLE = RESTARTABLE
#: Longest comment given to the extracted versions (``NodeConfig.comment``).
MAX_COMMENT = 500
#: Key of the options of a ``config_extract``: the comment given to the new versions.
COMMENT_OPTION = "comment"


def extract_configs(
    lab: Lab,
    user,
    *,
    node: Node | None = None,
    comment: str = "",
    nodes: Iterable[Node] | None = None,
) -> Operation:
    """Extract configurations now, without stopping: ``config_extract``.

    One ``config.save`` job for ``node``, for ``nodes`` (the selection of the Nodes tab: those
    whose template extracts), or for every node whose template extracts. Needs a
    running or degraded lab, no other lab operation and the host online; the lab state does
    not change. A node that is not running is asked for anyway: the daemon reports it as
    failed and the others are extracted. The result handler (``config_results``) stores the
    versions with origin ``manual`` and ``comment``.
    """
    _check_write(lab, user)
    if node is not None and node.lab_id != lab.pk:
        raise LabActionRefused(f"{node.name} is not a node of {lab.name}.")
    if node is not None and node.is_app:
        raise LabActionRefused(f"{node.name} has no configuration to extract (apps have none).")
    if node is not None and not node.template.config_extraction:
        # Saved configurations, yes; extraction, no.
        raise LabActionRefused(
            f"{node.name} has no configuration to extract: extraction is not available for"
            f" kind {node.template.kind}. Upload a configuration or pull it from Git."
        )
    what = f"extract the configuration of {node.name}" if node else "extract configurations"
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, EXTRACTABLE, what)
        _check_idle(lab)
        _check_host_online(lab.host, what)
        if node is not None:
            jobs = [(Job.Type.CONFIG_SAVE, config_save_payload(deployed_name(lab), [node]))]
        elif nodes is not None:
            chosen = [item for item in _selection(lab, nodes) if item.template.config_extraction]
            jobs = (
                [(Job.Type.CONFIG_SAVE, config_save_payload(deployed_name(lab), chosen))]
                if chosen
                else []
            )
        else:
            jobs = _config_save(lab)
        if not jobs and nodes is not None:
            raise LabActionRefused("None of the selected nodes extracts its configuration.")
        if not jobs:
            raise LabActionRefused(f"{lab.name} has no router or firewall to extract.")
        names = jobs[0][1]["nodes"]
        options = {"nodes": names, COMMENT_OPTION: comment.strip()[:MAX_COMMENT]}
        operation = _create(Operation.Kind.CONFIG_EXTRACT, lab, user, jobs, options)
    logger.info("Lab %s: extraction of %s queued (operation %s)", lab.pk, names, operation.pk)
    return operation


# Force stop.


def force_stop_lab(lab: Lab, user) -> Operation:
    """Force stop ``lab``: ``stopped`` at once, cleanup when the host is back.

    The lab operation in progress, if any, is cancelled: its queued jobs are never handed out
    and the jobs the daemon holds are failed ("Cancelled by a force stop."), so that the daemon
    stops them at its next heartbeat (a step stuck on a node); their
    late results are refused. ``Lab.cleanup_pending`` is set and an
    operation ``lab_force_stop`` queues ``lab.destroy``; the daemon receives it when it is
    next online, and its success clears ``cleanup_pending``.
    """
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        if not lab.is_deployed:
            raise LabActionRefused(f"{lab.name} is {lab.get_state_display().lower()}: no stop.")
        current = active_operation(lab)
        if current is not None:
            cancel_held_jobs(current, "Cancelled by a force stop.")
            current.append_log(["Cancelled by a force stop."])
            current.finish(Operation.Status.CANCELLED, "Cancelled by a force stop.")
        lab.transition_to(Lab.State.STOPPED, reason="force stop", force=True)
        _reset_runtime(lab)
        forwards.settle_stopped(lab)  # stopped at once: no pending rule
        conflict = destroy_blocker(lab)
        jobs = [] if conflict else [(Job.Type.LAB_DESTROY, destroy_payload(lab))]
        operation = _create(Operation.Kind.LAB_FORCE_STOP, lab, user, jobs)
        if conflict:
            # The leftovers stay flagged (cleanup_pending): the next start destroys them first,
            # once the lab started by hand is gone (its start is refused until then).
            operation.append_log([f"Lab marked stopped; nothing sent to the host. {conflict}"])
            operation.finish(Operation.Status.SUCCEEDED)
        else:
            operation.append_log(
                ["Lab marked stopped; the host is cleaned when its daemon is back."]
            )
    logger.info("Lab %s force stopped (operation %s)", lab.pk, operation.pk)
    return operation
