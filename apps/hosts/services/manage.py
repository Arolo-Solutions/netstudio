"""Manage a lab started by hand: copy it into a NetStudio lab, then redeploy.

NetStudio never takes over running containers: its labs have their own management bridge,
isolation rules and lab folder. Manage copies the lab instead:

1. ``request_read`` queues ``lab.read_topology``: the daemon reads the topology file
   of the lab (``clab-topo-file`` label), the ``startup-config`` files it names, and the image
   id and management address of every container of the group (``UnmanagedLab.grouped_in``).
2. ``build_proposal`` turns the result into what the dialog shows: the nodes with the library
   image matched by id or layers (``library_image``), the warnings of the import, a
   lab subnet and a re-addressing proposal (same last byte in the lab subnet), and the
   startup configurations that hold an old management address.
3. ``manage`` creates the ``draft`` lab on the host with ``import_lab``: the subnet is
   reserved at once (``Lab.mgmt_subnet``), the fixed addresses are the ones of the dialog, the
   configurations become the first saved version of each node (origin "Host"), the named
   volumes of its apps take over the Docker volumes of the host with their data
   (``host_volumes``), and every lab of the group is marked ``managed_as`` the new lab.
"""

import contextlib
import ipaddress
import logging
from dataclasses import dataclass, field

import yaml
from django.core.exceptions import ValidationError
from django.db import transaction

from apps.catalog.images.services.archive import diff_ids
from apps.catalog.images.services.reference import InvalidReference, find_registry, split_reference
from apps.catalog.models import DOCKER_HUB_URL, Image, Template
from apps.core.allowed import denied_templates
from apps.daemonapi.payloads import BadPayload, HostTopology, InventoryImage, read_host_topology
from apps.daemonapi.services.host_images import images_in_inventory
from apps.hosts.models import Host, HostExternalNetwork, UnmanagedLab
from apps.labs.models import Lab, Node, NodeVolume
from apps.labs.services.addressing import (
    AddressingError,
    move_into,
    old_addresses,
    reclaim_subnet,
)
from apps.labs.services.clab import (
    MGMT_NOT_IMPORTED,
    PULLED_AT_START,
    HostVolumes,
    ImportResult,
    Notice,
    import_lab,
    parse_clab_yaml,
)
from apps.labs.services.clab_files import HostFiles
from apps.labs.services.external import (
    ISOLATED,
    host_networks,
    matching_network,
    network_state,
    set_mgmt_network,
)
from apps.labs.services.topology import SaveResult
from apps.operations.models import Job, Operation
from apps.operations.services.operations import create_operation

logger = logging.getLogger(__name__)


class ManageRefused(Exception):
    """The lab cannot be created as asked; the message is shown in the dialog."""


def request_read(hand_run: UnmanagedLab, user) -> Operation:
    """Queue ``lab.read_topology`` for ``hand_run`` and its group; return the operation.

    A read of the same lab still queued or running is reused (the dialog opened twice).
    """
    payload: dict = {"lab": hand_run.name}
    also = sorted(lab.name for lab in hand_run.grouped.all())
    if also:
        payload["also"] = also
    current = (
        Operation.objects.filter(
            host=hand_run.host,
            kind=Operation.Kind.UNMANAGED_READ,
            status__in=Operation.ACTIVE_STATUSES,
            jobs__payload=payload,
        )
        .order_by("-pk")
        .first()
    )
    if current is not None:
        return current
    return create_operation(
        Operation.Kind.UNMANAGED_READ,
        host=hand_run.host,
        user=user,
        jobs=[(Job.Type.LAB_READ_TOPOLOGY, payload)],
        options={"unmanaged": hand_run.name},
    )


def read_operation(host: Host, operation_id) -> Operation | None:
    """Return the read operation ``operation_id`` of ``host``, or None."""
    try:
        operation_id = int(operation_id)
    except TypeError, ValueError:
        return None
    return Operation.objects.filter(
        pk=operation_id, host=host, kind=Operation.Kind.UNMANAGED_READ
    ).first()


