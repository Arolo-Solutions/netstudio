"""What the Apply now dialog lists before a redeploy (``apply_now_preview``).

``apply_now_preview(lab)`` gathers, in the order the dialog shows them: the pending changes with
their access address, the downtime estimate, the apps with the volumes they keep, the nodes whose
configuration cannot be extracted (kind without extraction, or failed at the last attempt),
the people the lab is shared with, the image updates the lab setting would pull, and the
reasons Apply now cannot run now (``blocking``). The redeploy itself is
``apps.operations.services.redeploy``.
"""

import math
from dataclasses import dataclass, field
from datetime import timedelta

from apps.catalog.models import Template
from apps.hosts.models import Host
from apps.labs.models import Lab, Node, NodeConfig, NodeVolume, PortForward
from apps.labs.services.configs import boot_config
from apps.labs.services.forwards import rule_access
from apps.labs.services.labs import share_name

#: Lab states Apply now leaves from (a deployed lab); ``redeploy_lab`` checks them.
APPLYABLE = (Lab.State.RUNNING, Lab.State.DEGRADED, Lab.State.PAUSED)
#: Boot time hint of each containerlab kind, in seconds, for a lab never started.
BOOT_HINTS = {
    Template.Kind.LINUX: 10,
    Template.Kind.NOKIA_SRLINUX: 60,
    Template.Kind.JUNIPER_CRPD: 60,
    Template.Kind.ARISTA_CEOS: 120,
    # Measured on the dev lab host: the OcNOS 7.0.0 VM boots in under 2 minutes.
    Template.Kind.IPINFUSION_OCNOS: 120,
    # First boot measured on the dev lab host: cloud-init installs Docker before the node is up.
    Template.Kind.GENERIC_VM: 120,
    Template.Kind.CISCO_XRD: 180,
    Template.Kind.FORTINET_FORTIGATE: 300,
    Template.Kind.PALOALTO_PANOS: 600,
    Template.Kind.CISCO_C8000V: 600,
    Template.Kind.CISCO_N9KV: 900,
}
#: Kinds that boot a virtual machine inside their container (vrnetlab): they need /dev/kvm.
VM_KINDS = frozenset(
    {
        Template.Kind.FORTINET_FORTIGATE,
        Template.Kind.PALOALTO_PANOS,
        Template.Kind.CISCO_C8000V,
        Template.Kind.CISCO_N9KV,
        Template.Kind.IPINFUSION_OCNOS,
        Template.Kind.MIKROTIK_ROS,
        Template.Kind.GENERIC_VM,
    }
)
#: Boot time of a kind missing from ``BOOT_HINTS``.
DEFAULT_BOOT_HINT = 60


@dataclass(frozen=True)
class PendingChange:
    """A rule the redeploy adds or removes, with its access address."""

    rule: PortForward
    added: bool
    access: str


@dataclass(frozen=True)
class AppVolumes:
    """An app of the lab and the paths its volumes keep across the redeploy."""

    node: Node
    paths: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FailedExtraction:
    """A node whose last extraction failed, and the saved version it restarts with.

    ``config`` is ``configs.boot_config``: None when it boots with the template default.
    """

    name: str
    reason: str
    config: NodeConfig | None


@dataclass
class ApplyNowPreview:
    """Everything the confirmation dialog lists."""

    lab: Lab
    changes: list[PendingChange] = field(default_factory=list)
    node_count: int = 0
    changed_nodes: list[str] = field(default_factory=list)
    estimate_seconds: int = 0
    estimate_from_last_start: bool = False
    vm_nodes: list[str] = field(default_factory=list)
    apps: list[AppVolumes] = field(default_factory=list)
    no_extraction: list[str] = field(default_factory=list)
    extraction_failed: dict[str, str] = field(default_factory=dict)
    failed_boots: list[FailedExtraction] = field(default_factory=list)
    extractable: int = 0
    shares: list[str] = field(default_factory=list)
    image_updates: list[str] = field(default_factory=list)
    blocking: list[str] = field(default_factory=list)

    @property
    def paused(self) -> bool:
        """True for a paused lab: its stopped containers are destroyed, no extraction."""
        return self.lab.state == Lab.State.PAUSED

    @property
    def estimate_text(self) -> str:
        """Return the estimate for people: ``about 6 minutes``, ``under a minute``."""
        if self.estimate_seconds < 60:
            return "under a minute"
        minutes = math.ceil(self.estimate_seconds / 60)
        return f"about {minutes} minute{'s' if minutes > 1 else ''}"

    @property
    def apps_without_volume(self) -> list[str]:
        """Return the apps that lose everything (no volume)."""
        return [app.node.name for app in self.apps if not app.paths]

    @property
    def shares_sentence(self) -> str:
        """Return ``This lab is shared with A, B and C.`` (one final period)."""
        names = self.shares
        text = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
        return f"This lab is shared with {text}" + ("" if text.endswith(".") else ".")

    @property
    def older_config_count(self) -> int:
        """Return how many nodes restart without their running configuration."""
        return len(self.no_extraction) + len(self.extraction_failed)

    @property
    def can_apply(self) -> bool:
        """True when nothing blocks the redeploy."""
        return not self.blocking


