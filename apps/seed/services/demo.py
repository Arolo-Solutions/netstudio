"""Loading the demo data (``manage.py seed_demo``).

Idempotent: everything is matched on its natural key (username, team name, host name,
registry url, live image reference, template slug, lab name on its host).

- Users, teams, hosts, registries, images and templates are brought back to the demo values
  on every run (the demo users get the demo password and their role again).
- A lab is created with its topology and taken to its demo state on the first run only; a
  lab that exists already is left as it is (it may have been edited or started since).
- The saved configurations of ``evpn-fabric`` are added to a node that has none; the unmanaged
  lab of ``lab-host-1`` is brought back to the demo values.

The edition limits the hosts (``settings.EDITION.max_hosts``): with one host (Core), the labs,
images and builds of the other demo hosts go to ``lab-host-1``.

Labs go through the real services: ``save_topology`` writes the topology, ``transition_to``
walks the state machine, ``allocate_lab_subnet`` and ``allocate_node_address`` give the
management addresses.

``large`` (``seed_demo --large``) adds ``data.LARGE_HOSTS``, the
labs of ``data.large_labs()`` and an operation history (``seed_history``), the volume the
list, detail, map and Activity pages are measured on.
"""

import hashlib
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import Team, TeamMembership, User
from apps.accounts.services.roles import set_role
from apps.catalog.images.services.recipes import recipe_for
from apps.catalog.models import BuildSource, Image, ImageBuild, Registry, Template
from apps.catalog.services.measured_services import MEASURED_SERVICES
from apps.catalog.services.templates import save_template
from apps.hosts.models import DaemonCredential, Host, HostImage, UnmanagedLab
from apps.labs.models import Lab, LabShare, Link, Node, NodeConfig, NodeVolume, PortForward
from apps.labs.services.addressing import allocate_lab_subnet, allocate_node_address
from apps.labs.services.topology.payload import (
    ForwardSpec,
    LinkSpec,
    NodeSpec,
    Topology,
    VolumeSpec,
    lab_payload,
    parse_payload,
)
from apps.labs.services.topology.save import save_topology
from apps.operations.models import Job, Operation
from apps.operations.models.operation import LOG_TIME_FORMAT
from apps.operations.services.labs import start_jobs
from apps.seed import data

logger = logging.getLogger(__name__)

#: Models counted in the report of the command, with their label.
COUNTED = [
    ("users", User),
    ("teams", Team),
    ("hosts", Host),
    ("registries", Registry),
    ("build sources", BuildSource),
    ("images", Image),
    ("templates", Template),
    ("labs", Lab),
    ("nodes", Node),
    ("links", Link),
    ("port forwards", PortForward),
    ("volumes", NodeVolume),
    ("lab shares", LabShare),
    ("configurations", NodeConfig),
    ("unmanaged labs", UnmanagedLab),
]


class SeedRefused(Exception):
    """The demo data is loaded only with ``DEBUG`` on (known passwords, fake hosts)."""


def _when(text: str) -> datetime:
    """Return ``20 Oct 2026 09:12`` (or ``2 Oct 2026``) as an aware datetime of the display zone."""
    fmt = "%d %b %Y %H:%M" if ":" in text else "%d %b %Y"
    return datetime.strptime(text, fmt).replace(tzinfo=ZoneInfo(settings.DISPLAY_TIME_ZONE))


def counts() -> dict[str, int]:
    """Return the number of rows of each seeded model."""
    return {label: model.objects.count() for label, model in COUNTED}