def read_result(operation: Operation) -> tuple[HostTopology | None, str]:
    """Return the topology the daemon read and ``""``, or None and why there is none."""
    job = operation.jobs.order_by("sequence").first()
    if job is None:
        return None, "The read has no job."
    if job.status != Job.Status.SUCCEEDED:
        return None, job.error or operation.summary or "The daemon could not read the lab."
    try:
        return read_host_topology(job.result or {}), ""
    except BadPayload as exc:
        return None, f"The daemon sent a result NetStudio cannot read: {exc}"


def library_image(host: Host, image_id: str) -> Image | None:
    """Return the live library image of the container image ``image_id`` on ``host``, or None.

    The same config digest first; else the images of the last inventory of the host with that
    id, matched on their reference plus digest or layers (``images_in_inventory``);
    else any library image with the same layers (a hand-run lab often uses a short reference,
    ``ceos:4.35.3F``, of an image the library keeps under its registry reference).
    """
    if not image_id:
        return None
    live = Image.objects.live().filter(status=Image.Status.READY).order_by("reference")
    direct = live.filter(image_id=image_id).first()
    if direct is not None:
        return direct
    items = [
        InventoryImage(
            reference=str(item.get("reference", "")),
            id=str(item.get("id", "")),
            layers=tuple(item.get("layers") or ()),
        )
        for item in host.inventory_images
        if isinstance(item, dict) and item.get("id") == image_id
    ]
    if not items:
        return None
    match = live.filter(pk__in=images_in_inventory(items)).first()
    if match is not None:
        return match
    layers = next((list(item.layers) for item in items if item.layers), [])
    if not layers:
        return None
    return next((image for image in live if diff_ids(image) == layers), None)


def host_volumes(host: Host) -> HostVolumes:
    """Return the Docker volumes of ``host`` a lab imported by Manage can take over.

    The volumes NetStudio saw there with no lab behind them (``OrphanVolume``, rebuilt from
    each inventory), and the Docker names already owned by a volume of a lab.
    """
    known = dict(host.orphan_volumes.values_list("name", "size_bytes"))
    taken = frozenset(
        NodeVolume.objects.exclude(docker_name="").values_list("docker_name", flat=True)
    )
    return HostVolumes(known=known, taken=taken)


def kept_settings(node: dict) -> list[str]:
    """Name the settings of an imported ``node`` beyond its image, address and startup
    configuration, so that the Manage dialog shows what the copy keeps (a patched launch
    script bound into a FortiGate, its entrypoint...)."""
    kept = [f"file {item.get('path', '')}" for item in node.get("files") or []]
    if node.get("entrypoint"):
        kept.append("entrypoint")
    if node.get("cmd"):
        kept.append("cmd")
    commands = node.get("exec") or []
    if commands:
        kept.append(f"exec ({len(commands)})")
    if node.get("env"):
        kept.append("env " + ", ".join(sorted(node["env"])))
    if node.get("license"):
        kept.append("license")
    if node.get("type"):
        kept.append(f"type {node['type']}")
    if (node.get("credentials") or {}).get("username"):
        kept.append("credentials")
    kept += sorted(node.get("advanced") or {})
    return kept


@dataclass
class NodeRow:
    """One node of the topology file, as the dialog shows it."""

    name: str
    kind: str
    image_file: str
    #: The containerlab lab that runs it ("" without container).
    lab: str = ""
    image_id: str = ""
    library: Image | None = None
    #: Image the lab node gets when ``library`` is None: matched by name, or the template
    #: default (the import rules).
    image_used: str = ""
    template: str = ""
    refused: bool = False
    mgmt_on: bool = True
    old_address: str = ""
    #: Address proposed in the lab subnet, "" for Automatic.
    proposed: str = ""
    has_config: bool = False
    config_error: str = ""
    #: Old management addresses found in its startup configuration.
    old_in_config: list[str] = field(default_factory=list)
    #: Other settings taken from the file (files, entrypoint, exec...), named for the dialog.
    kept: list[str] = field(default_factory=list)
    #: Host ports the file gives for this node: kept, or changed with the reason.
    ports: list = field(default_factory=list)

    @property
    def field_name(self) -> str:
        """Name of the address field of the node in the dialog."""
        return f"addr_{self.name}"


