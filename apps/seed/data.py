"""The demo data loaded by the seed: hosts, registries, images, templates, labs, users, teams.

Plain Python values, read by ``apps.seed.services.demo``. Units are the model ones (MB, bytes,
ports); dates are wall-clock times of ``DISPLAY_TIME_ZONE``, as the pages show them.

Only ``evpn-fabric`` has a hand-drawn topology. The other labs get a small topology with their
node count, built from the templates the "Labs" column of the Templates page counts
(srlinux 4 labs, ceos 3, xrd 1, crpd 0, fortigate 2, panos 1, linux 6, nginx 2).
"""

GB = 1024**3

#: Password of every demo user (``ModelBackend``, DEBUG only).
DEMO_PASSWORD = "netstudio-demo"

#: Demo users: username, first name, last name, email, role.
USERS = [
    ("alice", "Alice", "A.", "alice@example.com", "administrator"),
    ("bob", "Bob", "B.", "bob@example.com", "lab_user"),
    ("sarah", "Sarah", "M.", "sarah@example.com", "lab_user"),
    ("amine", "Amine", "K.", "amine@example.com", "lab_user"),
    ("thomas", "Thomas", "D.", "thomas@example.com", "viewer"),
    ("emma", "Emma", "N.", "emma@example.com", "viewer"),
]

#: Demo teams: name, description, members, labs shared with the team and
#: the access of those shares ("Trainees" have read-only access to the training labs).
TEAMS = [
    (
        "Network team",
        "Network engineers, lab builders",
        ["alice", "bob", "sarah", "thomas"],
        ["evpn-fabric", "bgp-peering", "segment-routing"],
        "write",
    ),
    (
        "Prelude dev",
        "Collector and Topology Engine developers",
        ["alice", "sarah", "amine"],
        ["collector-e2e", "te-demo"],
        "write",
    ),
    (
        "Trainees",
        "New hires, read-only access to training labs",
        ["thomas", "emma"],
        ["ospf-basics"],
        "read",
    ),
]

#: Hosts. ``daemon`` None means never enrolled (``pending``); ``seen_s`` is "last seen N s
#: ago"; cpu, mem and disk are the totals, the ``*_free`` and ``cpu_use`` values the facts. An
#: edition with a host limit keeps the first ones.
HOSTS = [
    {
        "name": "lab-host-1",
        "address": "lab-host-1.example.com",
        "daemon": "0.4.2",
        "clab": "0.71.0",
        "docker": "28.3.1",
        "cpu": 32,
        "cpu_use": 41,
        "mem": 128,
        "mem_free": 61,
        "disk": 1800,
        "disk_free": 940,
        "ports": (20000, 29999),
        "pool": "172.20.0.0/16",
        "seen_s": 12,
        "maintenance": False,
    },
    {
        "name": "lab-host-2",
        "address": "lab-host-2.example.com",
        "daemon": "0.4.2",
        "clab": "0.71.0",
        "docker": "28.3.1",
        "cpu": 16,
        "cpu_use": 12,
        "mem": 64,
        "mem_free": 48,
        "disk": 900,
        "disk_free": 610,
        "ports": (20000, 24999),
        "pool": "172.21.0.0/16",
        "seen_s": 4,
        "maintenance": False,
    },
    {
        "name": "lab-host-3",
        "address": "10.10.4.23",
        "daemon": "0.4.1",
        "clab": "0.69.3",
        "docker": "27.5.0",
        "cpu": 24,
        "cpu_use": 3,
        "mem": 96,
        "mem_free": 90,
        "disk": 1200,
        "disk_free": 1010,
        "ports": (30000, 34999),
        "pool": "172.22.0.0/16",
        "seen_s": 20,
        "maintenance": True,
    },
    {
        "name": "lab-host-4",
        "address": "lab-host-4.example.com",
        "daemon": None,
        "ports": (20000, 29999),
        "pool": "172.23.0.0/16",
    },
]

#: Registries: name, url, auth, username, last test ok, last test date.
#: Docker Hub exists already (reference data, migration ``catalog.0004``): the seed only
#: updates it.
REGISTRIES = [
    ("Docker Hub", "registry-1.docker.io", "anonymous", "", True, "20 Oct 2026 08:00"),
    ("GitHub Container Registry", "ghcr.io", "anonymous", "", True, "20 Oct 2026 08:00"),
    (
        "Arolo registry",
        "registry.arolo-solutions.com",
        "token",
        "netstudio-pull",
        True,
        "20 Oct 2026 08:00",
    ),
    ("Quay", "quay.io", "basic", "alice", False, "18 Oct 2026 16:20"),
]