def seed_demo(large: bool = False) -> dict[str, int]:
    """Load the demo data in one transaction and return the counts. DEBUG only.

    ``large`` adds one host, when the edition allows it, and 13 generated labs (20 labs and 206
    nodes in all).
    """
    if not settings.DEBUG:
        raise SeedRefused("seed_demo loads users with a known password: it runs only with DEBUG.")
    with transaction.atomic():
        users = seed_users()
        hosts = seed_hosts()
        # Before the labs: a subnet allocation skips the unmanaged lab's subnet.
        seed_unmanaged_labs(hosts)
        registries = seed_registries()
        seed_images(users, hosts, registries)
        seed_builds(users, hosts)
        templates = seed_templates(users)
        labs = seed_labs(users, hosts, templates)
        seed_configs(users, labs["evpn-fabric"])
        seed_teams(users, labs)
        if large:
            hosts.update(seed_hosts(data.LARGE_HOSTS, len(hosts)))
            labs.update(seed_labs(users, hosts, templates, data.large_labs()))
            seed_history(users, labs)
    result = counts()
    logger.info("Demo data loaded: %s", result)
    return result


def seed_users() -> dict[str, User]:
    """Create the demo users, one role each, with the demo password."""
    users = {}
    for username, first, last, email, role in data.USERS:
        user, _ = User.objects.update_or_create(
            username=username,
            defaults={"first_name": first, "last_name": last, "email": email, "is_active": True},
        )
        user.set_password(data.DEMO_PASSWORD)
        user.save(update_fields=["password", "updated_at"])
        set_role(user, role)
        users[username] = user
    return users


def seed_teams(users: dict[str, User], labs: dict[str, Lab]) -> None:
    """Create the teams, their members and the labs shared with them."""
    for name, description, members, shared, access in data.TEAMS:
        team, _ = Team.objects.update_or_create(name=name, defaults={"description": description})
        for username in members:
            TeamMembership.objects.get_or_create(team=team, user=users[username])
        for lab_name in shared:
            LabShare.objects.update_or_create(
                lab=labs[lab_name], team=team, defaults={"access": access}
            )


def seed_hosts(specs: list[dict] | None = None, seeded: int = 0) -> dict[str, Host]:
    """Create the hosts (``data.HOSTS`` by default): enrolled ones with a credential, facts and
    a fresh heartbeat. ``seeded`` hosts already count in the limit of the edition."""
    now = timezone.now()
    hosts = {}
    specs = data.HOSTS if specs is None else specs
    limit = settings.EDITION.max_hosts
    for spec in specs if limit is None else specs[: max(limit - seeded, 0)]:
        start, end = spec["ports"]
        host, _ = Host.objects.update_or_create(
            name=spec["name"],
            defaults={
                "address": spec["address"],
                "port_range_start": start,
                "port_range_end": end,
                "mgmt_pool": spec["pool"],
                "mgmt_prefix_len": 24,
                "maintenance": spec.get("maintenance", False),
            },
        )
        if spec["daemon"]:
            _enroll(host, spec, now)
        host.refresh_status(now)
        hosts[host.name] = host
    return hosts


def _host(hosts: dict[str, Host], name: str) -> Host:
    """Return the demo host ``name``, or the first one when the edition left it out."""
    return hosts.get(name) or next(iter(hosts.values()))


def _enroll(host: Host, spec: dict, now: datetime) -> None:
    """Give ``host`` a daemon credential, versions, facts and a heartbeat ``seen_s`` ago."""
    seen = now - timedelta(seconds=spec["seen_s"])
    # Not a usable secret: the hash of a value nobody holds, so no daemon can sign in with it.
    secret_hash = hashlib.sha256(f"seed-demo:{host.name}".encode()).hexdigest()
    DaemonCredential.objects.update_or_create(
        host=host,
        defaults={
            "secret_hash": secret_hash,
            "issued_at": now - timedelta(days=30),
            "revoked_at": None,
            "last_used_at": seen,
        },
    )
    host.daemon_version = spec["daemon"]
    host.docker_version = spec["docker"]
    host.clab_version = spec["clab"]
    host.last_seen_at = seen
    host.facts = {
        "cpu_count": spec["cpu"],
        "cpu_percent": spec["cpu_use"],
        "memory_total_bytes": spec["mem"] * data.GB,
        "memory_free_bytes": spec["mem_free"] * data.GB,
        "disk_total_bytes": spec["disk"] * data.GB,
        "disk_free_bytes": spec["disk_free"] * data.GB,
        "kernel": "6.8.0-45-generic",
        "docker_ok": True,
    }
    host.save()