@dataclass
class Proposal:
    """What the Manage dialog shows and the POST creates."""

    hand_run: UnmanagedLab
    topology_file: str
    result: ImportResult
    nodes: list[NodeRow]
    configs: dict[str, str]
    links: int = 0
    #: Links of the file (``links`` is what the import keeps: no link to a refused node).
    file_links: int = 0
    #: Containers of the group whose node is in no topology file: left out (node, lab).
    left_out: list[tuple[str, str]] = field(default_factory=list)
    subnet: ipaddress.IPv4Network | None = None
    subnet_error: str = ""
    old_subnet: str = ""
    #: The external management network the lab goes on, None: isolated.
    external: HostExternalNetwork | None = None
    #: External networks of the host, for the "Management network" choice.
    networks: list[HostExternalNetwork] = field(default_factory=list)
    #: Address of the host on the external network (inventory), "" unknown.
    host_address: str = ""

    @property
    def images_to_add(self) -> list[dict]:
        """The images of the file that are not in the library, each with what to do about it: pull
        it from its registry when NetStudio knows the registry, else declare the registry first.

        ``{"reference", "host", "path", "tag", "registry", "nodes"}``; ``registry`` is the declared
        one (None: to declare), ``host`` its address. One entry per image, in node order.
        """
        found: dict[str, dict] = {}
        for row in self.nodes:
            reference = row.image_file
            if row.library is not None or row.refused or not reference:
                continue
            try:
                host, path, tag = split_reference(reference)
            except InvalidReference:
                continue
            entry = found.setdefault(
                reference,
                {
                    "reference": reference,
                    "host": host or DOCKER_HUB_URL,
                    "path": path,
                    "tag": tag,
                    "registry": find_registry(host or DOCKER_HUB_URL),
                    "nodes": [],
                },
            )
            entry["nodes"].append(row.name)
        return list(found.values())

    @property
    def keeps_subnet(self) -> bool:
        """True when the new lab gets the subnet of the lab started by hand."""
        return self.subnet is not None and str(self.subnet) == self.old_subnet

    @property
    def warnings(self) -> list:
        """The import warnings the dialog shows: the one on the images pulled at the start is
        left out, ``images_to_add`` lists them with a Pull button."""
        return [
            notice
            for notice in self.result.warnings
            if not notice.title.startswith(PULLED_AT_START)
        ]

    @property
    def network_choice(self) -> str:
        """Value of the "Management network" choice: ``isolated`` or the network id."""
        return str(self.external.pk) if self.external is not None else ISOLATED

    @property
    def gateway(self) -> str:
        """Gateway of the management network of the new lab."""
        if self.external is not None:
            return self.external.gateway
        return str(self.subnet.network_address + 1) if self.subnet is not None else ""

    @property
    def configs_with_old(self) -> list[NodeRow]:
        """Nodes whose startup configuration holds an old management address."""
        return [node for node in self.nodes if node.old_in_config]

    @property
    def can_manage(self) -> bool:
        """True when the lab can be created."""
        return self.result.ok and self.subnet is not None


def _network(value) -> ipaddress.IPv4Network | None:
    """Return ``value`` as an IPv4 network, or None."""
    try:
        network = ipaddress.ip_network(str(value), strict=False)
    except ValueError:
        return None
    return network if isinstance(network, ipaddress.IPv4Network) else None


def _group_ids(hand_run: UnmanagedLab) -> list[int]:
    """Return the ids of ``hand_run`` and of the labs grouped with it."""
    return [hand_run.pk, *hand_run.grouped.values_list("pk", flat=True)]


def _proposed_subnet(proposal: Proposal) -> tuple[ipaddress.IPv4Network | None, str]:
    """Return the subnet the lab would get now (not stored), or None and why: the subnet of
    the lab started by hand when it is free of anything else (``reclaim_subnet``)."""
    hand_run = proposal.hand_run
    try:
        with transaction.atomic():
            return reclaim_subnet(hand_run.host, proposal.old_subnet, _group_ids(hand_run)), ""
    except AddressingError as exc:
        return None, str(exc)


