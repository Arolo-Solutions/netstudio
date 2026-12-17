"""Hosts: the host list as each role sees it, and the administration (administrators):
register a host, change its settings, put it in maintenance, refresh and prune it, issue an
enrollment token, revoke its daemon, delete it; its external networks, images, orphan volumes,
checks, and the labs started by hand on it (Manage).

Administrators read the hosts in full (the admin pages); a lab user reads the choices of the
new lab dialog; a viewer is refused.

Each action calls one ``HostCrud`` method, the one the host pages call, so the checks and the
refusals are the same. Secrets: the enrollment token is returned once, by ``create`` and
``issue_token`` (in clear and inside the install command), as the host page shows it once;
NetStudio keeps only its hash, so no later read returns it.
"""

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.errors import BadRequest
from apps.hosts.models import Host, HostCheck
from apps.hosts.services import (
    install_command,
    loopback_server_host,
    uninstall_command,
    update_command,
)
from apps.hosts.services.crud import NETWORK_FIELDS, SETTING_FIELDS, Enrollment, HostCrud
from apps.hosts.services.images import HostImageRow
from apps.hosts.services.manage_crud import ManageCrud
from apps.hosts.services.networks import external_network_rows, undeclared_networks
from apps.hosts.services.unmanaged import unmanaged_rows
from apps.labs.models import NodeVolume
from apps.labs.services.hand_run import destroy_command
from apps.operations.services import orphan_removal


def _detail(caller: Caller, host: Host) -> dict:
    """Return the host as ``GET /hosts/<id>`` gives it to an administrator."""
    return serialize.host_detail(HostCrud(caller.user).get(host.pk))


def _settings(data: dict) -> dict:
    """Return ``data``, refused (400) when it names something that is not a setting."""
    unknown = sorted(set(data) - set(SETTING_FIELDS))
    if unknown:
        raise BadRequest(
            f"Unknown settings: {', '.join(unknown)}. A host takes {', '.join(SETTING_FIELDS)}."
        )
    return data


def enrollment_row(enrollment: Enrollment) -> dict:
    """Return a fresh enrollment token with the commands the host page shows with it.

    Holds a secret: the token, in clear and in ``install_command``. Returned once.
    """
    host = enrollment.host
    return {
        "token": enrollment.token,
        "expires_at": serialize.when(enrollment.row.expires_at),
        "reinstall": host.status != Host.Status.PENDING,
        "install_command": install_command(enrollment.token),
        "update_command": update_command(),
        "uninstall_command": uninstall_command(),
        "server_unreachable": loopback_server_host() or None,
    }


def create(caller: Caller, data: dict) -> dict:
    """Register a host, as the Add host dialog (administrators): the settings of
    ``SETTING_FIELDS``, ``port_range`` and ``mgmt_pool`` defaulting as the dialog. Returns the
    host and its first enrollment token with the install command: the token is a secret, shown
    this once."""
    caller.require_write()
    enrollment = HostCrud(caller.user).create(_settings(data))
    return {"host": _detail(caller, enrollment.host), "enrollment": enrollment_row(enrollment)}


def update(caller: Caller, host_id, data: dict) -> dict:
    """Change the settings of a host, as its Settings tab (administrators); a setting left out
    keeps its value."""
    caller.require_write()
    if not data:
        raise BadRequest(f"Send at least one setting among {', '.join(SETTING_FIELDS)}.")
    return _detail(caller, HostCrud(caller.user).update(host_id, _settings(data)))


def delete(caller: Caller, host_id) -> dict:
    """Delete a host (administrators); 409 ``in_use`` while labs are assigned to it."""
    caller.require_write()
    return {"deleted": HostCrud(caller.user).delete(host_id)}


def issue_token(caller: Caller, host_id) -> dict:
    """Issue a new enrollment token for a host, as Generate a new token or Reinstall daemon
    (administrators): the previous token stops working. Returns the token and the install
    command: a secret, shown this once."""
    caller.require_write()
    enrollment = HostCrud(caller.user).issue_token(host_id)
    return {"host": _detail(caller, enrollment.host), "enrollment": enrollment_row(enrollment)}


def revoke(caller: Caller, host_id) -> dict:
    """Revoke the daemon of a host (administrators): cut off at once, a new installation with
    a new token is needed. 409 ``refused`` when no daemon credential is active."""
    caller.require_write()
    return _detail(caller, HostCrud(caller.user).revoke(host_id))


