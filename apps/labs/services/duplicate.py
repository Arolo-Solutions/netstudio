"""Duplicate a lab, on the same host or another one.

The copy is a new ``draft`` lab owned by the user who duplicates: same description, tags,
lab settings, topology (nodes, links, layout), port forward rules, volume definitions and the
current saved configuration of each node. Not copied: shares, the data of the volumes (the
copy starts with empty volumes), the management subnet and the automatic addresses (allocated
at the first start), the host ports (allocated again) and the Git repository link.
On another host, a fixed management address outside the pool of that host becomes automatic
(``Lab.addresses_made_automatic`` names the nodes), so the copy starts there. A copy with
fixed addresses gets its own subnet at once, and they move into it as at an import
(``_own_subnet``): on the same host, the subnet of the source cannot be shared.

The topology goes through ``save_topology`` as a payload of new elements, so the copy is
validated and its host ports allocated like a save from the studio.
"""

import ipaddress
import logging

from django.core.files.base import ContentFile
from django.db import transaction

from apps.labs.models import Lab, Node, NodeConfig, PortForward
from apps.labs.services.clab import ImportResult, readdress
from apps.labs.services.external import set_mgmt_network
from apps.labs.services.lab_packs import copy_packs
from apps.labs.services.labs import create_lab
from apps.labs.services.topology import lab_payload, save_topology

logger = logging.getLogger(__name__)


def copy_name(lab: Lab) -> str:
    """Return the name proposed for a copy of ``lab``: ``<name>-copy``, within 63 characters."""
    suffix = "-copy"
    return lab.name[: 63 - len(suffix)] + suffix


def _new_id(kind: str, row_id: int) -> str:
    """Return the client id of the copy of a stored element."""
    return f"new-{kind}-{row_id}"


def copy_payload(lab: Lab) -> dict:
    """Return the topology of ``lab`` as a payload of new elements, host ports left out.

    Startup versions are left out too: the copies of the configurations do not exist yet
    (``duplicate_lab`` sets them once copied). Automatic addresses are dropped, and so are the
    rules pending removal of a deployed lab.
    """
    payload = lab_payload(lab)
    payload["expected_version"] = None
    for node in payload["nodes"]:
        node["id"] = _new_id("node", node["id"])
        node["startup_version"] = None
        if node["mgmt_mode"] != Node.MgmtMode.FIXED:
            node["mgmt_ipv4"] = None
        # A rule pending removal is gone once its lab stops: the copy must not bring it back.
        node["forwards"] = [
            forward
            for forward in node["forwards"]
            if forward.get("status") != PortForward.Status.PENDING_REMOVE
        ]
        for forward in node["forwards"]:
            forward["id"] = _new_id("forward", forward["id"])
            forward["host_port"] = None
        for volume in node["volumes"]:
            volume["id"] = _new_id("volume", volume["id"])
        for node_file in node.get("files", []):
            node_file["id"] = _new_id("file", node_file["id"])
    for link in payload["links"]:
        link["id"] = _new_id("link", link["id"])
        link["a_node"] = _new_id("node", link["a_node"])
        link["b_node"] = _new_id("node", link["b_node"])
    # Stack instances are copied as new ones: the copy gets its own secrets (its volumes start
    # empty, so no data was made with the old ones).
    for stack in payload["stacks"]:
        stack["id"] = _new_id("stack", stack["id"])
    for node in payload["nodes"]:
        if node["stack"] is not None:
            node["stack"] = _new_id("stack", node["stack"])
    return payload


def current_configs(node: Node) -> list[NodeConfig]:
    """Return the saved configurations of ``node`` a copy keeps: latest and the boot version."""
    configs = []
    latest = node.configs.order_by("-version").first()
    if latest is not None:
        configs.append(latest)
    chosen = node.startup_version
    if chosen is not None and chosen.node_id == node.pk and chosen not in configs:
        configs.append(chosen)
    return configs


def _copy_config(config: NodeConfig, node: Node, user) -> NodeConfig:
    """Copy one saved configuration onto ``node``, file included, same version number."""
    copy = NodeConfig(
        node=node,
        version=config.version,
        content=config.content,
        sha256=config.sha256,
        origin=config.origin,
        comment=config.comment,
        pinned=config.pinned,
        created_by=user,
    )
    if config.file:
        with config.file.open("rb") as source:
            copy.file.save(config.file.name.rsplit("/", 1)[-1], ContentFile(source.read()), False)
    copy.save()
    return copy


