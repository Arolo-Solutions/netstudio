"""What a node restart does with the startup configuration.

``lab.deploy`` writes ``configs/<node>.cfg`` in the lab folder and containerlab, at the deploy,
renders it into the node folder (``clab-<lab>/<node>/``), where the node reads it at boot. A
node restart (``node.restart``) only stops and starts the container: when the version the node
boots with changed since, the restart sends the new file, and the daemon writes it
before the restart, both in ``configs/`` and where the kind reads it at boot (``BOOT_FILES``,
checked in containerlab 0.81.1). A kind that reads it only at the first boot of its container
gets nothing: the new version applies at the next start, and the restart dialog says so.

What the host has is recorded per node (``Node.deployed_config_*``) when ``lab.deploy`` or a
``node.restart`` that wrote files succeeds (``record_deployed``). A lab deployed before that
record existed is read from its last successful ``lab.deploy`` payload.
"""

import base64
import binascii
import hashlib
from dataclasses import dataclass, field
from typing import Any

from django.utils import timezone

from apps.labs.models import Node, NodeConfig
from apps.labs.services.clab import startup_file_paths
from apps.labs.services.configs import boot_config, startup_bytes, startup_content

#: Where each kind reads its startup configuration at boot, relative to the node folder
#: ``clab-<lab>/<node>/`` (containerlab 0.81.1: ``nodes/ceos``, ``nodes/srl``, ``nodes/crpd``,
#: ``nodes/vr_node.go``, ``nodes/vr_ros``). containerlab renders it there at the deploy only,
#: and a node saves its configuration to the same file.
BOOT_FILES = {
    "arista_ceos": "flash/startup-config",
    "nokia_srlinux": "config/config.json",
    "juniper_crpd": "config/juniper.conf",
    # vrnetlab: /config is the node folder's config/, typed on the console at every boot.
    "fortinet_fortigate": "config/startup-config.cfg",
    "paloalto_panos": "config/startup-config.cfg",
    "cisco_n9kv": "config/startup-config.cfg",
    "cisco_c8000v": "config/startup-config.cfg",
    "ipinfusion_ocnos": "config/startup-config.cfg",
    # vrnetlab pushes this file to the VM over FTP at every boot.
    "mikrotik_ros": "ftpboot/config.auto.rsc",
}
#: Why a kind applies a new startup configuration only at the next start.
NEXT_START_ONLY = {
    "cisco_xrd": "Cisco XRd reads its startup configuration (first-boot.cfg) only at the first"
    " boot of its container",
    "linux": "a linux node reads no startup configuration file at boot",
    "generic_vm": "a generic VM node reads no startup configuration file at boot",
}
#: Path of the startup file of a node in the lab folder (``startup_file_paths``).
STARTUP_PATH = "configs/{node}.cfg"


@dataclass(frozen=True)
class Deployed:
    """The startup file of a node on the host: its sha256 (``""``: none) and saved version."""

    known: bool
    sha256: str = ""
    version: int | None = None

    @property
    def label(self) -> str:
        """Return ``v3``, ``the template default`` or ``no startup configuration``."""
        if not self.sha256:
            return "no startup configuration"
        return f"v{self.version}" if self.version else "the template default"


@dataclass
class RestartConfig:
    """What a restart of ``node`` does with its startup configuration (the restart dialog).

    ``boots_with`` is what the node boots with now, ``deployed`` what the host has;
    ``files`` are the ``node.restart`` files when the restart writes the new one, else
    ``not_applied`` says why it applies only at the next start. ``warning`` is the console
    warning of the version it boots with (``console_text``).
    """

    node: Node
    boots_with: str
    deployed: Deployed
    changed: bool
    files: list[dict[str, str]] = field(default_factory=list)
    not_applied: str = ""
    warning: str = ""


def _sha(data: bytes | None) -> str:
    """Return the sha256 of ``data``, ``""`` for None."""
    return hashlib.sha256(data).hexdigest() if data is not None else ""


def _version_of(node: Node, digest: str) -> int | None:
    """Return the saved version of ``node`` whose startup file has sha256 ``digest``, or None."""
    if not digest:
        return None
    for config in NodeConfig.objects.filter(node=node).order_by("-version"):
        config.node = node
        if _sha(startup_bytes(config)) == digest:
            return config.version
    return None


