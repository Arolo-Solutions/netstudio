"""Interfaces and validation of a lab topology.

``validate()`` lists every issue on the element it concerns. Errors keep a lab from starting
but not from being saved, except the *blocking* ones: those the database cannot store
(two nodes with one name, an interface or a fixed address used twice, a reference to a row of
another lab...). ``save_topology`` refuses a payload with a blocking error and writes nothing.
"""

import ipaddress
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from apps.accounts.roles import Role
from apps.catalog.images.services.archive import archive_file
from apps.catalog.images.services.resolve import candidate_registries, lookup
from apps.catalog.models import Image, Template
from apps.catalog.models.template_env import ENV_KEY
from apps.catalog.models.template_volume import is_valid_mount_path
from apps.catalog.services.templates import node_icon_choices
from apps.core.allowed import denied_templates
from apps.core.mixins import user_has_role
from apps.hosts.models import HostImage
from apps.labs.models import Lab, Link, Node, NodeConfig, NodeFile, NodeVolume, PortForward
from apps.labs.services import forwards as forward_rules
from apps.labs.services.external import network_state
from apps.labs.services.topology.options import option_issues
from apps.labs.services.topology.payload import (
    ElementId,
    ForwardSpec,
    LinkSpec,
    NodeSpec,
    Topology,
    VolumeSpec,
    is_client_id,
    lab_payload,
    parse_payload,
    target,
)
from apps.labs.services.topology.stacks import stack_issues

#: Letters, digits and ``-``: the names of nodes and of volumes.
_NAME = re.compile(r"^[A-Za-z0-9-]+\Z")
#: Longest values the columns hold.
_MAX_NAME = 63
_MAX_LABEL = 100
#: Most ``exec`` commands of a node, and the longest one.
_MAX_EXEC = 50
_MAX_EXEC_COMMAND = 1000
_MAX_INTERFACE = 50
_MAX_IMAGE = 400
_MAX_PATH = 255
_MAX_CPU = Decimal("999.99")
_MTU_RANGE = (576, 65535)
#: Memory limit of a node, in MB: 0.01 to 1024 GB as the template form (typed in GB).
_MEMORY_MB = (10, 1024 * 1024)
_MB = 1024**2
#: Warning codes that can make the start refuse the lab: an image the start cannot
#: send to the host (no archive in the library), unless a new copy is pulled at start.
START_BLOCKING_WARNINGS = frozenset({"image_not_sendable"})


class NoFreeInterface(ValueError):
    """Every data interface of the node already carries a link."""


@dataclass(frozen=True)
class Issue:
    """A validation error or warning on one element.

    ``target`` is ``node:<id>``, ``link:<id>`` or ``lab``, with the payload id. ``blocking``
    (errors only, not sent to the client) marks an error the topology cannot be saved with.
    """

    target: str
    field: str | None
    code: str
    message: str
    blocking: bool = False

    def as_dict(self, error: bool = True) -> dict:
        """Return the issue in the answer format of the studio API; ``error`` false for a warning.

        ``blocks_start``: the issue makes the start refuse the lab, every error and the
        warnings of ``START_BLOCKING_WARNINGS``.
        """
        return {
            "target": self.target,
            "field": self.field,
            "code": self.code,
            "message": self.message,
            "blocks_start": error or self.code in START_BLOCKING_WARNINGS,
        }