def seed_registries() -> dict[str, Registry]:
    """Create the registries; the authenticated ones get a placeholder secret."""
    registries = {}
    # One default at a time: the install may have made another registry the default one.
    Registry.objects.update(is_default=False)
    for name, url, auth, username, ok, tested in data.REGISTRIES:
        registry = Registry.objects.filter(url=url).first() or Registry(url=url)
        registry.name = name
        registry.auth = auth
        registry.username = username
        registry.is_default = url == data.REGISTRIES[0][1]
        registry.set_secret("" if auth == Registry.Auth.ANONYMOUS else "demo-secret")
        registry.last_test_ok = ok
        registry.last_test_at = _when(tested)
        registry.last_test_message = "" if ok else data.REGISTRY_ERROR
        registry.save()
        registries[url] = registry
    return registries


def seed_images(
    users: dict[str, User], hosts: dict[str, Host], registries: dict[str, Registry]
) -> None:
    """Create the live images of the library and where they are loaded.

    They are ``ready`` without an archive on disk: a start refuses one that is not on its host
    (``operations.services.labs.unsendable_images``) and says to pull or upload it again.
    """
    for repository, tag, id_start, size_gb, registry_url, added, by, update, on in data.IMAGES:
        reference = f"{repository}:{tag}"
        image = Image.objects.live().filter(reference=reference).first()
        image = image or Image(repository=repository, tag=tag)
        digest = hashlib.sha256(reference.encode()).hexdigest()
        image.image_id = f"sha256:{id_start}{digest[len(id_start) :]}"
        image.size_bytes = int(Decimal(str(size_gb)) * data.GB)
        image.source = Image.Source.REGISTRY if registry_url else Image.Source.UPLOAD
        image.registry = registries[registry_url] if registry_url else None
        image.manifest_digest = f"sha256:{digest[::-1]}" if registry_url else ""
        image.status = Image.Status.READY
        image.status_message = ""
        image.update_available = update
        image.remote_digest = (
            f"sha256:{hashlib.sha256(digest.encode()).hexdigest()}" if update else ""
        )
        image.checked_at = timezone.now() if registry_url else None
        image.added_by = users[by]
        image.save()
        Image.objects.filter(pk=image.pk).update(created_at=_when(added))
        loaded_on = {_host(hosts, name).pk for name in on}
        for host in hosts.values():
            if host.pk in loaded_on:
                HostImage.objects.update_or_create(
                    host=host, image=image, defaults={"present": True, "loaded_at": _when(added)}
                )
            else:
                HostImage.objects.filter(host=host, image=image).delete()