#: Message of a failed registry test (the demo shows the error state only).
REGISTRY_ERROR = "Authentication failed: 401 Unauthorized"

#: Images: repository, tag, start of the image id, size in GB, registry url (None for an
#: upload), added on, added by, update available, hosts that have it.
IMAGES = [
    (
        "ghcr.io/nokia/srlinux",
        "25.7.1",
        "3f1c9a",
        2.1,
        "ghcr.io",
        "2 Oct 2026",
        "alice",
        False,
        ["lab-host-1", "lab-host-2"],
    ),
    (
        "ceos",
        "4.34.1F",
        "a88e02",
        2.6,
        "registry.arolo-solutions.com",
        "28 Sep 2026",
        "alice",
        False,
        ["lab-host-1"],
    ),
    (
        "vrnetlab/fortinet_fortigate",
        "7.4.5",
        "0b7d51",
        1.4,
        None,
        "1 Oct 2026",
        "sarah",
        False,
        ["lab-host-1", "lab-host-2"],
    ),
    (
        "vrnetlab/paloalto_panos",
        "11.1.4",
        "c41e77",
        5.8,
        None,
        "1 Oct 2026",
        "sarah",
        False,
        ["lab-host-2"],
    ),
    (
        "ios-xr/xrd-control-plane",
        "24.4.1",
        "9e20f3",
        1.2,
        None,
        "20 Sep 2026",
        "bob",
        False,
        ["lab-host-2"],
    ),
    (
        "juniper/crpd",
        "24.4R1",
        "51aa0c",
        0.5,
        "registry.arolo-solutions.com",
        "20 Sep 2026",
        "bob",
        False,
        [],
    ),
    (
        "ghcr.io/srl-labs/network-multitool",
        "latest",
        "77d1be",
        0.1,
        "ghcr.io",
        "2 Oct 2026",
        "alice",
        True,
        ["lab-host-1", "lab-host-2"],
    ),
    (
        "nginx",
        "1.29-alpine",
        "1d2f88",
        0.05,
        "registry-1.docker.io",
        "5 Oct 2026",
        "alice",
        False,
        ["lab-host-1"],
    ),
]

#: Templates. ``slug`` is the demo id, used by the topologies below.
TEMPLATES = [
    {
        "slug": "srlinux",
        "name": "Nokia SR Linux",
        "category": "router",
        "vendor": "Nokia",
        "kind": "nokia_srlinux",
        "image": "ghcr.io/nokia/srlinux:25.7.1",
        "if_pattern": "e1-{n}",
        "if_max": 32,
        "cpu": "2",
        "memory_mb": 4096,
        "ports": [(22, "tcp", "SSH")],
        "extract": True,
        "creds": "admin / NokiaSrl1!",
        "enabled": True,
    },
    {
        "slug": "ceos",
        "name": "Arista cEOS",
        "category": "router",
        "vendor": "Arista",
        "kind": "arista_ceos",
        "image": "ceos:4.34.1F",
        "if_pattern": "eth{n}",
        "if_max": 24,
        "cpu": "1",
        "memory_mb": 2048,
        "ports": [(22, "tcp", "SSH")],
        "extract": True,
        "creds": "admin / admin",
        "enabled": True,
    },
    {
        "slug": "xrd",
        "name": "Cisco XRd",
        "category": "router",
        "vendor": "Cisco",
        "kind": "cisco_xrd",
        "image": "ios-xr/xrd-control-plane:24.4.1",
        "if_pattern": "Gi0-0-0-{n}",
        "if_start": 0,
        "if_max": 16,
        "cpu": "2",
        "memory_mb": 4096,
        "ports": [(22, "tcp", "SSH")],
        "extract": True,  # extracted with xrcmd since 7c415f2
        "creds": "clab / clab@123",
        "enabled": True,
    },
    {
        "slug": "crpd",
        "name": "Juniper cRPD",
        "category": "router",
        "vendor": "Juniper",
        "kind": "juniper_crpd",
        "image": "juniper/crpd:24.4R1",
        "if_pattern": "eth{n}",
        "if_max": 16,
        "cpu": "1",
        "memory_mb": 1024,
        "ports": [(22, "tcp", "SSH")],
        "extract": True,
        "creds": "root / clab123",
        "enabled": False,
    },
    {
        "slug": "fortigate",
        "name": "FortiGate",
        "category": "firewall",
        "vendor": "Fortinet",
        "kind": "fortinet_fortigate",
        "image": "vrnetlab/fortinet_fortigate:7.4.5",
        "if_pattern": "port{n}",
        "if_max": 10,
        "cpu": "1",
        "memory_mb": 2048,
        "ports": [(22, "tcp", "SSH")],
        "extract": True,
        "creds": "admin / NetStudio#2026",
        "enabled": True,
    },
    {
        "slug": "panos",
        "name": "Palo Alto PAN-OS",
        "category": "firewall",
        "vendor": "Palo Alto",
        "kind": "paloalto_panos",
        "image": "vrnetlab/paloalto_panos:11.1.4",
        "if_pattern": "eth{n}",
        "if_max": 8,
        "cpu": "4",
        "memory_mb": 8192,
        "ports": [(22, "tcp", "SSH")],
        "extract": True,
        "creds": "admin / Admin@123",
        "enabled": True,
    },
    {
        "slug": "linux",
        "name": "Linux host",
        "category": "app",
        "vendor": "Generic",
        "kind": "linux",
        "image": "ghcr.io/srl-labs/network-multitool:latest",
        "if_pattern": "eth{n}",
        "if_max": 8,
        "cpu": "0.5",
        "memory_mb": 512,
        "ports": [],
        "extract": False,
        "creds": "",
        "enabled": True,
    },
    {
        "slug": "nginx",
        "name": "Web server",
        "category": "app",
        "vendor": "Generic",
        "kind": "linux",
        "image": "nginx:1.29-alpine",
        "if_pattern": "eth{n}",
        "if_max": 4,
        "cpu": "0.5",
        "memory_mb": 256,
        "ports": [],
        "extract": False,
        "creds": "",
        "enabled": True,
        "volumes": [("html", "/usr/share/nginx/html")],
    },
]