def pick_network(
    host: Host, choice: str | None, file_network: str, hand_run: UnmanagedLab
) -> HostExternalNetwork | None:
    """Return the external network the new lab goes on, None for isolated.

    ``choice`` is the dialog's: ``isolated``, the id of an external network of the host, or
    None for the default: the external network named like the ``mgmt.network`` of the file
    (else the management network of the containers), when the host declares it.
    """
    if choice == ISOLATED:
        return None
    if choice:
        return host.external_networks.filter(pk=choice).first() if choice.isdigit() else None
    return matching_network(host, file_network) or matching_network(host, hand_run.network)


def build_proposal(
    hand_run: UnmanagedLab, topology: HostTopology, choice: str | None = None, user=None
) -> Proposal:
    """Return the Manage proposal of ``hand_run`` from what the daemon read (see the module).

    ``choice`` is the management network picked in the dialog (``pick_network``); ``user``: who
    manages the lab, for the templates they may use.
    """
    host = hand_run.host
    group = [hand_run, *hand_run.grouped.all()]
    containers = {}
    for lab in group:
        for node in lab.nodes:
            containers[node.get("name", "")] = (lab.name, node.get("image_id", ""))
    document = None
    with contextlib.suppress(yaml.YAMLError):
        # An unreadable file is reported by the import below.
        document = yaml.safe_load(topology.topology)
    specs = {}
    if isinstance(document, dict) and isinstance(document.get("topology"), dict):
        nodes = document["topology"].get("nodes")
        if isinstance(nodes, dict):
            specs = nodes
    rows = []
    for name in sorted(specs, key=str):
        spec = specs[name]
        if spec is None:
            spec = specs[name] = {}
        if not isinstance(spec, dict):
            continue
        lab_name, inventory_id = containers.get(str(name), ("", ""))
        row = NodeRow(
            name=str(name),
            kind=str(spec.get("kind") or ""),
            image_file=str(spec.get("image") or ""),
            lab=lab_name,
            image_id=topology.images.get(str(name)) or inventory_id,
            old_address=str(spec.get("mgmt-ipv4") or topology.addresses.get(str(name), "")),
            has_config=str(name) in topology.configs,
            config_error=topology.config_errors.get(str(name), ""),
        )
        row.library = library_image(host, row.image_id)
        if row.library is not None:
            spec["image"] = row.library.reference
        if row.has_config or row.config_error:
            # A saved version, or a warning of its own: not "ignored" by the import (an empty
            # value, so that no kind or default startup-config applies either).
            spec["startup-config"] = ""
        rows.append(row)
    text = topology.topology
    if specs:
        text = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    # Files read next to the topology: node files of binds:, license files.
    result = parse_clab_yaml(
        text,
        HostFiles(topology.files, topology.file_errors),
        host,
        host_volumes(host),
        denied=denied_templates(user),
    )
    # The dialog proposes the addresses in the lab subnet: the import's note does not apply.
    result.warnings = [n for n in result.warnings if n.title != MGMT_NOT_IMPORTED]
    by_name = {node["name"]: node for node in result.payload.get("nodes", [])}
    slugs = {node["template"] for node in by_name.values()}
    templates = {t.slug: t for t in Template.objects.filter(slug__in=slugs)}
    for row in rows:
        node = by_name.get(row.name)
        row.refused = node is None
        if node is not None:
            row.template = node["template"]
            row.mgmt_on = node["mgmt_on"]
            row.image_used = node["image_reference"]
            row.kept = kept_settings(node)
            row.ports = [choice for choice in result.ports if choice.node == row.name]
        template = templates.get(row.template)
        if row.has_config and template is not None and not template.keeps_configs:
            row.has_config = False
            row.config_error = (
                f"template {template.name} is an app, apps keep no saved configuration: the"
                " node boots with the template default"
            )
        if row.config_error:
            result.warnings.append(
                Notice(f"startup-config: not kept for {row.name}", row.config_error)
            )
    proposal = Proposal(
        hand_run=hand_run,
        topology_file=topology.topology_file,
        result=result,
        nodes=rows,
        # Inline startup-config text of the file, then the files read on the host.
        configs={
            **result.startup_configs,
            **{row.name: topology.configs[row.name] for row in rows if row.has_config},
        },
        links=len(result.payload.get("links", [])),
    )
    if isinstance(document, dict) and isinstance(document.get("topology"), dict):
        file_links = document["topology"].get("links")
        proposal.file_links = len(file_links) if isinstance(file_links, list) else 0
    declared = {row.name for row in rows}
    proposal.left_out = sorted(
        (node, lab) for node, (lab, _) in containers.items() if node and node not in declared
    )
    mgmt = document.get("mgmt") if isinstance(document, dict) else None
    old_subnet = _network(mgmt.get("ipv4-subnet")) if isinstance(mgmt, dict) else None
    if old_subnet is None:
        old_subnet = _network(hand_run.subnet) if hand_run.subnet else None
    proposal.old_subnet = str(old_subnet) if old_subnet else ""
    file_network = str(mgmt.get("network") or "") if isinstance(mgmt, dict) else ""
    proposal.networks = host_networks(host)
    proposal.external = pick_network(host, choice, file_network, hand_run)
    if proposal.external is not None:
        _external_addresses(proposal, rows)
        return proposal
    proposal.subnet, proposal.subnet_error = _proposed_subnet(proposal)
    known = {row.old_address for row in rows if row.old_address}
    for row in rows:
        if proposal.subnet is not None and row.mgmt_on and row.old_address and not row.refused:
            row.proposed = move_into(proposal.subnet, row.old_address)
        if row.has_config and not proposal.keeps_subnet:
            row.old_in_config = old_addresses(topology.configs[row.name], old_subnet, known)
    return proposal