def seed_builds(users: dict[str, User], hosts: dict[str, Host]) -> None:
    """Create the build source of the demo, already scanned, and its finished builds.

    Each build has its Built image (``ready``, no archive on disk, like the other demo images)
    and a succeeded ``image_build`` operation with the log of a real build.
    """
    spec = data.BUILD_SOURCE
    source, _created = BuildSource.objects.update_or_create(
        name=spec["name"],
        defaults={
            "url": spec["url"],
            "ref": spec["ref"],
            # The upstream repository is public: no credentials.
            "auth": BuildSource.Auth.NONE,
            "username": "",
            "secret_encrypted": "",
            "commit": spec["commit"],
            "recipes": spec["recipes"],
            "scanned_at": _when(spec["scanned"]),
            "last_error": "",
        },
    )
    for item in data.BUILDS:
        repository, tag = item["target"].rsplit(":", 1)
        image = Image.objects.live().filter(reference=item["target"]).first()
        image = image or Image(repository=repository, tag=tag)
        digest = hashlib.sha256(item["target"].encode()).hexdigest()
        image.image_id = f"sha256:{digest}"
        image.size_bytes = int(Decimal(str(item["image_gb"])) * data.GB)
        image.source = Image.Source.BUILD
        image.status = Image.Status.READY
        image.added_by = users[item["by"]]
        image.save()
        at = _when(item["at"])
        Image.objects.filter(pk=image.pk).update(created_at=at)
        host = _host(hosts, item["host"])
        build = ImageBuild.objects.filter(image=image).first() or ImageBuild(image=image)
        operation = build.operation or Operation(kind=Operation.Kind.IMAGE_BUILD)
        operation.host = host
        operation.image = image
        operation.user = users[item["by"]]
        operation.status = Operation.Status.SUCCEEDED
        operation.started_at = at - timedelta(minutes=item["minutes"])
        operation.finished_at = at
        operation.summary = f"{item['target']} built from {item['recipe']} at {spec['commit'][:10]}"
        operation.options = {"recipe": item["recipe"], "reference": item["target"]}
        start = operation.started_at.astimezone(UTC)
        operation.log = "".join(
            f"{start + timedelta(seconds=10 * index):{LOG_TIME_FORMAT}} {line}\n"
            for index, line in enumerate(_build_log(item, spec, host.name))
        )
        operation.save()
        Operation.objects.filter(pk=operation.pk).update(created_at=operation.started_at)
        vendor_sha = hashlib.sha256(item["vendor"].encode()).hexdigest()
        for field, value in {
            "source": source,
            "source_url": spec["url"],
            "commit": spec["commit"],
            "recipe": item["recipe"],
            "kind": recipe_for(item["recipe"]).kind,
            "version": item["version"],
            "target_reference": item["target"],
            "vendor_filename": item["vendor"],
            "vendor_sha256": vendor_sha,
            "vendor_size_bytes": int(Decimal(str(item["vendor_gb"])) * data.GB),
            "disk_filename": item["disk_name"],
            "host": host,
            "operation": operation,
            "status": ImageBuild.Status.SUCCEEDED,
            "created_by": users[item["by"]],
        }.items():
            setattr(build, field, value)
        build.save()
        ImageBuild.objects.filter(pk=build.pk).update(created_at=operation.started_at)
        HostImage.objects.filter(image=image).delete()


def _build_log(item: dict, source: dict, host: str) -> list[str]:
    """Log lines of a finished demo build, as the operation shows them."""
    return [
        f"Build of {item['target']} from {item['recipe']} on {host}",
        f"recipe: {source['url']} at {source['commit'][:10]}",
        f"recipe exported at {source['commit'][:10]}: 1.2 MB",
        f"job image.build queued for {host}",
        "recipe: fortinet/fortigate at " + source["commit"][:10] + " extracted",
        f"{item['vendor']}: downloaded, 98.6 MB",
        f"vendor: fortios.qcow2 extracted from {item['vendor']} as {item['disk_name']}",
        "make: make docker-image in fortinet/fortigate (time limit 2h0m0s)",
        f"make: docker build --build-arg IMAGE={item['disk_name']} -t {item['target']} .",
        "make: done",
        f"save: archive of {item['target']} written, 1.5 GB",
        "upload: archive sent, NetStudio verifies it",
        f"{item['target']} added to the library as Built: sha256:{'0' * 12}, 1.5 GB",
        "cleanup: build folder removed",
        f"{item['target']} built from {item['recipe']} at {source['commit'][:10]}: succeeded",
    ]


def seed_templates(users: dict[str, User]) -> dict[str, Template]:
    """Create the templates through ``save_template``, as the Templates page does.

    Returns the templates by demo id (``srlinux``), the key of the lab topologies.
    """
    templates = {}
    for spec in data.TEMPLATES:
        # A template of the same name made by hand keeps its slug (the slug never changes).
        template = (
            Template.objects.filter(slug=spec["slug"]).first()
            or Template.objects.filter(name=spec["name"]).first()
            or Template(slug=spec["slug"])
        )
        template.name = spec["name"]
        template.category = spec["category"]
        template.vendor = spec["vendor"]
        template.netmap_type = data.NETMAP_TYPES[spec["category"]]
        template.kind = spec["kind"]
        template.default_image = spec["image"]
        template.if_pattern = spec["if_pattern"]
        template.if_start = spec.get("if_start", 1)
        template.if_max = spec["if_max"]
        template.cpu = Decimal(spec["cpu"])
        template.memory_mb = spec["memory_mb"]
        template.credentials_hint = spec["creds"]
        template.config_extraction = spec["extract"]
        template.enabled = spec["enabled"]
        template.full_clean(exclude=["slug"])
        save_template(
            template,
            images=[],
            # 22/tcp is the SSH management service; a measured kind gets its measured
            # services (reference data, catalog.0004); the other ports stay free forwards.
            port_forwards=[
                {"port": port, "protocol": protocol, "description": description}
                for port, protocol, description in spec["ports"]
                if (port, protocol) not in _service_ports(spec)
            ],
            services=_services(spec),
            env=[],
            volumes=[{"name": name, "path": path} for name, path in spec.get("volumes", [])],
            user=users["alice"],
        )
        templates[spec["slug"]] = template
    return templates