#: NetMap.js device type of each category (``Template.netmap_type``).
NETMAP_TYPES = {"router": "router", "firewall": "firewall", "app": "server"}

#: The topology of ``evpn-fabric``, as the lab page and the studio show it. A node is
#: ``(name, template, runtime state, management address, x, y)`` plus options: ``fixed``
#: (fixed management address), ``mgmt_off``, ``label`` and ``volumes`` ``(name, path, size)``.
EVPN_NODES = [
    ("spine1", "srlinux", "running", "172.20.3.11", 260, 80, {}),
    ("spine2", "srlinux", "running", "172.20.3.12", 540, 80, {}),
    ("leaf1", "ceos", "running", "172.20.3.21", 160, 260, {}),
    ("leaf2", "ceos", "exited", "172.20.3.22", 640, 260, {}),
    ("fw1", "fortigate", "running", "172.20.3.31", 400, 260, {}),
    (
        "app1",
        "linux",
        "running",
        "172.20.3.41",
        80,
        430,
        {
            "fixed": True,
            "label": "collector",
            "volumes": [
                ("data", "/var/lib/collector", int(1.4 * GB)),
                ("config", "/etc/collector", 24 * 1024),
            ],
        },
    ),
    (
        "app2",
        "nginx",
        "running",
        "172.20.3.42",
        260,
        430,
        {"volumes": [("html", "/usr/share/nginx/html", 12 * 1024**2)]},
    ),
    ("app3", "linux", "running", None, 720, 430, {"mgmt_off": True, "label": "traffic generator"}),
]

#: Links of ``evpn-fabric``: ``(a node, a interface, b node, b interface)``.
EVPN_LINKS = [
    ("spine1", "e1-1", "leaf1", "eth1"),
    ("spine1", "e1-2", "leaf2", "eth1"),
    ("spine2", "e1-1", "leaf1", "eth2"),
    ("spine2", "e1-2", "leaf2", "eth2"),
    ("spine1", "e1-3", "fw1", "port1"),
    ("spine2", "e1-3", "fw1", "port2"),
    ("leaf1", "eth3", "app1", "eth1"),
    ("leaf1", "eth4", "app2", "eth1"),
    ("leaf2", "eth3", "app3", "eth1"),
]