def _queued(operation) -> dict:
    """Return the answer of an action that queued an operation."""
    return {"operation": serialize.operation_row(operation)}


# External management networks.


def _network_row(row: dict) -> dict:
    """Return an external network with its state on the host and the labs that use it."""
    network, state = row["network"], row["state"]
    return {
        "id": network.pk,
        "docker_network": network.docker_network,
        "subnet": network.subnet,
        "gateway": network.gateway or None,
        "description": network.description,
        "state": state.status,
        "host_subnet": state.subnet or None,
        "host_address": state.host_address or None,
        "labs": [{"id": lab.pk, "name": lab.name} for lab in row["labs"]],
    }


def list_networks(caller: Caller, host_id) -> dict:
    """Return the external networks of a host as its Settings tab lists them, and the Docker
    networks of its last inventory not declared yet (administrators)."""
    host = HostCrud(caller.user).host(host_id)
    return {
        "results": [_network_row(row) for row in external_network_rows(host)],
        "undeclared": [
            {"name": item.get("name"), "subnet": item.get("subnet") or None}
            for item in undeclared_networks(host)
        ],
    }


def _network_data(data: dict) -> dict:
    """Return ``data``, refused (400) when it names something that is not a network field."""
    unknown = sorted(set(data) - set(NETWORK_FIELDS))
    if unknown:
        raise BadRequest(
            f"Unknown fields: {', '.join(unknown)}. A network takes {', '.join(NETWORK_FIELDS)}."
        )
    return data


def _network_answer(caller: Caller, host_id, network_id) -> dict:
    """Return one network as the list gives it."""
    host = HostCrud(caller.user).host(host_id)
    row = next(row for row in external_network_rows(host) if row["network"].pk == network_id)
    return _network_row(row)


def add_network(caller: Caller, host_id, data: dict) -> dict:
    """Declare an external management network of a host, as its dialog (administrators):
    ``docker_network``, ``subnet``, ``gateway``, ``description``."""
    caller.require_write()
    network = HostCrud(caller.user).save_network(host_id, _network_data(data))
    return _network_answer(caller, host_id, network.pk)


def change_network(caller: Caller, host_id, network_id, data: dict) -> dict:
    """Change an external network (administrators): a field left out keeps its value; the name
    and the subnet of a network labs use cannot change."""
    caller.require_write()
    if not data:
        raise BadRequest(f"Send at least one field among {', '.join(NETWORK_FIELDS)}.")
    network = HostCrud(caller.user).save_network(host_id, _network_data(data), network_id)
    return _network_answer(caller, host_id, network.pk)


def remove_network(caller: Caller, host_id, network_id) -> dict:
    """Remove the declaration of an external network (administrators); the Docker network on
    the host stays. 409 ``in_use`` while labs use it."""
    caller.require_write()
    return {"removed": HostCrud(caller.user).remove_network(host_id, network_id)}


# Images.


def image_row(row: HostImageRow) -> dict:
    """Return an image of the library as the Images tab compares it with the host."""
    return {
        "id": row.image.pk,
        "reference": row.image.reference,
        "size_bytes": row.image.size_bytes,
        "present": row.present,
        "loaded_at": serialize.when(row.loaded_at),
        "transfer": row.transfer or None,
        "older_copy": row.is_older_copy,
    }


def image_rows(caller: Caller, host_id, query) -> list:
    """Return the image rows of a host (``q``: the reference contains, ``show``: ``present``
    or ``missing``), for a paged list (administrators)."""
    return HostCrud(caller.user).images(
        host_id, str(query.get("q") or "").strip(), str(query.get("show") or "")
    )


def push_image(caller: Caller, host_id, data: dict) -> dict:
    """Send an image of the library to a host ahead of a lab start (administrators): ``image``
    is its id (list_images). Returns the operation."""
    caller.require_write()
    image = data.get("image")
    if not isinstance(image, int) or isinstance(image, bool):
        raise BadRequest("image must be the id of a ready image of the library.")
    return _queued(HostCrud(caller.user).push_image(host_id, image))


def remove_image(caller: Caller, host_id, image_id) -> dict:
    """Remove an image from a host, kept in the library (administrators). Returns the
    operation; 409 ``refused`` while a deployed lab of the host uses it."""
    caller.require_write()
    return _queued(HostCrud(caller.user).remove_image(host_id, image_id))