def _services(spec: dict) -> list[dict]:
    """Return the management services of a template of the demo: the measured ones of its kind
    (``MEASURED_SERVICES``), else SSH when it forwards 22/tcp."""
    if spec["kind"] in MEASURED_SERVICES:
        return [dict(service) for service in MEASURED_SERVICES[spec["kind"]]]
    return [
        {"service": "ssh", "port": 22, "protocol": "tcp", "default_on": True, "enable": ""}
        for port, protocol, _ in spec["ports"]
        if (port, protocol) == (22, "tcp")
    ]


def _service_ports(spec: dict) -> set[tuple[int, str]]:
    """Return the (port, protocol) of the services of ``spec``: not free forwards too."""
    return {(service["port"], service["protocol"]) for service in _services(spec)}


# Labs.


def seed_labs(
    users: dict[str, User],
    hosts: dict[str, Host],
    templates: dict[str, Template],
    specs: list[dict] | None = None,
) -> dict[str, Lab]:
    """Create the labs (``data.LABS`` by default) missing on their host, each with its
    topology and its state."""
    labs = {}
    for spec in data.LABS if specs is None else specs:
        host = _host(hosts, spec["host"])
        # On its demo host too: a database seeded with every demo host keeps its labs there.
        lab = Lab.objects.filter(
            host__name__in={host.name, spec["host"]}, name=spec["name"]
        ).first()
        if lab is None:
            lab = _create_lab(spec, users, host, templates)
        labs[lab.name] = lab
    return labs


def _create_lab(
    spec: dict, users: dict[str, User], host: Host, templates: dict[str, Template]
) -> Lab:
    """Create one lab, save its topology while it is a draft, then deploy it to its state."""
    owner = users[spec["owner"]]
    lab = Lab.objects.create(
        name=spec["name"],
        description=spec["description"],
        tags=spec["tags"],
        owner=owner,
        host=host,
    )
    is_evpn = "nodes" not in spec
    topology = _evpn_topology(templates) if is_evpn else _generated_topology(spec, templates)
    save_topology(lab, topology, owner, expected_version=None)
    path = data.STATE_PATHS[spec["state"]]
    if not path:
        return lab
    lab.transition_to(path[0], reason="seed_demo")
    _allocate_addresses(lab, spec)
    for state in path[1:]:
        lab.transition_to(state, reason="seed_demo")
    lab.last_started_at = _when(spec["last_start"])
    lab.started_by = owner
    lab.save(update_fields=["last_started_at", "started_by", "updated_at"])
    _set_runtime(lab, spec, is_evpn)
    if is_evpn and lab.state != Lab.State.STOPPED:
        _evpn_pending_forwards(lab, owner)
    if lab.state == Lab.State.DEPLOYING:
        _running_start(lab, owner)
    return lab


#: Log of the start still running of a ``deploying`` lab (operation panel of the lab page):
#: seconds after the start, text.
START_LOG = [
    (1, "checks: topology valid, {host} online, ports free"),
    (2, "images: {count} of {count} present on {host}"),
    (3, "deploy: containerlab deploy -t {lab}.clab.yml"),
    (5, "deploy: creating container {nodes}"),
    (30, "deploy: waiting for the firewalls (vrnetlab VM boot, up to 10 min)"),
]