def _changes(lab: Lab) -> list[PendingChange]:
    """Return the pending rules of ``lab``: added ones first, then removed ones."""
    address = lab.host.shown_address
    rules = (
        lab.port_forwards.exclude(status=PortForward.Status.DEPLOYED)
        .select_related("node", "node__template")
        .prefetch_related("node__template__services")
        .order_by("status", "node__name", "node_port", "protocol")
    )
    changes = [
        PendingChange(
            rule=rule,
            added=rule.status == PortForward.Status.PENDING_ADD,
            access=rule_access(rule, address),
        )
        for rule in rules
    ]
    return sorted(changes, key=lambda change: not change.added)


def _last_start_duration(lab: Lab) -> timedelta | None:
    """Return how long the last successful start of ``lab`` took, or None."""
    from apps.operations.models import Operation

    operation = (
        Operation.objects.filter(
            lab=lab,
            kind=Operation.Kind.LAB_START,
            status=Operation.Status.SUCCEEDED,
            started_at__isnull=False,
            finished_at__isnull=False,
        )
        .order_by("-finished_at")
        .first()
    )
    return operation.finished_at - operation.started_at if operation is not None else None


def _last_extraction_failures(lab: Lab) -> dict[str, str]:
    """Return ``{node: error}`` of the last extraction of ``lab`` (``config.save`` result)."""
    from apps.operations.config_results import FAILED_OPTION
    from apps.operations.models import Job

    job = (
        Job.objects.filter(
            operation__lab=lab, type=Job.Type.CONFIG_SAVE, status=Job.Status.SUCCEEDED
        )
        .select_related("operation")
        .order_by("-finished_at", "-id")
        .first()
    )
    if job is None:
        return {}
    failed = job.operation.options.get(FAILED_OPTION) or {}
    return failed if isinstance(failed, dict) else {}


def _image_updates(lab: Lab) -> list[str]:
    """Return the references the lab setting would pull: newer versions known by the check."""
    if not lab.update_images_at_start:
        return []
    from apps.operations.services.updates import lab_images

    return sorted(image.reference for image in lab_images(lab) if image.update_available)


def _blocking(lab: Lab, changes: list[PendingChange]) -> list[str]:
    """Return why Apply now cannot run now: state, no change, lab busy, host, topology."""
    from apps.labs.services.topology import validate
    from apps.operations.services.labs import active_operation

    reasons = []
    if lab.state not in APPLYABLE:
        reasons.append(
            f"{lab.name} is {lab.get_state_display().lower()}: the changes apply at the next start."
        )
    if not changes:
        reasons.append("There is no pending change to apply.")
    current = active_operation(lab)
    if current is not None:
        reasons.append(f"{current.get_kind_display()} is in progress: wait for it to end.")
    host = Host.objects.get(pk=lab.host_id)
    if host.status == Host.Status.ERROR and host.error_message:
        reasons.append(f"Host {host.name} is in error: {host.error_message}")
    elif host.status != Host.Status.ONLINE:
        reasons.append(f"Host {host.name} is {host.get_status_display().lower()}.")
    result = validate(lab)
    if not result.ok:
        count = len(result.errors)
        reasons.append(
            f"The topology has {count} error{'s' if count > 1 else ''}: {result.errors[0].message}"
        )
    return reasons


def apply_now_preview(lab: Lab) -> ApplyNowPreview:
    """Return what the Apply now dialog of ``lab`` lists."""
    nodes = list(lab.nodes.select_related("template").prefetch_related("volumes").order_by("name"))
    changes = _changes(lab)
    preview = ApplyNowPreview(lab=lab, changes=changes, node_count=len(nodes))
    preview.changed_nodes = sorted({change.rule.node.name for change in changes})
    duration = _last_start_duration(lab)
    if duration is not None:
        preview.estimate_seconds = int(duration.total_seconds())
        preview.estimate_from_last_start = True
    else:
        preview.estimate_seconds = sum(
            BOOT_HINTS.get(node.template.kind, DEFAULT_BOOT_HINT) for node in nodes
        )
    preview.vm_nodes = [node.name for node in nodes if node.template.kind in VM_KINDS]
    for node in nodes:
        if node.is_app:
            kept = [
                volume.path
                for volume in node.volumes.all()
                if volume.status != NodeVolume.Status.REMOVE_PENDING
            ]
            preview.apps.append(AppVolumes(node=node, paths=sorted(kept)))
        elif not node.template.config_extraction:
            preview.no_extraction.append(node.name)
        else:
            preview.extractable += 1
    failures = _last_extraction_failures(lab)
    by_name = {node.name: node for node in nodes}
    preview.extraction_failed = {
        name: error for name, error in sorted(failures.items()) if name in by_name
    }
    preview.failed_boots = [
        FailedExtraction(name, error, boot_config(by_name[name]))
        for name, error in preview.extraction_failed.items()
    ]
    # A lab shared with everyone names "everyone" first.
    preview.shares = ["everyone"] * bool(lab.everyone_access) + [
        share_name(share) for share in _shares(lab)
    ]
    preview.image_updates = _image_updates(lab)
    preview.blocking = _blocking(lab, changes)
    return preview


def _shares(lab: Lab):
    """Return the shares of ``lab``: teams first, then users."""
    return lab.shares.select_related("user", "team").order_by("team__name", "user__username")