# Volumes.


def list_volumes(caller: Caller, host_id) -> dict:
    """Return the Volumes tab of a host (administrators): the volumes of the apps of its labs,
    then the orphans (volumes labelled by NetStudio that no lab owns), with the sizes known."""
    host = HostCrud(caller.user).host(host_id)
    volumes = (
        NodeVolume.objects.filter(lab__host=host)
        .select_related("lab", "node")
        .order_by("lab__name", "id")
    )
    return {
        "lab_volumes": [
            {
                "id": volume.pk,
                "lab": {"id": volume.lab_id, "name": volume.lab.name},
                "node": volume.node.name if volume.node_id else None,
                "name": volume.name,
                "docker_name": volume.docker_name,
                "status": volume.status,
                "size_bytes": volume.size_bytes,
            }
            for volume in volumes
        ],
        "orphans": [
            {
                "name": orphan.name,
                "lab_id": orphan.lab_id,
                "size_bytes": orphan.size_bytes,
                "seen_at": serialize.when(orphan.seen_at),
                "removing": orphan_removal(host, orphan.name) is not None,
            }
            for orphan in host.orphan_volumes.order_by("name")
        ],
        "disk_free_gb": host.host_facts.disk_free_gb,
    }


def remove_volume(caller: Caller, host_id, name: str) -> dict:
    """Remove an orphan volume of a host with its data (administrators). Returns the
    operation."""
    caller.require_write()
    return _queued(HostCrud(caller.user).remove_volume(host_id, name))


# Checks.


def check_rows(caller: Caller, host_id, query):
    """Return the checks of a host, newest first, for a paged list (administrators):
    ``status`` ``ok`` or ``error`` keeps those."""
    return HostCrud(caller.user).checks(host_id, str(query.get("status") or ""))


def check_row(check: HostCheck) -> dict:
    """Return a check of a host as the Checks tab shows it."""
    return {
        "id": check.pk,
        "ok": check.ok,
        "summary": check.summary,
        "created_at": serialize.when(check.created_at),
        "facts": check.facts or {},
    }


# Labs started by hand (the Unmanaged tab and its Manage dialog).


def list_unmanaged(caller: Caller, host_id) -> dict:
    """Return the labs started by hand on a host as the Unmanaged tab groups them
    (administrators): one row per group, with the labs grouped in it."""
    host = HostCrud(caller.user).host(host_id)
    return {
        "results": [
            {
                "name": row.name,
                "nodes": [node.get("name") for node in row.nodes or []],
                "network": row.network or None,
                "subnet": row.subnet or None,
                "topology_file": row.topology_file or None,
                "grouped": [lab.name for lab in row.group],
                "managed_as": (
                    {"id": row.managed_as_id, "name": row.managed_as.name}
                    if row.managed_as_id
                    else None
                ),
                "seen_at": serialize.when(row.seen_at),
            }
            for row in unmanaged_rows(host)
        ]
    }


def read_unmanaged(caller: Caller, host_id, name: str) -> dict:
    """Ask the daemon to read a lab started by hand (its topology file, startup
    configurations, images and addresses): the first step of Manage. Returns the operation;
    its id is the ``operation`` of ``unmanaged_proposal`` and ``manage_unmanaged``."""
    caller.require_write()
    return _queued(ManageCrud(caller.user).read(host_id, name))


def _node_row(row) -> dict:
    """Return one node of a Manage proposal."""
    return {
        "name": row.name,
        "kind": row.kind,
        "image_file": row.image_file or None,
        "library_image": row.library.reference if row.library is not None else None,
        "image_used": row.image_used or None,
        "template": row.template or None,
        "refused": row.refused,
        "mgmt_on": row.mgmt_on,
        "old_address": row.old_address or None,
        "proposed_address": row.proposed or None,
        "startup_config": row.has_config,
        "config_error": row.config_error or None,
        "old_addresses_in_config": list(row.old_in_config),
        "kept_settings": list(row.kept),
        "ports": [
            {
                "node_port": port.node_port,
                "protocol": port.protocol,
                "host_port": port.host_port,
                "kept": port.kept,
                "reason": port.reason or None,
            }
            for port in row.ports
        ],
    }