def _running_start(lab: Lab, owner: User) -> Operation:
    """Create the start of a ``deploying`` lab, running since its last start (the
    Activity page shows "Sarah M. Start fw-policy Running").

    Its jobs are the real ones of a start; the image transfer is done, the deployment waits in
    the queue of the host (a seeded host has no daemon to claim it).
    """
    operation = Operation.objects.create(
        kind=Operation.Kind.LAB_START,
        host=lab.host,
        lab=lab,
        user=owner,
        status=Operation.Status.RUNNING,
        started_at=lab.last_started_at,
        options={"update_images": [], "destroy_first": False},
    )
    for index, (job_type, payload) in enumerate(start_jobs(lab, destroy_first=False)):
        done = job_type == Job.Type.IMAGES_ENSURE
        Job.objects.create(
            operation=operation,
            host=lab.host,
            type=job_type,
            payload=payload,
            sequence=index,
            status=Job.Status.SUCCEEDED if done else Job.Status.QUEUED,
            finished_at=lab.last_started_at + timedelta(seconds=2) if done else None,
        )
    values = {
        "host": lab.host.name,
        "lab": lab.name,
        "count": len(set(lab.nodes.values_list("image_reference", flat=True))),
        "nodes": ", ".join(lab.nodes.order_by("name").values_list("name", flat=True)),
    }
    log = "".join(
        f"{(lab.last_started_at + timedelta(seconds=delay)).astimezone(UTC):{LOG_TIME_FORMAT}}"
        f" {text.format(**values)}\n"
        for delay, text in START_LOG
    )
    Operation.objects.filter(pk=operation.pk).update(log=log, created_at=lab.last_started_at)
    return operation


#: ``options`` mark of the operations of ``seed_history``.
HISTORY_MARK = {"seed": "history"}


def seed_history(users: dict[str, User], labs: dict[str, Lab]) -> int:
    """Add ``data.LARGE_HISTORY_PER_LAB`` finished operations per lab, once (the mark in
    ``options`` says whether they exist). Return how many were created."""
    if Operation.objects.filter(options=HISTORY_MARK).exists():
        return 0
    end = _when(data.LARGE_HISTORY_END)
    owners = [users[name] for name in data.LARGE_OWNERS]
    rows = []
    index = 0
    for lab in sorted(labs.values(), key=lambda lab: lab.pk):
        for _ in range(data.LARGE_HISTORY_PER_LAB):
            started = end - timedelta(hours=2 * index, minutes=lab.pk % 60)
            failed = index % 9 == 8
            rows.append(
                Operation(
                    kind=data.LARGE_HISTORY_KINDS[index % len(data.LARGE_HISTORY_KINDS)],
                    host=lab.host,
                    lab=lab,
                    lab_name=lab.name,
                    host_name=lab.host.name,
                    user=owners[index % len(owners)],
                    status=Operation.Status.FAILED if failed else Operation.Status.SUCCEEDED,
                    started_at=started,
                    finished_at=started + timedelta(seconds=40),
                    summary="Generated failure for the performance budget" if failed else "",
                    options=HISTORY_MARK,
                )
            )
            index += 1
    created = Operation.objects.bulk_create(rows, batch_size=500)
    # created_at is set on insert: put each operation at its start.
    for operation in created:
        operation.created_at = operation.started_at
    Operation.objects.bulk_update(created, ["created_at"], batch_size=500)
    return len(created)


def seed_unmanaged_labs(hosts: dict[str, Host]) -> None:
    """Create the containerlab labs NetStudio did not deploy (``data.UNMANAGED_LABS``)."""
    for host_name, name, nodes, network, subnet, seen in data.UNMANAGED_LABS:
        UnmanagedLab.objects.update_or_create(
            host=_host(hosts, host_name),
            name=name,
            defaults={"nodes": nodes, "network": network, "subnet": subnet, "seen_at": _when(seen)},
        )


