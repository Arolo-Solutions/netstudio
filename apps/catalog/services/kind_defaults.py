"""What a containerlab kind says of a template: picking the kind in the template form
fills these values (``template_refill``), except the ones the user changed.

Read from containerlab ``main`` at commit ``aca08575ed84`` (2026-11-05) and, for the VM kinds,
from srl-labs/vrnetlab ``main`` at ``0b0e3a179b96`` (RouterOS: containerlab ``v0.81.1`` and
vrnetlab ``master``; generic VM: containerlab ``v0.81.1`` and the ``ubuntu`` recipe of the Arolo
fork):

- credentials: ``defaultCredentials`` of ``nodes/<kind>/*.go``;
- interfaces: ``InterfaceRegexp`` / ``InterfaceOffset`` of the same file and the "Interfaces
  naming" section of the kind's page in the containerlab documentation. The form numbers from 0
  or 1 only, so the VM kinds whose vendor names start at 2
 (FortiGate ``port2``, C8000V ``Gi2``, RouterOS
  ``ether2``: the first port is the management one) use ``eth{n}`` from 1, which every vrnetlab
  kind accepts (``nodes/vr_node.go``, ``VMInterfaceRegexp``);
- data interfaces of the VM kinds: ``num_nics`` of the vrnetlab ``launch.py`` (capped at
  ``IF_MAX_LIMIT``); the container kinds do not say;
- CPU and memory: only the VM kinds set them (vrnetlab ``launch.py``, containerlab overrides
  for FortiGate and PAN-OS); a container kind leaves the form as it is;
- ``type:``: the kind default (SR Linux ``ixr-d2l``, C8000V ``autonomous``), shown so a user
  sees what runs; the console command: the CLI ``containerlab exec`` uses;
- extraction: ``SaveConfig`` of the kind. FortiGate and PAN-OS inherit one that fails at
  runtime (their scrapli platform is not in scrapligocfg v1.0.0): off;
- icon: not containerlab's. Only the generic VM sets one (``server``, as its shipped
  template); the other kinds keep the icon of their category.

A key missing from a kind means containerlab does not give the value: the form keeps its own.
"""

from apps.catalog.models.template import IF_MAX_LIMIT, Template

_ROUTER = Template.Category.ROUTER
_FIREWALL = Template.Category.FIREWALL
_APP = Template.Category.APP
_SERVER = Template.NetmapType.SERVER