def _outside_pool(payload: dict, host) -> list[str]:
    """Make automatic the fixed addresses of ``payload`` outside the pool of ``host``.

    Return the names of the nodes changed. An address the pool cannot hold could never be
    used on that host (duplicate to any host).
    """
    try:
        pool = ipaddress.ip_network(host.mgmt_pool, strict=False)
    except ValueError:
        return []
    changed = []
    for node in payload["nodes"]:
        address = node.get("mgmt_ipv4")
        if node["mgmt_mode"] != Node.MgmtMode.FIXED or not address:
            continue
        if ipaddress.ip_address(address) not in pool:
            node["mgmt_mode"] = Node.MgmtMode.AUTO
            node["mgmt_ipv4"] = None
            changed.append(node["name"])
    return sorted(changed)


def _own_subnet(source: Lab, lab: Lab, payload: dict) -> list[str]:
    """Reserve a management subnet for the isolated copy ``lab`` and move its fixed addresses
    into it, as an import does (``readdress``): each keeps its last byte.

    Without it, a copy on the same host would hold the fixed addresses of ``source``, in the
    subnet of ``source``: it could never start (two labs never share a subnet). On another
    host, the block of the addresses is reserved when it is free there, so nothing moves.
    Return the warnings of the re-addressing, one line each. ``lab`` is saved.
    """
    if lab.mgmt_external_id:
        return []
    avoid = []
    if lab.host_id == source.host_id and not source.mgmt_subnet:
        # Not started yet: the source takes the block of its fixed addresses at its start.
        prefix = lab.host.mgmt_prefix_len
        avoid = [
            ipaddress.ip_network(f"{node['mgmt_ipv4']}/{prefix}", strict=False)
            for node in payload["nodes"]
            if node["mgmt_mode"] == Node.MgmtMode.FIXED and node.get("mgmt_ipv4")
        ]
    configs = {}
    for node in source.nodes.order_by("name"):
        latest = node.configs.order_by("-version").first()
        if latest is not None:
            configs[node.name] = latest.content
    result = ImportResult(payload=payload, startup_configs=configs, old_subnet=source.mgmt_subnet)
    readdress(result, lab, avoid)
    if lab.mgmt_subnet:
        lab.save(update_fields=["mgmt_subnet", "updated_at"])
    return [notice.title for notice in result.warnings]


def duplicate_lab(source: Lab, *, name: str, host, user) -> Lab:
    """Create the copy of ``source`` named ``name`` on ``host``, owned by ``user``.

    Raises the ``save_topology`` errors (``TopologyInvalid`` when the copy has a blocking
    error on that host); nothing is created then. The caller checks the name and the host.
    The copy carries ``addresses_made_automatic``: the nodes whose fixed address was outside
    the pool of another host, and ``address_warnings``: the fixed addresses moved into the
    subnet of the copy (``_own_subnet``).
    """
    with transaction.atomic():
        lab = Lab(
            name=name,
            host=host,
            description=source.description,
            tags=list(source.tags),
            mgmt_outbound=source.mgmt_outbound,
            update_images_at_start=source.update_images_at_start,
        )
        if source.mgmt_external_id and host.pk == source.host_id:
            # The same external management network; another host: isolated.
            set_mgmt_network(lab, source.mgmt_external)
        create_lab(lab, user)
        payload = copy_payload(source)
        lab.addresses_made_automatic = (
            _outside_pool(payload, host) if host.pk != source.host_id else []
        )
        lab.address_warnings = _own_subnet(source, lab, payload)
        # Each copied instance keeps the snapshot of its source, even if its stack changed or
        # was disabled since.
        copies = {_new_id("stack", instance.pk): instance for instance in source.stacks.all()}
        saved = save_topology(lab, payload, user, None, copies=copies)
        # The packs of the lab, at their versions.
        copy_packs(source, lab)
        new_nodes = {
            node.name: node for node in lab.nodes.select_related("template").order_by("name")
        }
        copied = 0
        for node in source.nodes.select_related("startup_version").order_by("name"):
            target = new_nodes.get(node.name)
            if target is None:
                continue
            if node.license_encrypted:
                # The payload never carries a license text: copied here.
                target.license_encrypted = node.license_encrypted
                target.license_filename = node.license_filename
                target.save(update_fields=["license_encrypted", "license_filename", "updated_at"])
            versions = {
                config.pk: _copy_config(config, target, user) for config in current_configs(node)
            }
            copied += len(versions)
            if node.startup_version_id in versions:
                target.startup_version = versions[node.startup_version_id]
                target.save(update_fields=["startup_version", "updated_at"])
    logger.info(
        "Lab %s duplicated as %s (%s) on host %s by %s: %d configuration(s), %d issue(s)",
        source.pk,
        lab.pk,
        lab.name,
        host.pk,
        user,
        copied,
        len(saved.validation.errors),
    )
    return lab