def seed_configs(users: dict[str, User], lab: Lab) -> None:
    """Give the routers and firewalls of ``lab`` their saved versions (``data.EVPN_CONFIGS``,
    shown on the lab page): latest extracted on demand, older ones alternately at stop and on
    demand, the one before the latest pinned. A node with versions already is left as it is."""
    nodes = lab.nodes.filter(name__in=data.EVPN_CONFIGS, configs__isnull=True).select_related(
        "template"
    )
    for node in nodes:
        if not node.template.keeps_configs:
            continue
        latest = data.EVPN_CONFIGS[node.name]
        text = data.CONFIG_TEXTS.get(node.template.kind, "# {node} v{version}\n")
        for version in range(1, latest + 1):
            content = text.format(node=node.name, version=version)
            back = latest - version
            origin = NodeConfig.Origin.STOP if version % 2 and back else NodeConfig.Origin.MANUAL
            config = NodeConfig.objects.create(
                node=node,
                version=version,
                content=content,
                sha256=hashlib.sha256(content.encode()).hexdigest(),
                origin=origin,
                comment=(data.EVPN_CONFIG_COMMENTS + [""] * latest)[back],
                pinned=back == 1,
                created_by=users["alice" if version % 3 else "bob"],
            )
            saved = _when(f"{20 - back} Oct 2026 {9 + version:02d}:40")
            NodeConfig.objects.filter(pk=config.pk).update(created_at=saved, updated_at=saved)


def _template_node(name: str, template: Template, x: float, y: float, **options) -> NodeSpec:
    """A node with the defaults of ``template`` (what the studio proposes)."""
    volumes = options.pop("volumes", None)
    if volumes is None:
        volumes = [(volume.name, volume.path) for volume in template.volumes.all()]
    return NodeSpec(
        id=f"new-{name}",
        name=name,
        template=template.slug,
        image_reference=template.default_image,
        cpu=template.cpu,
        memory_mb=template.memory_mb,
        x=float(x),
        y=float(y),
        volumes=tuple(
            VolumeSpec(id=f"new-{name}-{volume[0]}", name=volume[0], path=volume[1])
            for volume in volumes
        ),
        **options,
    )


def _evpn_topology(templates: dict[str, Template]) -> Topology:
    """The hand-drawn ``evpn-fabric`` topology, with the forwards deployed at its start."""
    forwards: dict[str, list[ForwardSpec]] = {}
    for index, (node, port, protocol, host_port, description, status) in enumerate(
        data.EVPN_FORWARDS
    ):
        if status == PortForward.Status.PENDING_ADD:
            continue  # added on the running lab, see _evpn_pending_forwards
        forwards.setdefault(node, []).append(
            ForwardSpec(f"new-fwd-{index}", port, protocol, host_port, description)
        )
    nodes = []
    for name, slug, _runtime, mgmt, x, y, options in data.EVPN_NODES:
        nodes.append(
            _template_node(
                name,
                templates[slug],
                x,
                y,
                label=options.get("label", ""),
                mgmt_on=not options.get("mgmt_off", False),
                mgmt_mode=Node.MgmtMode.FIXED if options.get("fixed") else Node.MgmtMode.AUTO,
                mgmt_ipv4=mgmt if options.get("fixed") else None,
                forwards=tuple(forwards.get(name, ())),
                volumes=[(volume[0], volume[1]) for volume in options.get("volumes", [])],
            )
        )
    links = tuple(
        LinkSpec(f"new-link-{index}", f"new-{a}", a_if, f"new-{b}", b_if)
        for index, (a, a_if, b, b_if) in enumerate(data.EVPN_LINKS)
    )
    return Topology(None, True, False, tuple(nodes), links, {})


