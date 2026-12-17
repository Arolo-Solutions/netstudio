"""Studio payloads and template data for the topology service tests (studio payload format)."""

import json
from pathlib import Path

from django.conf import settings

from apps.catalog.models import Image, Template
from apps.catalog.tests.helpers import drop_shipped, make_template
from apps.catalog.tests.images.factories import make_image
from apps.hosts.models import Host, HostImage

#: The shared test topologies, also used by the lab host runs.
TOPOLOGIES = Path(settings.BASE_DIR) / "tests" / "topologies"

SRL_IMAGE = "ghcr.io/nokia/srlinux:25.7.1"
LINUX_IMAGE = "ghcr.io/srl-labs/network-multitool:latest"


def make_templates() -> dict[str, Template]:
    """Create a router (``srl``, e1-1 to e1-4) and an app (``linux``, eth1 to eth8) and images.

    The shipped templates (catalog ``0005``) are deleted first: the tests see these only.
    """
    drop_shipped()
    make_image("ghcr.io/nokia/srlinux", "25.7.1")
    make_image("ghcr.io/nokia/srlinux", "25.10.5")
    make_image("ghcr.io/srl-labs/network-multitool", "latest")
    srl = make_template("SRL", default_image=SRL_IMAGE, if_max=4)
    linux = make_template(
        "Linux",
        category=Template.Category.APP,
        kind=Template.Kind.LINUX,
        default_image=LINUX_IMAGE,
        if_pattern="eth{n}",
        if_max=8,
        cpu=1,
        memory_mb=512,
        vendor="Linux",
        port_forwards=(),
    )
    # The names used by tests/topologies/*.json.
    srlinux = make_template("Nokia SRLinux", default_image="ghcr.io/nokia/srlinux:25.10.5")
    return {"srl": srl, "linux": linux, "nokia-srlinux": srlinux}


def load_images(host: Host) -> None:
    """Mark every library image as loaded on ``host`` (no "image not on the host" warning)."""
    HostImage.objects.bulk_create(
        HostImage(host=host, image=image, present=True) for image in Image.objects.all()
    )


def node(node_id, name: str, template: str = "srl", **fields) -> dict:
    """Return a payload node with the defaults of its template."""
    image = SRL_IMAGE if template == "srl" else LINUX_IMAGE
    values = {
        "id": node_id,
        "name": name,
        "template": template,
        "image_reference": image,
        "label": "",
        "cpu": 2.0 if template == "srl" else 1.0,
        "memory_mb": 4096 if template == "srl" else 512,
        "env": {},
        "startup_choice": "latest",
        "startup_version": None,
        "mgmt_on": True,
        "mgmt_mode": "auto",
        "mgmt_ipv4": None,
        "x": 0.0,
        "y": 0.0,
        "forwards": [],
        "volumes": [],
    }
    values.update(fields)
    return values


def link(link_id, a_node, a_interface: str, b_node, b_interface: str, **fields) -> dict:
    """Return a payload link."""
    return {
        "id": link_id,
        "a_node": a_node,
        "a_interface": a_interface,
        "b_node": b_node,
        "b_interface": b_interface,
        "label": "",
        "mtu": None,
        **fields,
    }


def payload(nodes: list[dict], links: list[dict] = (), version: int | None = None, **lab) -> dict:
    """Return a studio payload."""
    return {
        "expected_version": version,
        "lab": {"mgmt_outbound": True, "update_images_at_start": False, **lab},
        "nodes": list(nodes),
        "links": list(links),
        "layout": {"zoom": 1.0, "pan": {"x": 0, "y": 0}},
    }


def two_routers() -> dict:
    """Two linked routers, both new."""
    return payload(
        [node("new-1", "spine1"), node("new-2", "leaf1")],
        [link("new-3", "new-1", "e1-1", "new-2", "e1-1")],
    )


def load_topology(name: str) -> dict:
    """Return a shared test topology (``tests/topologies/<name>.json``)."""
    return json.loads((TOPOLOGIES / f"{name}.json").read_text())


#: The evpn-fabric demo topology in the payload format.
DEMO_TOPOLOGY = Path(__file__).parent / "data" / "evpn-fabric.json"


def make_demo_templates() -> dict[str, Template]:
    """``make_templates`` plus the other templates and images of the evpn-fabric demo topology."""
    templates = make_templates()
    make_image("ceos", "4.34.1F")
    make_image("vrnetlab/fortinet_fortigate", "7.4.5")
    make_image("nginx", "1.29-alpine")
    templates["arista-ceos"] = make_template(
        "Arista cEOS",
        kind=Template.Kind.ARISTA_CEOS,
        default_image="ceos:4.34.1F",
        vendor="Arista",
        if_pattern="eth{n}",
        if_max=24,
        cpu=1,
        memory_mb=2048,
    )
    templates["fortigate"] = make_template(
        "FortiGate",
        category=Template.Category.FIREWALL,
        kind=Template.Kind.FORTINET_FORTIGATE,
        default_image="vrnetlab/fortinet_fortigate:7.4.5",
        vendor="Fortinet",
        netmap_type=Template.NetmapType.FIREWALL,
        if_pattern="port{n}",
        if_max=10,
    )
    templates["web-server"] = make_template(
        "Web server",
        category=Template.Category.APP,
        kind=Template.Kind.LINUX,
        default_image="nginx:1.29-alpine",
        vendor="Generic",
        netmap_type=Template.NetmapType.SERVER,
        if_pattern="eth{n}",
        if_max=4,
        cpu=1,
        memory_mb=256,
        port_forwards=(),
        volumes=({"name": "html", "path": "/usr/share/nginx/html"},),
    )
    return templates


def load_demo_topology() -> dict:
    """Return the evpn-fabric demo topology."""
    return json.loads(DEMO_TOPOLOGY.read_text())