@dataclass
class ValidationResult:
    """Errors (the lab cannot start) and warnings (non-blocking) of a topology."""

    errors: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when there is no error: the lab can start."""
        return not self.errors

    @property
    def blocking(self) -> list[Issue]:
        """The errors the topology cannot be saved with."""
        return [issue for issue in self.errors if issue.blocking]

    def as_dict(self) -> dict:
        """Return ``{"errors": [...], "warnings": [...]}``."""
        return {
            "errors": [issue.as_dict() for issue in self.errors],
            "warnings": [issue.as_dict(error=False) for issue in self.warnings],
        }


def interfaces(template: Template) -> list[str]:
    """Return the data interfaces of ``template``: ``if_max`` names from ``if_start``."""
    return [template.interface_name(position) for position in range(1, template.if_max + 1)]


def next_free_interface(node: Node) -> str:
    """Return the first interface of ``node`` that carries no link.

    Raises ``NoFreeInterface`` when all of them are used.
    """
    used = set(Link.objects.filter(a_node=node).values_list("a_interface", flat=True)) | set(
        Link.objects.filter(b_node=node).values_list("b_interface", flat=True)
    )
    for name in interfaces(node.template):
        if name not in used:
            return name
    raise NoFreeInterface(f"Every interface of {node.name} is already linked.")


def validate(
    lab: Lab, topology: Topology | None = None, user=None, copies: dict | None = None
) -> ValidationResult:
    """Check ``topology`` (default: the stored one) for ``lab``: topology,
    management network and volume rules.

    ``user`` is who reads the result: advice that needs the Images page (administrators only)
    tells anyone else to ask an administrator. None: the advice for an administrator.
    """
    if topology is None:
        topology = parse_payload(lab_payload(lab))
    return _Validator(lab, topology, user, copies).run()


class _Validator:
    """One validation run: loads what the rules need once, then checks every element."""

    def __init__(self, lab: Lab, topology: Topology, user=None, copies=None) -> None:
        """Load the templates, images, stored ids, configs and host data the rules read."""
        self.lab = lab
        self.user = user
        self.admin = user is None or user_has_role(user, (Role.ADMINISTRATOR,))
        self.topology = topology
        # New instances of a copied lab and the instances they copy (``duplicate``).
        self.copies = copies or {}
        self.result = ValidationResult()
        nodes = topology.nodes
        self.templates = {
            template.slug: template
            for template in Template.objects.filter(slug__in={node.template for node in nodes})
        }
        self.library = {
            image.reference: image
            for image in Image.objects.live().filter(
                status=Image.Status.READY, reference__in={n.image_reference for n in nodes}
            )
        }
        self.on_host = references_on_host(lab.host)
        self.icons = {value for value, _ in node_icon_choices()}
        self.node_stacks = dict(lab.nodes.values_list("pk", "stack_id"))
        self.stored_nodes = set(self.node_stacks)
        self.stored_templates = dict(lab.nodes.values_list("pk", "template__slug"))
        self.stored_links = set(lab.links.values_list("pk", flat=True))
        self.stored_forwards = set(lab.port_forwards.values_list("pk", flat=True))
        # The address of the host on an external management network, "" unknown.
        self.external_host_address = ""
        # Its --ip-range: containerlab refuses a node address outside it. None: whole subnet.
        self.external_range: ipaddress.IPv4Network | None = None
        if lab.is_external_mgmt:
            state = network_state(lab.mgmt_external, lab.host)
            self.external_host_address = state.host_address
            self.external_range = state.node_range
        # Rules pending removal: the save never writes them back, so they count for
        # nothing here even when the payload still carries them.
        self.removing = set(
            lab.port_forwards.filter(status=PortForward.Status.PENDING_REMOVE).values_list(
                "pk", flat=True
            )
        )
        self.stored_volumes = set(
            lab.volumes.filter(node__isnull=False)
            .exclude(status=NodeVolume.Status.REMOVE_PENDING)
            .values_list("pk", flat=True)
        )
        self.stored_files = set(NodeFile.objects.filter(node__lab=lab).values_list("pk", flat=True))
        versions = {node.startup_version for node in nodes if node.startup_version is not None}
        self.config_node = dict(
            NodeConfig.objects.filter(pk__in=versions, node__lab=lab).values_list("pk", "node_id")
        )
        self.other_ports = set(
            PortForward.objects.filter(host_id=lab.host_id)
            .exclude(lab=lab)
            .values_list("host_port", "protocol")
        )

    def error(
        self, element: str, field_name: str | None, code: str, message: str, blocking: bool = False
    ) -> None:
        """Add an error."""
        self.result.errors.append(Issue(element, field_name, code, message, blocking))

    def warning(self, element: str, field_name: str | None, code: str, message: str) -> None:
        """Add a warning."""
        self.result.warnings.append(Issue(element, field_name, code, message))

    def run(self) -> ValidationResult:
        """Check the nodes, then the links, then the whole lab."""
        names = Counter(node.name for node in self.topology.nodes)
        for node in self.topology.nodes:
            self.check_node(node, names)
        self.check_allowed_templates()
        self.check_fixed_addresses()
        self.check_host_ports()
        for link in self.topology.links:
            self.check_link(link)
        self.check_interfaces_used_twice()
        self.check_wait_for_health()
        # Stack instances: every issue is blocking.
        for element, field_name, code, message in stack_issues(
            self.lab, self.topology, self.node_stacks, self.copies
        ):
            self.error(element, field_name, code, message, True)
        self.check_lab()
        return self.result

    # Nodes.

    def check_allowed_templates(self) -> None:
        """Refuse the templates ``user`` cannot add, on the nodes that are new in the lab."""
        added: dict[str, list[NodeSpec]] = {}
        for node in self.topology.nodes:
            if self.stored_templates.get(node.id) != node.template:
                added.setdefault(node.template, []).append(node)
        denied = denied_templates(self.user) if added else ()
        for slug, nodes in added.items():
            template = self.templates.get(slug)
            if template is None or template.pk not in denied:
                continue
            names = ", ".join(node.name for node in nodes)
            what = "node" if len(nodes) == 1 else "nodes"
            self.error(
                target("node", nodes[0].id),
                "template",
                "template_denied",
                f"You cannot use the template {template.name} ({what} {names})."
                " Ask an administrator to give you access to it.",
                True,
            )

    def check_node(self, node: NodeSpec, names: Counter) -> None:
        """Name, template, resources, image, startup configuration, management, children."""
        where = target("node", node.id)
        if not is_client_id(node.id) and node.id not in self.stored_nodes:
            self.error(where, None, "unknown_node", "This node is not in the lab.", True)
        # A field typed as text that could not be read: blocking, not checked further.
        for field_name, code, message in node.shape_issues:
            self.error(where, field_name, code, message, True)
        unreadable = node.unreadable
        if names[node.name] > 1:
            self.error(where, "name", "duplicate_name", f"Another node is named {node.name}.", True)
        if not node.name:
            self.error(where, "name", "name_missing", "Enter a name.")
        elif len(node.name) > _MAX_NAME:
            self.error(where, "name", "too_long", f"At most {_MAX_NAME} characters.", True)
        elif not _NAME.match(node.name):
            self.error(where, "name", "invalid_name", "Use letters, digits and - only.")
        template = self.templates.get(node.template)
        if template is None:
            self.error(
                where, "template", "unknown_template", f"No template {node.template!r}.", True
            )
        if "cpu" not in unreadable and (
            not 0 < node.cpu <= _MAX_CPU or node.cpu != round(node.cpu, 2)
        ):
            self.error(where, "cpu", "invalid_cpu", "Enter a CPU limit from 0.01 to 999.99.", True)
        if "memory_mb" not in unreadable and not _MEMORY_MB[0] <= node.memory_mb <= _MEMORY_MB[1]:
            self.error(
                where,
                "memory_mb",
                "invalid_memory",
                "Enter a memory limit from 0.01 to 1024 GB.",
                node.memory_mb <= 0,
            )
        if len(node.label) > _MAX_LABEL:
            self.error(where, "label", "too_long", f"At most {_MAX_LABEL} characters.", True)
        if node.icon and node.icon not in self.icons:
            self.error(where, "icon", "unknown_icon", f"No icon {node.icon!r}.", True)
        for key in node.env:
            if not ENV_KEY.match(key):
                self.error(
                    where,
                    "env",
                    "invalid_env_name",
                    f"Environment variable {key or '(no name)'}: use letters, digits and _,"
                    " not starting with a digit.",
                )
        if len(node.exec) > _MAX_EXEC:
            self.error(where, "exec", "too_many", f"At most {_MAX_EXEC} exec commands.", True)
        for command in node.exec:
            if not command.strip() or "\n" in command:
                self.error(where, "exec", "invalid_exec", "One command per line, none empty.")
                break
            if len(command) > _MAX_EXEC_COMMAND:
                self.error(
                    where,
                    "exec",
                    "too_long",
                    f"An exec command has at most {_MAX_EXEC_COMMAND} characters.",
                    True,
                )
                break
        node_names = [other.name for other in self.topology.nodes]
        issues = option_issues(node, node_names, self.stored_files)
        for field_name, code, message, blocking in issues:
            self.error(where, field_name, code, message, blocking)
        self.check_image(node, where)
        self.check_startup(node, where)
        is_app = template is not None and template.is_app
        if is_app and not node.mgmt_on and self.live_forwards(node):
            self.error(
                where,
                "mgmt_on",
                "forwards_off_mgmt",
                "An app off the management network cannot have port forwards.",
            )
        self.check_forwards(node, where)
        self.check_volumes(node, where, is_app)

    def check_image(self, node: NodeSpec, where: str) -> None:
        """The image must be in the library; warn when it is not on the host yet.

        A node without an image (its template has none yet: the licensed routers ship without
        one) says how to get one; an administrator also gets the Images page in the studio.
        """
        reference = node.image_reference
        if not reference:
            template = self.templates.get(node.template)
            if template is not None and not template.default_image:
                how = (
                    "upload one or pull it from your registry"
                    if self.admin
                    else "ask an administrator to upload one or to pull it from your registry"
                )
                message = f"The template {template.name} has no image: {how}, then choose it here."
            else:
                message = "Choose an image."
            self.error(where, "image_reference", "image_none", message)
        elif len(reference) > _MAX_IMAGE:
            self.error(where, "image_reference", "too_long", "Image reference too long.", True)
        elif reference not in self.library and candidate_registries(reference):
            self.check_pullable(reference, where)
        elif reference not in self.library:
            self.error(
                where,
                "image_reference",
                "image_missing",
                f"Image {reference or '(none)'} is not in the library.",
            )
        elif reference not in self.on_host:
            self.warn_not_on_host(self.library[reference], where)

    def check_pullable(self, reference: str, where: str) -> None:
        """An image the library lacks: ask the registries. Found: only a note, the start pulls
        it and sends it to the host. Nobody has it: an error here, not at the start."""
        found = lookup(reference)
        if found.target is not None:
            self.warning(
                where,
                "image_reference",
                "image_pulled_at_start",
                f"Image {reference} is not in the library: the start pulls it from "
                f"{found.target.registry.name} and sends it to the host.",
            )
        elif found.unchecked:
            names = ", ".join(f"{name} ({reason})" for name, reason in found.unchecked)
            self.warning(
                where,
                "image_reference",
                "image_unchecked",
                f"Image {reference} is not in the library and could not be looked for in "
                f"{names}: the start tries again.",
            )
        else:
            names = ", ".join(found.missing)
            self.error(
                where,
                "image_reference",
                "image_missing",
                f"Image {reference} is not in the library and no registry has it ({names}): "
                "pull it from the registry that has it, or pick another image.",
            )

    def warn_not_on_host(self, image: Image, where: str) -> None:
        """Warn that ``image`` is not on the host: sent at start, or refused.

        The fix of a refusal suits the user: the Images page is the administrators'.

        The start sends the library archive; a ready copy without one (lost from the store,
        or made by ``seed_demo``) cannot be sent and the start refuses it, unless it pulls a
        new copy first (``unsendable_images``): always with "Update images at start" on, when
        ticked in the start dialog otherwise. The warning says which, so that the studio does
        not promise a transfer the start then refuses, nor a refusal the start avoids.
        """
        reference = image.reference
        pullable = image.update_available and image.source == Image.Source.REGISTRY
        if archive_file(image) is not None:
            self.warning(
                where,
                "image_reference",
                "image_not_on_host",
                f"Image {reference} is not on the host yet: it will be transferred at start.",
            )
        elif pullable and self.topology.update_images_at_start:
            self.warning(
                where,
                "image_reference",
                "image_not_on_host",
                f"Image {reference} is not on the host yet: the start pulls its new version"
                ' ("Update images at start" is on), then transfers it.',
            )
        elif pullable:
            self.warning(
                where,
                "image_reference",
                "image_not_sendable",
                f"Image {reference} is not on the host and the library has no archive of it:"
                ' tick "Pull the new versions" in the start dialog, or the start is refused.',
            )
        else:
            again = (
                "pull it again"
                if image.source == Image.Source.REGISTRY
                else ("upload its archive again")
            )
            fix = (
                f"{again} from the Images page"
                if self.admin
                else f"ask an administrator to {again}"
            )
            self.warning(
                where,
                "image_reference",
                "image_not_sendable",
                f"Image {reference} is not on the host and the library has no archive of it to"
                f" send: the start will refuse it ({fix}).",
            )

    def check_startup(self, node: NodeSpec, where: str) -> None:
        """A chosen startup version must be a saved configuration of this node."""
        version = node.startup_version
        if version is not None and self.config_node.get(version) != node.id:
            self.error(
                where,
                "startup_version",
                "invalid_startup_config",
                "The startup configuration is not a saved version of this node.",
                True,
            )
        elif version is None and node.startup_choice == Node.StartupChoice.VERSION:
            self.error(
                where,
                "startup_version",
                "invalid_startup_config",
                "Choose the saved version the node starts with.",
            )

    def live_forwards(self, node: NodeSpec) -> list:
        """The rules of ``node`` the save writes: every one but those pending removal."""
        return [
            forward
            for forward in node.forwards
            if is_client_id(forward.id) or forward.id not in self.removing
        ]

    def check_forwards(self, node: NodeSpec, where: str) -> None:
        """Rule ids, node ports, and one rule per node port and protocol.

        An issue of one rule has the field ``forwards.<rule id>``, so the studio shows it on
        that rule's row, a rule just added included. A port forwarded twice is one
        blocking error, on the second rule.
        """
        first: dict[tuple[int, str], ForwardSpec] = {}
        reported = set()
        for forward in self.live_forwards(node):
            row = f"forwards.{forward.id}"
            if not is_client_id(forward.id) and forward.id not in self.stored_forwards:
                self.error(where, row, "unknown_forward", "Unknown port forward.", True)
            if forward.port_error:
                # Typed as text that is not a port number: nothing else to check.
                self.error(where, row, "invalid_forward_port", forward.port_error, True)
            elif not 1 <= forward.node_port <= 65535:
                self.error(
                    where,
                    row,
                    "invalid_forward_port",
                    f"Node port {forward.node_port} is not a port (1-65535).",
                    True,
                )
            elif (
                first.setdefault(key := (forward.node_port, forward.protocol), forward)
                is not forward
                and key not in reported
            ):
                # One error per port used twice, not one per rule. Blocking: a node port is
                # forwarded once: two rules on it could not both work.
                reported.add(key)
                self.error(
                    where,
                    row,
                    "forward_used_twice",
                    f"Port {forward.node_port}/{forward.protocol} is forwarded twice.",
                    True,
                )
            if len(forward.description) > _MAX_LABEL:
                self.error(
                    where,
                    row,
                    "too_long",
                    f"Port {forward.node_port}/{forward.protocol}: the name has"
                    f" {len(forward.description)} characters, at most {_MAX_LABEL}.",
                    True,
                )

    def check_volumes(self, node: NodeSpec, where: str, is_app: bool) -> None:
        """Apps only; name and mount path valid and unique on the node.

        An issue of one volume has the field ``volumes.<volume id>``, so the studio shows it on
        that volume's row. A name or path used twice is one error, on the second volume, naming
        the first.
        """
        if not node.volumes:
            return
        if not is_app:
            self.error(where, "volumes", "volume_not_app", "Only apps have volumes.")
        first_name: dict[str, VolumeSpec] = {}
        first_path: dict[str, VolumeSpec] = {}
        for volume in node.volumes:
            row = f"volumes.{volume.id}"
            label = f"Volume {volume.name or '(no name)'}"
            if not is_client_id(volume.id) and volume.id not in self.stored_volumes:
                self.error(where, row, "unknown_volume", f"{label}: unknown volume.", True)
            if len(volume.name) > _MAX_NAME:
                self.error(where, row, "too_long", f"{label}: name too long.", True)
            elif not _NAME.match(volume.name):
                self.error(
                    where, row, "invalid_volume_name", f"{label}: use letters, digits and - only."
                )
            if len(volume.path) > _MAX_PATH:
                self.error(where, row, "too_long", f"{label}: mount path too long.", True)
            elif not is_valid_mount_path(volume.path):
                self.error(
                    where,
                    row,
                    "invalid_volume_path",
                    f"{label}: {mount_path_problem(volume.path)}",
                    volume.path == "/",
                )
            if (other := first_name.setdefault(volume.name, volume)) is not volume:
                self.error(
                    where,
                    row,
                    "volume_name_used_twice",
                    f"{label} on {volume.path}: the volume on {other.path} is already named"
                    f" {volume.name}.",
                    True,
                )
            if (other := first_path.setdefault(volume.path, volume)) is not volume:
                self.error(
                    where,
                    row,
                    "volume_path_used_twice",
                    f"{label}: volume {other.name} is already mounted on {volume.path}.",
                    True,
                )

    def check_fixed_addresses(self) -> None:
        """Fixed addresses: valid, in the subnet, not the gateway, not used twice."""
        owners: dict[ipaddress.IPv4Address, list[NodeSpec]] = defaultdict(list)
        # Before the first start, the block of the first fixed node by name is the lab subnet
        # the others must share: a lab has one management subnet.
        self.first_block: tuple[str, ipaddress.IPv4Network] | None = None
        for node in sorted(self.topology.nodes, key=lambda n: (n.name, str(n.id))):
            template = self.templates.get(node.template)
            on_mgmt = node.mgmt_on or template is None or not template.is_app
            if not on_mgmt or node.mgmt_mode != Node.MgmtMode.FIXED:
                continue
            where = target("node", node.id)
            if node.mgmt_ipv4 is None:
                self.error(where, "mgmt_ipv4", "mgmt_address_missing", "Enter the fixed address.")
                continue
            try:
                address = ipaddress.IPv4Address(node.mgmt_ipv4)
            except ValueError:
                self.error(
                    where,
                    "mgmt_ipv4",
                    "invalid_mgmt_address",
                    f"{node.mgmt_ipv4} is not an IPv4 address.",
                    True,
                )
                continue
            owners[address].append(node)
            self.check_address_in_subnet(address, where, node.name)
        for address, nodes in owners.items():
            if len(nodes) < 2:
                continue
            for node in nodes:
                others = ", ".join(other.name for other in nodes if other is not node)
                self.error(
                    target("node", node.id),
                    "mgmt_ipv4",
                    "mgmt_address_used_twice",
                    f"{address} is already used by {others}.",
                    True,
                )

    def check_address_in_subnet(
        self, address: ipaddress.IPv4Address, where: str, name: str = ""
    ) -> None:
        """The address is a host address of the lab subnet, other than the gateway.

        Before the first start the lab has no subnet yet: the address must be in the host pool,
        in a block of the lab prefix length no other lab of the host uses, the same block as
        every other fixed address of the lab (the first start takes that block,
        ``operations.services.labs._first_subnet``, and falls back to any free block when the
        fixed addresses span two).
        """
        subnet = management_subnet(self.lab, address)
        if self.lab.mgmt_subnet and (subnet is None or address not in subnet):
            self.error(
                where,
                "mgmt_ipv4",
                "mgmt_address_out_of_subnet",
                f"{address} is not in the management subnet {self.lab.mgmt_subnet}.",
            )
        elif subnet is None:
            host = self.lab.host
            self.error(
                where,
                "mgmt_ipv4",
                "mgmt_address_out_of_subnet",
                f"{address} is not in the management pool {host.mgmt_pool} of {host.name}: the"
                f" lab gets its /{host.mgmt_prefix_len} from that pool at its first start.",
            )
        elif not self.lab.mgmt_subnet and self.other_block(subnet, name):
            first, block = self.first_block
            self.error(
                where,
                "mgmt_ipv4",
                "mgmt_address_other_block",
                f"{address} must be in the same /{block.prefixlen} as {first}, {block}: a lab"
                " has one management subnet.",
            )
        elif not self.lab.mgmt_subnet and (other := self.block_owner(subnet)):
            self.error(
                where,
                "mgmt_ipv4",
                "mgmt_block_taken",
                f"{subnet} is already the management subnet of lab {other}: pick an address in"
                f" another /{subnet.prefixlen} of the pool {self.lab.host.mgmt_pool}.",
            )
        elif str(address) == (self.lab.mgmt_gateway or str(subnet.network_address + 1)):
            self.error(
                where,
                "mgmt_ipv4",
                "mgmt_address_gateway",
                f"{address} is the gateway of the management network.",
            )
        elif self.lab.is_external_mgmt and str(address) == self.external_host_address:
            self.error(
                where,
                "mgmt_ipv4",
                "mgmt_address_host",
                f"{address} is the address of host {self.lab.host.name} on"
                f" {self.lab.mgmt_external.docker_network}.",
            )
        elif address in (subnet.network_address, subnet.broadcast_address):
            self.error(
                where,
                "mgmt_ipv4",
                "mgmt_address_out_of_subnet",
                f"{address} is not a host address of {subnet}.",
            )
        elif self.external_range is not None and address not in self.external_range:
            block = self.external_range
            self.error(
                where,
                "mgmt_ipv4",
                "mgmt_address_out_of_range",
                f"{address} is outside the address range {block} of"
                f" {self.lab.mgmt_external.docker_network} (its Docker --ip-range): containerlab"
                f" refuses it. Pick an address from {block.network_address} to"
                f" {block.broadcast_address}.",
            )

    def other_block(self, block: ipaddress.IPv4Network, name: str) -> bool:
        """True when ``block`` is not the block of the first fixed address (``first_block``).

        The first call records its block: the nodes are checked in name order.
        """
        if getattr(self, "first_block", None) is None:
            self.first_block = (name, block)
            return False
        return self.first_block[1] != block

    def block_owner(self, block: ipaddress.IPv4Network) -> str | None:
        """Name of another lab of the host whose management subnet overlaps ``block``."""
        others = (
            Lab.objects.filter(host_id=self.lab.host_id)
            .exclude(pk=self.lab.pk)
            .exclude(mgmt_subnet="")
            .values_list("name", "mgmt_subnet")
        )
        # External networks are outside the pool, and shared: never a block owner.
        others = others.filter(mgmt_external__isnull=True)
        for name, value in others:
            try:
                if block.overlaps(ipaddress.ip_network(value, strict=False)):
                    return name
            except ValueError:
                continue
        return None

    def held_ports(self) -> set[tuple[int, str]]:
        """The host ports rules of this lab keep after the save, though the save does not write
        them: on a deployed lab, a rule pending removal keeps its port until the redeploy, and
        so does a rule on the containers that the payload leaves out (it goes pending removal).
        """
        if self.lab.is_editable:
            return set()
        published = forward_rules.published_forwards(self.lab)
        live = {
            forward.id
            for node in self.topology.nodes
            for forward in self.live_forwards(node)
            if not is_client_id(forward.id)
        }
        return {
            (rule.host_port, rule.protocol)
            for rule in self.lab.port_forwards.all()
            if rule.status == PortForward.Status.PENDING_REMOVE
            or (rule.pk not in live and forward_rules.is_on_containers(rule, published))
        }

    def check_host_ports(self) -> None:
        """Chosen host ports: in the host range, free on the host, used once."""
        host = self.lab.host
        held = self.held_ports()
        wanted = Counter(
            (forward.host_port, forward.protocol)
            for node in self.topology.nodes
            for forward in self.live_forwards(node)
            if forward.host_port is not None
        )
        for node in self.topology.nodes:
            for forward in self.live_forwards(node):
                port = forward.host_port
                if port is None:
                    continue
                where = target("node", node.id)
                if not host.port_range_start <= port <= host.port_range_end:
                    self.error(
                        where,
                        "forwards",
                        "host_port_out_of_range",
                        f"Host port {port} is outside the host range {host.port_range}.",
                        True,
                    )
                elif (port, forward.protocol) in self.other_ports or wanted[
                    (port, forward.protocol)
                ] > 1:
                    self.error(
                        where,
                        "forwards",
                        "host_port_taken",
                        f"Host port {port}/{forward.protocol} is already used.",
                        True,
                    )
                elif (port, forward.protocol) in held:
                    self.error(
                        where,
                        "forwards",
                        "host_port_taken",
                        f"Host port {port}/{forward.protocol} is held by a rule pending removal"
                        " until the lab is redeployed (Apply now): pick another port.",
                        True,
                    )

    def check_wait_for_health(self) -> None:
        """A node waits for an app to be ``healthy`` only if that app has a healthcheck.

        Docker never reports a container without one as healthy: the start would wait for a
        stage that never comes. Blocking, whatever node waits. The
        target must be an app (a stack member or any ``app`` node): router and firewall
        images (vrnetlab, cEOS...) carry their own Docker healthcheck, which the Advanced map
        does not show, so waiting for them is left as it was (``r1:healthy``).
        """
        apps = {
            node.name: isinstance(node.advanced, dict) and bool(node.advanced.get("healthcheck"))
            for node in self.topology.nodes
            if node.stack is not None
            or (self.templates.get(node.template) and self.templates[node.template].is_app)
        }
        for node in self.topology.nodes:
            stages = node.stages if isinstance(node.stages, dict) else {}
            for spec in stages.values():
                items = spec.get("wait-for") if isinstance(spec, dict) else None
                for item in items if isinstance(items, list) else []:
                    if not isinstance(item, dict) or item.get("stage") != "healthy":
                        continue
                    other = item.get("node")
                    if other in apps and not apps[other]:
                        self.error(
                            target("node", node.id),
                            "stages",
                            "wait_for_no_healthcheck",
                            f"Wait for: {other} has no healthcheck (Advanced), so it never"
                            f" becomes healthy and {node.name} would wait forever.",
                            True,
                        )

    # Links.

    def check_link(self, link: LinkSpec) -> None:
        """Known nodes, not a self link, interfaces in range, valid MTU."""
        where = target("link", link.id)
        for field_name, code, message in link.shape_issues:
            self.error(where, field_name, code, message, True)
        if not is_client_id(link.id) and link.id not in self.stored_links:
            self.error(where, None, "unknown_link", "This link is not in the lab.", True)
        if link.a_node == link.b_node:
            self.error(where, None, "self_link", "A node cannot be linked to itself.", True)
        for side in ("a", "b"):
            node = self.topology.node(getattr(link, f"{side}_node"))
            name = getattr(link, f"{side}_interface")
            field_name = f"{side}_interface"
            if node is None:
                self.error(where, f"{side}_node", "unknown_node", "The link ends on no node.", True)
                continue
            if len(name) > _MAX_INTERFACE:
                self.error(where, field_name, "too_long", "Interface name too long.", True)
                continue
            template = self.templates.get(node.template)
            if template is not None and name not in interfaces(template):
                last = template.interface_name(template.if_max)
                self.error(
                    where,
                    field_name,
                    "interface_out_of_range",
                    f"{node.name} has no interface {name or '(none)'}"
                    f" ({template.interface_name(1)} to {last}).",
                )
        if len(link.label) > _MAX_LABEL:
            self.error(where, "label", "too_long", f"At most {_MAX_LABEL} characters.", True)
        if link.mtu is not None and not _MTU_RANGE[0] <= link.mtu <= _MTU_RANGE[1]:
            self.error(
                where,
                "mtu",
                "invalid_mtu",
                f"Enter an MTU from {_MTU_RANGE[0]} to {_MTU_RANGE[1]}.",
                True,
            )

    def check_interfaces_used_twice(self) -> None:
        """An interface carries one link at most, across both ends."""
        ends: dict[tuple[ElementId, str], list[tuple[LinkSpec, str]]] = defaultdict(list)
        for link in self.topology.links:
            ends[(link.a_node, link.a_interface)].append((link, "a_interface"))
            if (link.b_node, link.b_interface) != (link.a_node, link.a_interface):
                ends[(link.b_node, link.b_interface)].append((link, "b_interface"))
        for (node_id, name), uses in ends.items():
            if len(uses) < 2:
                continue
            node = self.topology.node(node_id)
            node_name = node.name if node else node_id
            for link, field_name in uses:
                self.error(
                    target("link", link.id),
                    field_name,
                    "interface_used_twice",
                    f"{node_name}:{name} already carries another link.",
                    True,
                )

    # The whole lab.

    def check_lab(self) -> None:
        """Warnings: nodes without links, memory estimate above the free memory of the host."""
        linked = {link.a_node for link in self.topology.links} | {
            link.b_node for link in self.topology.links
        }
        for node in self.topology.nodes:
            # A stack member has no data link by design: no warning.
            if node.id not in linked and node.stack is None:
                self.warning(
                    target("node", node.id), None, "node_without_links", "The node has no link."
                )
        free = self.lab.host.host_facts.memory_free_bytes
        estimate = sum(node.memory_mb for node in self.topology.nodes) * _MB
        if free is not None and estimate > free:
            self.warning(
                "lab",
                None,
                "memory_above_free",
                f"Estimated memory {estimate // _MB} MB is above the free memory of the host"
                f" ({int(free) // _MB} MB).",
            )


def mount_path_problem(path: str) -> str:
    """Say why ``path`` is not a valid mount path (``is_valid_mount_path``)."""
    if not path.startswith("/"):
        return "enter an absolute mount path, starting with /, for example /var/lib/data."
    if path == "/":
        return "/ cannot be a mount path: enter a directory, for example /var/lib/data."
    if any(char in path for char in " :,"):
        return "a mount path cannot hold a space, : or ,."
    if path.endswith("/"):
        return f"remove the / at the end: {path.rstrip('/') or '/'}."
    parts = path.split("/")[1:]
    if ".." in parts or "." in parts:
        return "a mount path cannot hold . or .. parts: enter the path they lead to."
    return "a mount path cannot hold //: enter each directory once."


def management_subnet(lab: Lab, address: ipaddress.IPv4Address) -> ipaddress.IPv4Network | None:
    """Return the subnet a fixed ``address`` of ``lab`` must be in.

    The lab subnet once allocated; before that, the block of the host pool, of the lab prefix
    length, that holds the address (the subnet is allocated at the first start).
    """
    if lab.mgmt_subnet:
        try:
            return ipaddress.IPv4Network(lab.mgmt_subnet)
        except ValueError:
            return None
    pool = lab.host.mgmt_network
    if pool is None or address not in pool:
        return None
    return ipaddress.IPv4Network(f"{address}/{lab.host.mgmt_prefix_len}", strict=False)


def references_on_host(host) -> set[str]:
    """Return the references whose live library copy is loaded on ``host``.

    A superseded copy on the host does not count: the live one is transferred at start.
    """
    rows = HostImage.objects.filter(host=host, present=True, image__superseded_by__isnull=True)
    return set(rows.values_list("image__reference", flat=True))