def _generated_topology(spec: dict, templates: dict[str, Template]) -> Topology:
    """A topology from the node and link lists of ``spec``, interfaces numbered in order."""
    nodes = tuple(_template_node(name, templates[slug], x, y) for name, slug, x, y in spec["nodes"])
    template_of = {name: templates[slug] for name, slug, _x, _y in spec["nodes"]}
    used: dict[str, int] = {}

    def next_interface(node: str) -> str:
        """Return the next data interface of ``node``."""
        used[node] = used.get(node, 0) + 1
        return template_of[node].interface_name(used[node])

    links = tuple(
        LinkSpec(f"new-link-{index}", f"new-{a}", next_interface(a), f"new-{b}", next_interface(b))
        for index, (a, b) in enumerate(spec["links"])
    )
    return Topology(None, True, False, nodes, links, {})


def _allocate_addresses(lab: Lab, spec: dict) -> None:
    """Give the lab its management subnet and its nodes their addresses, as a start does.

    ``evpn-fabric`` keeps the fixed subnet and addresses of ``data.EVPN_NODES``.

    """
    if spec.get("mgmt_subnet"):
        lab.mgmt_subnet = spec["mgmt_subnet"]
    else:
        lab.mgmt_subnet = str(allocate_lab_subnet(lab.host))
    lab.save(update_fields=["mgmt_subnet", "updated_at"])
    demo = {name: mgmt for name, _slug, _runtime, mgmt, *_rest in data.EVPN_NODES}
    for node in lab.nodes.filter(mgmt_on=True).order_by("id"):
        if spec.get("mgmt_subnet") and demo.get(node.name):
            Node.objects.filter(pk=node.pk).update(mgmt_ipv4=demo[node.name])
        else:
            allocate_node_address(lab, node)


def _set_runtime(lab: Lab, spec: dict, is_evpn: bool) -> None:
    """Set the container states the daemon would report, and the volume sizes."""
    now = timezone.now()
    default = data.RUNTIME_STATES.get(lab.state, Node.RuntimeState.UNKNOWN)
    if is_evpn:
        states = {name: runtime for name, _slug, runtime, *_rest in data.EVPN_NODES}
    else:
        states = dict.fromkeys(spec.get("exited", []), Node.RuntimeState.EXITED)
    seen = now if lab.state != Lab.State.STOPPED else None
    for node in lab.nodes.all():
        Node.objects.filter(pk=node.pk).update(
            runtime_state=states.get(node.name, default), runtime_seen_at=seen
        )
    lab.port_forwards.update(deployed_at=lab.last_started_at)
    sizes = {
        (name, volume[0]): volume[2]
        for name, *_rest, options in data.EVPN_NODES
        for volume in options.get("volumes", [])
    }
    for volume in lab.volumes.select_related("node"):
        NodeVolume.objects.filter(pk=volume.pk).update(
            created_on_host_at=lab.last_started_at,
            size_bytes=sizes.get((volume.node.name, volume.name)) if is_evpn else None,
            size_seen_at=now if is_evpn else None,
        )


def _evpn_pending_forwards(lab: Lab, owner: User) -> None:
    """Save the forward changes made on the running lab: one removal, one addition."""
    removed = {
        (node, port, protocol)
        for node, port, protocol, _hp, _d, status in data.EVPN_FORWARDS
        if status == PortForward.Status.PENDING_REMOVE
    }
    added = [row for row in data.EVPN_FORWARDS if row[5] == PortForward.Status.PENDING_ADD]
    current = parse_payload(lab_payload(lab))
    nodes = []
    for node in current.nodes:
        forwards = [
            forward
            for forward in node.forwards
            if (node.name, forward.node_port, forward.protocol) not in removed
        ]
        forwards += [
            ForwardSpec(f"new-fwd-{index}", port, protocol, host_port, description)
            for index, (name, port, protocol, host_port, description, _s) in enumerate(added)
            if name == node.name
        ]
        nodes.append(_replace_forwards(node, forwards))
    topology = Topology(
        lab.topology_version,
        current.mgmt_outbound,
        current.update_images_at_start,
        tuple(nodes),
        current.links,
        current.layout,
    )
    save_topology(lab, topology, owner, expected_version=lab.topology_version)


def _replace_forwards(node: NodeSpec, forwards: list[ForwardSpec]) -> NodeSpec:
    """Return ``node`` with ``forwards``."""
    return replace(node, forwards=tuple(forwards))