#: Port forwards of ``evpn-fabric``: node, node port, protocol, host port, description, status.
#: ``pending_remove`` and ``pending_add`` rules were saved on the running lab.
EVPN_FORWARDS = [
    ("spine1", 22, "tcp", 20022, "SSH", "deployed"),
    ("spine1", 57400, "tcp", 20400, "gNMI", "deployed"),
    ("leaf1", 830, "tcp", 20830, "NETCONF", "pending_remove"),
    ("spine2", 22, "tcp", 20023, "SSH", "deployed"),
    ("leaf1", 22, "tcp", 20024, "SSH", "deployed"),
    ("leaf2", 22, "tcp", 20025, "SSH", "deployed"),
    ("fw1", 22, "tcp", 20026, "SSH", "deployed"),
    ("fw1", 443, "tcp", 20443, "Web UI", "deployed"),
    ("app2", 80, "tcp", 20080, "Web", "deployed"),
    ("app1", 9090, "tcp", 20090, "Collector UI", "pending_add"),
]


#: Saved configuration versions of ``evpn-fabric``: latest
#: version number per router and firewall; versions 1 to n are created. Apps have none.
EVPN_CONFIGS = {"spine1": 7, "spine2": 4, "leaf1": 5, "leaf2": 5, "fw1": 2}
#: Comments of the versions, from the latest back.
EVPN_CONFIG_COMMENTS = ["", "BGP OK", "", "before firewall rules"]
#: Text of a saved configuration, per containerlab kind: ``{node}`` and ``{version}`` replaced.
CONFIG_TEXTS = {
    "nokia_srlinux": "# {node} v{version}\nset / system name host-name {node}\n"
    "set / network-instance default protocols bgp autonomous-system 65000\n",
    "arista_ceos": "! {node} v{version}\nhostname {node}\n"
    "router bgp 65000\n   router-id 10.0.0.{version}\n",
    "fortinet_fortigate": "# {node} v{version}\n"
    "config system global\n    set hostname {node}\nend\n",
}

#: containerlab labs found on a host that NetStudio did not deploy (the
#: Unmanaged tab of the host page): host, name, containers, network, subnet, first seen.
UNMANAGED_LABS = [
    (
        "lab-host-1",
        "clab-scratch",
        [
            {"name": "srl1", "container": "clab-scratch-srl1", "state": "running"},
            {"name": "srl2", "container": "clab-scratch-srl2", "state": "running"},
            {"name": "client", "container": "clab-scratch-client", "state": "running"},
        ],
        "clab",
        "172.20.20.0/24",
        "20 Oct 2026 10:04",
    ),
]