KIND_DEFAULTS: dict[str, dict] = {
    "nokia_srlinux": {
        "vendor": "Nokia",
        "category": _ROUTER,
        "if_pattern": "e1-{n}",
        "if_start": 1,
        "clab_type": "ixr-d2l",
        "console_command": "sr_cli",
        "credentials_username": "admin",
        "credentials_password": "NokiaSrl1!",
        "config_extraction": True,
    },
    "arista_ceos": {
        "vendor": "Arista",
        "category": _ROUTER,
        "if_pattern": "eth{n}",
        "if_start": 1,
        "clab_type": "",
        "console_command": "Cli",
        "credentials_username": "admin",
        "credentials_password": "admin",
        "config_extraction": True,
    },
    "cisco_xrd": {
        "vendor": "Cisco",
        "category": _ROUTER,
        "if_pattern": "Gi0-0-0-{n}",
        "if_start": 0,
        "clab_type": "",
        "console_command": "/pkg/bin/xr_cli.sh",
        "credentials_username": "clab",
        "credentials_password": "clab@123",
        # Read by the daemon with xrcmd "show running-config" (configs/kinds.go, 2026-11-06).
        "config_extraction": True,
    },
    "juniper_crpd": {
        "vendor": "Juniper",
        "category": _ROUTER,
        "if_pattern": "eth{n}",
        "if_start": 1,
        "clab_type": "",
        "console_command": "cli",
        "credentials_username": "root",
        "credentials_password": "clab123",
        "config_extraction": True,
    },
    "fortinet_fortigate": {
        "vendor": "Fortinet",
        "category": _FIREWALL,
        "if_pattern": "eth{n}",
        "if_start": 1,
        "if_max": 12,
        # 1 vCPU and 2 GB: an evaluation license stays Invalid above, and FortiOS then blocks
        # its whole API. FortiOS 7.6 refuses the password admin (the vrnetlab bootstrap loops):
        # 12 characters or more, upper case, lower case, a digit and a symbol.
        "cpu": "1",
        "memory_gb": "2",
        "clab_type": "",
        "console_command": "",
        "credentials_username": "admin",
        "credentials_password": "NetStudio#2026",
        "config_extraction": False,
    },
    "paloalto_panos": {
        "vendor": "Palo Alto",
        "category": _FIREWALL,
        "if_pattern": "Ethernet1/{n}",
        "if_start": 1,
        "if_max": 24,
        "cpu": "2",
        "memory_gb": "6",
        "clab_type": "",
        "console_command": "",
        "credentials_username": "admin",
        "credentials_password": "Admin@123",
        "config_extraction": False,
    },
    "cisco_n9kv": {
        "vendor": "Cisco",
        "category": _ROUTER,
        "if_pattern": "Ethernet1/{n}",
        "if_start": 1,
        "if_max": min(129, IF_MAX_LIMIT),
        "cpu": "4",
        "memory_gb": "10",
        "clab_type": "",
        "console_command": "",
        "credentials_username": "admin",
        "credentials_password": "admin",
        "config_extraction": True,
    },
    "cisco_c8000v": {
        "vendor": "Cisco",
        "category": _ROUTER,
        "if_pattern": "eth{n}",
        "if_start": 1,
        "if_max": 9,
        "cpu": "1",
        "memory_gb": "4",
        "clab_type": "autonomous",
        "console_command": "",
        "credentials_username": "admin",
        "credentials_password": "admin",
        "config_extraction": True,
    },
    # vrnetlab ipinfusion/ocnos (launch.py: 2 vCPU, 4096 MB, num_nics 62). containerlab saves the
    # configuration with scrapligocfg, which has no OcNOS platform: extraction off.
    "ipinfusion_ocnos": {
        "vendor": "IP Infusion",
        "category": _ROUTER,
        "if_pattern": "eth{n}",
        "if_start": 1,
        "if_max": min(62, IF_MAX_LIMIT),
        "cpu": "2",
        "memory_gb": "4",
        "clab_type": "",
        "console_command": "",
        "credentials_username": "admin",
        "credentials_password": "admin@123",
        "config_extraction": False,
    },
    # vrnetlab mikrotik/routeros (launch.py: 1 vCPU, 256 MB, num_nics 31): the limit leaves room
    # for qemu around the VM. containerlab saves the configuration over SSH (export) to the
    # file the VM gets over FTP at boot.
    "mikrotik_ros": {
        "vendor": "MikroTik",
        "category": _ROUTER,
        "if_pattern": "eth{n}",
        "if_start": 1,
        "if_max": 31,
        "cpu": "1",
        "memory_gb": "0.5",
        "clab_type": "",
        "console_command": "",
        "credentials_username": "admin",
        "credentials_password": "admin",
        "config_extraction": True,
    },
    # vrnetlab ubuntu (launch.py: 2 GB, 1 vCPU, --nics 16; QEMU_MEMORY and QEMU_SMP in the node
    # env change the VM size): the limit leaves room for qemu around the VM. containerlab gives
    # it no startup configuration and saves none.
    "generic_vm": {
        "vendor": "Canonical",
        "category": _ROUTER,
        "netmap_type": _SERVER,
        "if_pattern": "eth{n}",
        "if_start": 1,
        "if_max": 16,
        "cpu": "2",
        "memory_gb": "4",
        "clab_type": "",
        "console_command": "",
        "credentials_username": "clab",
        "credentials_password": "clab@123",
        "config_extraction": False,
    },
    "linux": {
        "category": _APP,
        "if_pattern": "eth{n}",
        "if_start": 1,
        "clab_type": "",
        "console_command": "",
        "credentials_username": "",
        "credentials_password": "",
        "config_extraction": False,
    },
}


def _version_key(reference: str) -> tuple:
    """Sort key of a reference by its tag, numbers compared as numbers (``25.10`` > ``25.7``)."""
    tag = reference.rsplit(":", 1)[-1]
    parts = []
    for chunk in tag.replace("-", ".").split("."):
        parts.append((0, int(chunk), "") if chunk.isdigit() else (1, 0, chunk))
    return tuple(parts)


def kind_images(platforms: dict, kind_platforms: dict[str, tuple[str, str]]) -> dict[str, str]:
    """The image of the library each kind proposes: the newest tag whose vendor and OS are the
    kind's. ``platforms`` maps a reference to its ``Platform`` (``vendor``, ``os``)."""
    found: dict[str, str] = {}
    for kind, (vendor, model) in kind_platforms.items():
        refs = [
            ref
            for ref, platform in platforms.items()
            if (platform.vendor, platform.os) == (vendor, model)
        ]
        if refs:
            found[kind] = max(refs, key=_version_key)
    return found


def form_defaults(platforms: dict, kind_platforms: dict[str, tuple[str, str]]) -> dict:
    """What the template form fills per kind: ``KIND_DEFAULTS`` plus the image of the library
    the kind proposes, as JSON-ready values."""
    images = kind_images(platforms, kind_platforms)
    result = {}
    for kind, values in KIND_DEFAULTS.items():
        entry = {
            key: str(value) if key in ("category", "netmap_type") else value
            for key, value in values.items()
        }
        if kind in images:
            entry["default_image"] = images[kind]
        result[kind] = entry
    return result