def _external_addresses(proposal: Proposal, rows: list[NodeRow]) -> None:
    """Propose the addresses of the lab on its external network: the same ones.

    No re-addressing and no old address in the configurations: the nodes keep the addresses
    they have today. One outside the subnet, or the gateway or the host address, is left
    Automatic.
    """
    network = proposal.external
    proposal.subnet = network.network
    if proposal.subnet is None:
        proposal.subnet_error = (
            f"The subnet {network.subnet} of {network.docker_network} is invalid."
        )
        return
    proposal.host_address = network_state(network).host_address
    reserved = {network.gateway, proposal.host_address}
    for row in rows:
        if not row.mgmt_on or not row.old_address or row.refused:
            continue
        try:
            address = ipaddress.IPv4Address(row.old_address)
        except ValueError:
            continue
        if (
            address in proposal.subnet
            and address not in (proposal.subnet.network_address, proposal.subnet.broadcast_address)
            and row.old_address not in reserved
        ):
            row.proposed = row.old_address


def check_addresses(proposal: Proposal, values: dict[str, str]) -> dict[str, str]:
    """Return the error of each address field of ``values`` (node: text), or an empty dict.

    An address is optional (Automatic); a given one is a host address of the lab subnet,
    not its gateway, and used by one node only.
    """
    errors = {}
    seen: dict[str, str] = {}
    subnet = proposal.subnet
    for row in proposal.nodes:
        value = values.get(row.name, "").strip()
        if not value or row.refused or not row.mgmt_on:
            continue
        try:
            address = ipaddress.IPv4Address(value)
        except ValueError:
            errors[row.name] = f"{value} is not an IPv4 address."
            continue
        if subnet is None or address not in subnet:
            errors[row.name] = f"{value} is not in the lab subnet {subnet}."
        elif address in (subnet.network_address, subnet.broadcast_address):
            errors[row.name] = f"{value} is not a host address of {subnet}."
        elif str(address) == proposal.gateway:
            errors[row.name] = f"{value} is the gateway of the management network."
        elif proposal.host_address and str(address) == proposal.host_address:
            errors[row.name] = f"{value} is the address of the host on the network."
        elif str(address) in seen:
            errors[row.name] = f"{value} is already given to {seen[str(address)]}."
        else:
            seen[str(address)] = row.name
    return errors


def check_name(host: Host, name: str, user) -> str:
    """Return why ``name`` cannot be the name of the new lab on ``host``, or ``""``."""
    try:
        Lab(name=name, host=host, owner=user).full_clean(exclude=["owner"])
    except ValidationError as exc:
        return " ".join(exc.messages)
    return ""