def _grid(names_templates: list[tuple[str, str]], per_row: int = 4) -> list[tuple]:
    """Place ``(name, template)`` pairs on a grid: ``(name, template, x, y)``."""
    return [
        (name, template, 120 + 180 * (index % per_row), 80 + 170 * (index // per_row))
        for index, (name, template) in enumerate(names_templates)
    ]


#: Demo labs, in creation order (``evpn-fabric`` first: its management subnet is fixed, the
#: other deployed labs take the next free ones). ``nodes`` and ``links`` are given for the
#: labs without a hand-drawn topology; interfaces are then numbered
#: in link order.
LABS = [
    {
        "name": "evpn-fabric",
        "description": "EVPN-VXLAN fabric, 2 spines, 2 leaves, FortiGate at the edge",
        "owner": "alice",
        "host": "lab-host-1",
        "state": "running",
        "last_start": "20 Oct 2026 09:12",
        "tags": ["evpn", "demo"],
        "mgmt_subnet": "172.20.3.0/24",
    },
    {
        "name": "bgp-peering",
        "description": "eBGP between three ASes, route reflectors",
        "owner": "bob",
        "host": "lab-host-1",
        "state": "paused",
        "last_start": "17 Oct 2026 14:03",
        "tags": ["bgp", "training"],
        "nodes": _grid(
            [
                ("rr1", "srlinux"),
                ("as1-r1", "srlinux"),
                ("as2-r1", "srlinux"),
                ("as3-r1", "srlinux"),
                ("client1", "linux"),
                ("client2", "linux"),
            ]
        ),
        "links": [
            ("rr1", "as1-r1"),
            ("as1-r1", "as2-r1"),
            ("as1-r1", "as3-r1"),
            ("as2-r1", "as3-r1"),
            ("as2-r1", "client1"),
            ("as3-r1", "client2"),
        ],
    },
    {
        "name": "collector-e2e",
        "description": "Prelude Collector end-to-end tests, gNMI + SNMP",
        "owner": "alice",
        "host": "lab-host-1",
        "state": "degraded",
        "last_start": "19 Oct 2026 18:40",
        "tags": ["prelude", "ci"],
        "nodes": _grid(
            [
                ("spine1", "srlinux"),
                ("spine2", "srlinux"),
                ("leaf1", "srlinux"),
                ("leaf2", "srlinux"),
                ("ce1", "ceos"),
                ("ce2", "ceos"),
                ("ce3", "ceos"),
                ("ce4", "ceos"),
                ("collector", "linux"),
                ("gnmic", "linux"),
                ("snmpsim", "linux"),
            ]
        ),
        "links": [
            ("spine1", "leaf1"),
            ("spine1", "leaf2"),
            ("spine2", "leaf1"),
            ("spine2", "leaf2"),
            ("leaf1", "ce1"),
            ("leaf1", "ce2"),
            ("leaf2", "ce3"),
            ("leaf2", "ce4"),
            ("ce1", "collector"),
            ("ce2", "gnmic"),
            ("ce3", "snmpsim"),
        ],
        "exited": ["ce4"],
    },
    {
        "name": "fw-policy",
        "description": "PAN-OS and FortiGate policy migration",
        "owner": "sarah",
        "host": "lab-host-2",
        "state": "deploying",
        "last_start": "20 Oct 2026 12:51",
        "tags": ["firewall"],
        "nodes": _grid(
            [
                ("pa-fw", "panos"),
                ("fg-fw", "fortigate"),
                ("inside", "linux"),
                ("outside", "linux"),
                ("dmz", "linux"),
            ]
        ),
        "links": [
            ("inside", "pa-fw"),
            ("pa-fw", "outside"),
            ("inside", "fg-fw"),
            ("fg-fw", "outside"),
            ("fg-fw", "dmz"),
        ],
    },
    {
        "name": "segment-routing",
        "description": "SR-MPLS with XRd and SR Linux",
        "owner": "bob",
        "host": "lab-host-2",
        "state": "stopped",
        "last_start": "12 Oct 2026 10:30",
        "tags": ["sr", "mpls"],
        "nodes": _grid(
            [
                ("pe1", "xrd"),
                ("pe2", "xrd"),
                ("p1", "xrd"),
                ("p2", "xrd"),
                ("p3", "srlinux"),
                ("ce1", "srlinux"),
                ("ce2", "srlinux"),
            ]
        ),
        "links": [
            ("pe1", "p1"),
            ("p1", "p2"),
            ("p2", "pe2"),
            ("pe1", "p3"),
            ("p3", "pe2"),
            ("ce1", "pe1"),
            ("pe2", "ce2"),
        ],
    },
    {
        "name": "te-demo",
        "description": "Topology Engine customer demo",
        "owner": "alice",
        "host": "lab-host-1",
        "state": "failed",
        "last_start": "20 Oct 2026 08:02",
        "tags": ["prelude", "demo"],
        "nodes": _grid(
            [
                ("r1", "ceos"),
                ("r2", "ceos"),
                ("r3", "ceos"),
                ("r4", "ceos"),
                ("te-server", "linux"),
                ("probe1", "linux"),
                ("probe2", "linux"),
                ("portal", "nginx"),
                ("docs", "nginx"),
            ]
        ),
        "links": [
            ("r1", "r2"),
            ("r2", "r3"),
            ("r3", "r4"),
            ("r4", "r1"),
            ("r1", "te-server"),
            ("r2", "probe1"),
            ("r3", "probe2"),
            ("r4", "portal"),
            ("r4", "docs"),
        ],
    },
    {
        "name": "ospf-basics",
        "description": "OSPF areas for the new hires",
        "owner": "sarah",
        "host": "lab-host-2",
        "state": "draft",
        "last_start": None,
        "tags": ["training"],
        "nodes": _grid(
            [
                ("area0-r1", "linux"),
                ("area0-r2", "linux"),
                ("area1-r1", "linux"),
                ("area2-r1", "linux"),
            ]
        ),
        "links": [
            ("area0-r1", "area0-r2"),
            ("area0-r1", "area1-r1"),
            ("area0-r2", "area2-r1"),
        ],
    },
]

#: Path of transitions from ``draft`` to each lab state.
STATE_PATHS = {
    "draft": [],
    "deploying": ["deploying"],
    "running": ["deploying", "running"],
    "degraded": ["deploying", "degraded"],
    "failed": ["deploying", "failed"],
    "paused": ["deploying", "running", "pausing", "paused"],
    "stopped": ["deploying", "running", "stopping", "stopped"],
}

#: Container state of the nodes of a lab in each state (``exited`` lists the exceptions).
RUNTIME_STATES = {
    "deploying": "created",
    "running": "running",
    "degraded": "running",
    "failed": "exited",
    "paused": "paused",
}


# ``seed_demo --large``: the volume of the performance budget, on top
# of the base demo data. 4 + 1 hosts, 7 + 13 labs, 50 + 13 x 12 = 206 nodes.

#: The extra host of ``--large``: enrolled, its own pool and port range.
LARGE_HOSTS = [
    {
        "name": "lab-host-5",
        "address": "lab-host-5.example.com",
        "daemon": "0.4.2",
        "clab": "0.71.0",
        "docker": "28.3.1",
        "cpu": 64,
        "cpu_use": 27,
        "mem": 256,
        "mem_free": 140,
        "disk": 3600,
        "disk_free": 2200,
        "ports": (40000, 49999),
        "pool": "172.24.0.0/16",
        "seen_s": 8,
        "maintenance": False,
    },
]

#: Number of generated labs of ``--large``.
LARGE_LAB_COUNT = 13

#: Finished operations of ``--large`` per lab (the Activity volume measured by
#: ``measure_pages``): 20 labs give 2000 rows, one every 2 hours back from ``LARGE_HISTORY_END``.
LARGE_HISTORY_PER_LAB = 100
LARGE_HISTORY_END = "21 Oct 2026 09:00"
#: Kinds the history cycles through.
LARGE_HISTORY_KINDS = ["lab_start", "topology_save", "config_extract", "forward_change", "lab_stop"]

#: States and owners the generated labs cycle through.
LARGE_STATES = ["running", "stopped", "running", "draft", "degraded", "paused"]
LARGE_OWNERS = ["alice", "bob", "sarah", "amine"]


def _scale_topology() -> tuple[list[tuple], list[tuple[str, str]]]:
    """A 12-node leaf-spine fabric: 2 spines, 6 leaves (SR Linux and cEOS), 4 Linux hosts.

    Every leaf is cabled to both spines and the first four leaves to one host: 16 links.
    """
    spines = [f"spine{n}" for n in (1, 2)]
    leaves = [f"leaf{n}" for n in range(1, 7)]
    hosts = [f"host{n}" for n in range(1, 5)]
    nodes = _grid(
        [(name, "srlinux") for name in spines]
        + [(name, "srlinux" if index % 2 else "ceos") for index, name in enumerate(leaves)]
        + [(name, "linux") for name in hosts],
        per_row=6,
    )
    links = [(spine, leaf) for leaf in leaves for spine in spines]
    links += list(zip(leaves, hosts, strict=False))
    return nodes, links


def large_labs() -> list[dict]:
    """The labs ``scale-01`` to ``scale-13`` of ``--large``, all on ``lab-host-5``."""
    nodes, links = _scale_topology()
    labs = []
    for index in range(LARGE_LAB_COUNT):
        state = LARGE_STATES[index % len(LARGE_STATES)]
        labs.append(
            {
                "name": f"scale-{index + 1:02d}",
                "description": "Leaf-spine fabric generated for the performance budget",
                "owner": LARGE_OWNERS[index % len(LARGE_OWNERS)],
                "host": "lab-host-5",
                "state": state,
                "last_start": None if state == "draft" else "21 Oct 2026 10:00",
                "tags": ["scale"],
                "nodes": nodes,
                "links": links,
            }
        )
    return labs


#: Build source and finished build of the demo: the upstream vrnetlab, its recipes at a commit,
#: and FortiGate 7.6.7 built on lab-host-1. No Git access when seeding.
BUILD_SOURCE = {
    "name": "vrnetlab",
    "url": "https://github.com/srl-labs/vrnetlab.git",
    "ref": "master",
    "commit": "8f3c1d29a7b64e05c9d1f2a3b4c5d6e7f8091a2b",
    "recipes": [
        "cisco/c8000v",
        "cisco/csr1000v",
        "cisco/n9kv",
        "cisco/xrv9k",
        "fortinet/fortigate",
        "juniper/vjunosrouter",
        "juniper/vjunosswitch",
        "paloalto/pan",
    ],
    "scanned": "3 Nov 2026 08:40",
}
BUILDS = [
    {
        "recipe": "fortinet/fortigate",
        "version": "7.6.7",
        "target": "vrnetlab/fortinet_fortigate:7.6.7",
        "vendor": "FGT_VM64_KVM-v7.6.7.F-build3401-FORTINET.out.kvm.zip",
        "vendor_gb": 0.1,
        "image_gb": 1.5,
        "disk_name": "fortios-v7.6.7.qcow2",
        "host": "lab-host-1",
        "by": "alice",
        "at": "3 Nov 2026 08:52",
        "minutes": 7,
    },
]