def _payload_file(payload: Any, path: str) -> bytes | None:
    """Return the decoded content of ``path`` in the ``files`` of a job payload, or None."""
    files = payload.get("files") if isinstance(payload, dict) else None
    for item in files if isinstance(files, list) else []:
        if isinstance(item, dict) and item.get("path") == path:
            try:
                return base64.b64decode(item.get("content", ""), validate=True)
            except binascii.Error, TypeError, ValueError:
                return None
    return None


def record_deployed(node: Node, payload: Any) -> None:
    """Record the startup file the job ``payload`` wrote for ``node`` (``lab.deploy``, restart)."""
    digest = _sha(_payload_file(payload, STARTUP_PATH.format(node=node.name)))
    Node.objects.filter(pk=node.pk).update(
        deployed_config_sha256=digest,
        deployed_config_version=_version_of(node, digest),
        deployed_config_at=timezone.now(),
    )


def deployed_config(node: Node) -> Deployed:
    """Return the startup file of ``node`` on the host (see the module docstring)."""
    if node.deployed_config_at is not None:
        return Deployed(True, node.deployed_config_sha256, node.deployed_config_version)
    from apps.operations.models import Job  # operations imports the labs services

    job = (
        Job.objects.filter(
            operation__lab_id=node.lab_id,
            type=Job.Type.LAB_DEPLOY,
            status=Job.Status.SUCCEEDED,
        )
        .order_by("-id")
        .first()
    )
    if job is None:
        return Deployed(False)
    digest = _sha(_payload_file(job.payload, STARTUP_PATH.format(node=node.name)))
    return Deployed(True, digest, _version_of(node, digest))


def _boot_text(node: Node) -> tuple[bytes | None, str]:
    """Return the exact file the node reads at boot for its startup choice, or why there is none.

    containerlab renders ``configs/<node>.cfg`` (escaped, ``startup_bytes``) back into the saved
    text: the boot file is that text. A multi-file version, or a template default that uses
    containerlab variables, cannot be rendered here.
    """
    config = boot_config(node)
    if config is not None:
        if config.file:
            return None, "a multi-file version is rendered by containerlab at the deploy only"
        return config.content.encode(), ""
    default = node.template.startup_config
    if "{{" in default or "$" in default:
        return None, "the template default uses containerlab variables, rendered at the deploy"
    return default.encode(), ""


def restart_config(node: Node, lab_name: str) -> RestartConfig:
    """Return what a restart of ``node`` (lab deployed as ``lab_name``) does with its config."""
    from apps.labs.services.console_text import console_warning  # it imports apply_now

    paths = startup_file_paths(node.lab)
    content = startup_content(node) if node.name in paths else None
    config = boot_config(node)
    if content is None:
        boots_with = "no startup configuration"
    elif config is not None:
        boots_with = f"v{config.version}"
    else:
        boots_with = "the template default"
    warning = ""
    if config is not None and not config.file:
        warning = console_warning(node.template.kind, config.content, f"{node.name} {boots_with}")
    elif content is not None and config is None:
        warning = console_warning(
            node.template.kind, node.template.startup_config, f"The template default of {node.name}"
        )
    deployed = deployed_config(node)
    changed = not deployed.known or _sha(content) != deployed.sha256
    result = RestartConfig(node, boots_with, deployed, changed, warning=warning)
    if not changed:
        return result
    kind = node.template.kind
    boot, reason = _boot_text(node) if content is not None else (None, "")
    if not deployed.known:
        reason = "NetStudio does not know which configuration the node was started with"
    elif content is None:
        reason = "a restart does not remove the startup file the node has"
    elif kind in NEXT_START_ONLY:
        reason = NEXT_START_ONLY[kind]
    elif kind not in BOOT_FILES:
        reason = f"NetStudio does not know where {kind} reads its startup configuration at boot"
    elif kind == "nokia_srlinux" and boot is not None and not boot.lstrip().startswith(b"{"):
        reason = "containerlab applies a CLI startup configuration of SR Linux after the deploy"
    if reason or boot is None:
        result.not_applied = reason
        return result
    result.files = [
        {
            "path": STARTUP_PATH.format(node=node.name),
            "content": base64.b64encode(content).decode("ascii"),
        },
        {
            "path": f"clab-{lab_name}/{node.name}/{BOOT_FILES[kind]}",
            "content": base64.b64encode(boot).decode("ascii"),
        },
    ]
    return result