def manage(
    proposal: Proposal, name: str, addresses: dict[str, str], subnet_shown: str, user
) -> tuple[Lab, SaveResult]:
    """Create the ``draft`` lab of ``proposal`` on its host, owned by ``user``.

    ``addresses`` are the checked fields of the dialog (node: address, "" for Automatic).
    The subnet is allocated again under the host lock: when it is no longer the one the
    dialog showed (``subnet_shown``, given to another lab meanwhile), ``ManageRefused``.
    Raises the ``import_lab`` errors too (``TopologyInvalid``, ``PayloadError``,
    ``TopologyError``).
    """
    hand_run = proposal.hand_run
    host = hand_run.host
    payload_nodes = proposal.result.payload["nodes"]
    for node in payload_nodes:
        if not node["mgmt_on"]:
            continue
        address = addresses.get(node["name"], "").strip()
        node["mgmt_mode"] = Node.MgmtMode.FIXED if address else Node.MgmtMode.AUTO
        node["mgmt_ipv4"] = address or None
    with transaction.atomic():
        if proposal.external is not None:
            # An external management network: its subnet, nothing reserved.
            subnet = proposal.subnet
        else:
            try:
                subnet = reclaim_subnet(host, proposal.old_subnet, _group_ids(hand_run))
            except AddressingError as exc:
                raise ManageRefused(str(exc)) from exc
        if str(subnet) != subnet_shown:
            raise ManageRefused(
                f"The subnet {subnet_shown} was given to another lab meanwhile: the addresses"
                f" are proposed again in {subnet}. Check them, then Manage."
            )
        lab = Lab(name=name, host=host, owner=user, mgmt_subnet=str(subnet))
        set_mgmt_network(lab, proposal.external)
        saved = import_lab(proposal.result, lab, user, startup_configs=proposal.configs)
        UnmanagedLab.objects.filter(pk__in=_group_ids(hand_run)).update(managed_as=lab)
    logger.info(
        "Lab %s created on host %s from the lab started by hand %s (%d nodes, subnet %s)",
        lab.pk,
        host.pk,
        hand_run.name,
        len(payload_nodes),
        subnet,
    )
    return lab, saved


def check_destroyable(hand_run: UnmanagedLab) -> Host:
    """Return the host of ``hand_run``, or raise ``ManageRefused`` when its daemon is not online
    (checked before the lab is created: a destroy left waiting is not what the user confirmed).
    """
    host = Host.objects.get(pk=hand_run.host_id)
    if host.status != Host.Status.ONLINE:
        raise ManageRefused(
            f"Host {host.name} is {host.get_status_display().lower()}: the lab started by hand"
            " cannot be stopped now. Nothing was created."
        )
    return host


def request_destroy(hand_run: UnmanagedLab, lab: Lab, topology_file: str, user) -> Operation:
    """Queue the destroy of ``hand_run`` on its host for the new ``lab``; return the operation.

    "Manage and restart": ``lab.destroy_unmanaged`` removes the containers of the lab
    started by hand and the labs grouped with it, by the topology file Manage read, keeping the
    volumes. The operation is about ``lab`` (a draft): when it succeeds, ``lab`` starts
    (``apps.operations.unmanaged_results``); when it fails, ``lab`` stays a draft. The daemon
    must be online: a destroy that waits in a queue is not what the user confirmed.
    """
    host = check_destroyable(hand_run)
    payload: dict = {"lab": hand_run.name, "topology_file": topology_file}
    also = sorted(other.name for other in hand_run.grouped.all())
    if also:
        payload["also"] = also
    operation = create_operation(
        Operation.Kind.UNMANAGED_DESTROY,
        host=host,
        lab=lab,
        user=user,
        jobs=[(Job.Type.LAB_DESTROY_UNMANAGED, payload)],
        options={"unmanaged": hand_run.name, "restart": True},
    )
    operation.append_log(
        [
            f"Manage and restart of {hand_run.name} asked by {user.get_username()}: the lab"
            f" started by hand is stopped ({topology_file}, volumes kept), then {lab.name}"
            " starts."
        ]
    )
    logger.info(
        "Lab %s: destroy of the lab started by hand %s queued (operation %s)",
        lab.pk,
        hand_run.name,
        operation.pk,
    )
    return operation