def proposal(caller: Caller, host_id, name: str, query) -> dict:
    """Return the Manage proposal of a read (``operation``), as the dialog shows it: nodes with
    their image and proposed address, the subnet, the management network, warnings, the images
    to add to the library, and the commands that stop the lab started by hand. 409 ``pending``
    while the daemon reads (ask again), ``read_failed`` with the reason."""
    hand_run = ManageCrud(caller.user).hand_run(host_id, name)
    found = ManageCrud(caller.user).proposal(
        host_id, name, query.get("operation"), query.get("mgmt_network")
    )
    return {
        "lab": hand_run.name,
        "topology_file": found.topology_file,
        "can_manage": found.can_manage,
        "subnet": str(found.subnet) if found.subnet is not None else None,
        "subnet_error": found.subnet_error or None,
        "old_subnet": found.old_subnet or None,
        "keeps_subnet": found.keeps_subnet,
        "mgmt_network": found.network_choice,
        "mgmt_networks": [
            {"id": network.pk, "docker_network": network.docker_network}
            for network in found.networks
        ],
        "gateway": found.gateway or None,
        "nodes": [_node_row(row) for row in found.nodes],
        "links": found.links,
        "left_out": [{"node": node, "lab": lab} for node, lab in found.left_out],
        "errors": [str(notice) for notice in found.result.errors],
        "warnings": [str(notice) for notice in found.warnings],
        "images_to_add": [
            {
                "reference": item["reference"],
                "registry": item["registry"].name if item["registry"] is not None else None,
                "nodes": item["nodes"],
            }
            for item in found.images_to_add
        ],
        "destroy_commands": [
            destroy_command(lab) for lab in [hand_run, *hand_run.grouped.order_by("name")]
        ],
    }


def manage_unmanaged(caller: Caller, host_id, name: str, data: dict) -> dict:
    """Create a draft lab from a lab started by hand, as the Manage dialog: ``operation`` (the
    read), ``lab_name`` (the new lab), ``addresses`` (node: address, empty for Automatic;
    default the proposed ones), ``mgmt_network``, ``subnet`` (the one of the proposal). With
    ``restart`` true it also stops the lab started by hand (containers removed, volumes kept),
    then starts the new lab: ``confirm_destroy`` must then be the name of the lab started by
    hand."""
    caller.require_write()
    crud = ManageCrud(caller.user)
    data = {**{k: v for k, v in data.items() if k != "lab_name"}, "name": data.get("lab_name")}
    if "addresses" not in data and data.get("operation") is not None:
        found = crud.proposal(host_id, name, data.get("operation"), data.get("mgmt_network"))
        data = {**data, "addresses": {row.name: row.proposed for row in found.nodes}}
    managed = crud.manage(host_id, name, data)
    return {
        "lab": serialize.lab_summary(managed.lab),
        "notes": managed.notes,
        "destroy": (
            serialize.operation_row(managed.destroy) if managed.destroy is not None else None
        ),
        "destroy_error": managed.destroy_error or None,
    }


def list_hosts(caller: Caller) -> list[dict]:
    """Return the hosts: in full for administrators, the new lab choices for lab users."""
    show = serialize.host_detail if caller.is_admin else serialize.host_choice
    return [show(choice) for choice in HostCrud(caller.user).list()]


def get_host(caller: Caller, host_id) -> dict:
    """Return one host (state, facts, external networks, labs started by hand for admins)."""
    choice = HostCrud(caller.user).get(host_id)
    return serialize.host_detail(choice) if caller.is_admin else serialize.host_choice(choice)


def maintenance(caller: Caller, host_id, data: dict) -> dict:
    """Put a host in maintenance or end it (administrators)."""
    caller.require_write()
    on = data.get("maintenance")
    if not isinstance(on, bool):
        raise BadRequest("maintenance must be true or false.")
    host = HostCrud(caller.user).set_maintenance(host_id, on)
    return serialize.host_detail(HostCrud(caller.user).get(host.pk))


def refresh_host(caller: Caller, host_id) -> dict:
    """Ask the daemon of a host for a fresh report (administrators): versions, facts, checks."""
    caller.require_write()
    return {"operation": serialize.operation_row(HostCrud(caller.user).refresh(host_id))}


def prune(caller: Caller, host_id, data: dict) -> dict:
    """Free disk space on a host (administrators): ``types`` among ``CHOICE_KEYS``."""
    caller.require_write()
    operation = HostCrud(caller.user).prune(host_id, data.get("types"))
    return {"operation": serialize.operation_row(operation)}
