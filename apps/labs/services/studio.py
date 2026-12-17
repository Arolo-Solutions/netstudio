"""Data of the cabling studio page: the palette and the studio configuration.

The studio JavaScript (``static/js/studio/``) gets three JSON documents embedded in the page:
the lab topology in the payload format (``topology.lab_payload``), the templates it can
add or already uses (``palette_templates``) and its configuration (``studio_config``): the
host, the management network, the "Boots with" choices of each node and the validation of
the stored topology with its summary, which the inspector shows on the elements. It
never decides validity on its own: the server validates on save and on demand. It derives no
list either: the templates carry their image choices, interfaces and the node a drop creates.
"""

import ipaddress

from django.db.models import Prefetch, Q
from django.templatetags.static import static
from django.urls import reverse

from apps.catalog.models import Stack, Template, TemplateImage, TemplateVolume
from apps.catalog.services.templates import node_icon_choices
from apps.core.allowed import denied_templates
from apps.core.templatetags.ui import local_date
from apps.labs.models import Lab, Node, NodeConfig
from apps.labs.models.node_file import MAX_NODE_FILE_BYTES
from apps.labs.services.access import is_administrator
from apps.labs.services.netmap import default_type, default_vendor
from apps.labs.services.node_options import MAX_LICENSE_BYTES
from apps.labs.services.topology import interfaces, lab_payload, parse_payload, validate
from apps.labs.services.topology.images import image_choices, library_references
from apps.labs.services.topology.payload import new_node
from apps.labs.services.topology.summary import can_start, summary

#: Palette groups in display order: category, title, icon of the sprite.
PALETTE_GROUPS = (
    (Template.Category.ROUTER, "Routers", "swap"),
    (Template.Category.FIREWALL, "Firewalls", "shield"),
    (Template.Category.APP, "Apps", "server"),
)

#: Prefix of the generated node names per category (``r1``, ``fw1``, ``app1``).
NAME_PREFIX = {
    Template.Category.ROUTER: "r",
    Template.Category.FIREWALL: "fw",
    Template.Category.APP: "app",
}


def next_node_name(category: str, taken) -> str:
    """Return the first generated name of ``category`` no node holds: ``r1``, ``r2``...,
    ``fw1``, ``app1`` (``n1`` for another category). The studio's ``nextName`` does the same
    in the browser, where the topology is edited before it is saved."""
    prefix = NAME_PREFIX.get(category, "n")
    taken = set(taken)
    number = 1
    while f"{prefix}{number}" in taken:
        number += 1
    return f"{prefix}{number}"


def next_instance_name(stack, taken, instances) -> str:
    """Return the first ``<instance name><n>`` of ``stack`` that no instance of ``instances``
    holds and none of whose member names a node of ``taken`` holds (the web member takes the
    instance name, the others ``<instance>-<member>``). The studio's ``nextInstanceName``
    does the same in the browser."""
    taken, instances = set(taken), set(instances)
    number = 1
    while True:
        name = f"{stack.instance_name}{number}"
        members = {name if m["key"] == stack.web else f"{name}-{m['key']}" for m in stack.members}
        if name not in instances and not members & taken:
            return name
        number += 1


def palette_templates(lab: Lab, user=None) -> list[dict]:
    """Return the enabled templates and those the nodes of ``lab`` use, for the studio.

    A disabled template stays out of the palette (``enabled`` false) but the studio still needs
    its interfaces and drawing for the nodes that use it. One ``user`` cannot add
    is given only when a node uses it.
    """
    denied = denied_templates(user)
    used = set(lab.nodes.values_list("template_id", flat=True))
    # The templates of the members of the stacks the palette offers.
    members = {member["template"] for stack in Stack.objects.enabled() for member in stack.members}
    templates = (
        Template.objects.filter(Q(enabled=True) | Q(pk__in=used) | Q(slug__in=members))
        .prefetch_related(
            "services",
            "port_forwards",
            Prefetch("images", queryset=TemplateImage.objects.order_by("reference")),
            "env",
            Prefetch("volumes", queryset=TemplateVolume.objects.order_by("id")),
        )
        .order_by("name")
    )
    library = library_references()
    rows = []
    for template in templates:
        if template.pk in denied and template.pk not in used:
            continue
        row = template_data(template, library)
        row["enabled"] = row["enabled"] and template.pk not in denied
        rows.append(row)
    return rows


def palette_stacks(lab: Lab, user=None) -> list[dict]:
    """Return the enabled stacks and those ``lab`` has instances of, for the studio.

    Each member comes with the node a drop creates (``member_node``): the studio names it after
    the instance and copies it as it is. A disabled stack stays out of the palette
    (``enabled`` false) but its instances still need its name and logo. One with a member ``user``
    cannot add is given only when the lab has an instance of it.
    """
    denied = denied_templates(user)
    used = set(lab.stacks.values_list("stack_id", flat=True))
    stacks = Stack.objects.filter(Q(enabled=True) | Q(pk__in=used)).arolo_first()
    templates = {
        template.slug: template
        for template in Template.objects.filter(
            slug__in={member["template"] for stack in stacks for member in stack.members}
        )
    }
    rows = []
    for stack in stacks:
        members = (templates.get(member["template"]) for member in stack.members)
        refused = any(template and template.pk in denied for template in members)
        if refused and stack.pk not in used:
            continue
        row = stack_data(stack, templates)
        row["enabled"] = row["enabled"] and not refused
        rows.append(row)
    return rows


#: How the last provisioning of an instance went, in the panel of the lab.
PROVISIONED_WORDS = {
    "done": "provisioned",
    "partial": "not complete",
    "none": "not provisioned yet",
}


def studio_packs(lab: Lab, can_write: bool, instance: str = "", stack: str = "") -> dict:
    """Return the context of the packs panel of the studio (``lab/partials/studio_packs.html``).

    Packs are saved at once, for the whole lab: they are not part of the topology the studio
    edits, so the server draws them. Without ``instance`` nor ``stack``: the panel of the lab,
    each pack in order with the instances it reaches, its version, the packs it could add,
    Apply the packs and how the last provisioning of each instance went. With ``instance`` (the
    id of a saved instance): the packs of the lab with a section for its stack, ticked when it
    receives it. With ``stack`` (the slug of an instance not saved yet): the same list, read
    only, until the topology is saved. An instance gone meanwhile reads as no instance.
    """
    from apps.catalog.models import Pack
    from apps.catalog.services.packs import current_version
    from apps.labs.services.lab_packs import version_rows
    from apps.operations.services.provision import PROVISIONABLE, provisioned

    rows = version_rows(lab)
    for row in rows:
        # The instances that have a section of the pack: each receives it or is left out.
        row["reach"] = [cell for cell in row["cells"] if cell["section"]]
    chosen = {row["pack"].pk for row in rows}
    selected = None
    if instance:
        selected = lab.stacks.select_related("stack").filter(pk=_int(instance)).first()
        stack_row = selected.stack if selected else None
    else:
        stack_row = Stack.objects.filter(slug=stack).first() if stack else None
    addable = []
    for pack in Pack.objects.exclude(pk__in=chosen).prefetch_related("for_stacks").order_by("name"):
        if stack_row is not None:
            version = current_version(pack)
            slugs = (
                set(version.all_sections)
                if version is not None
                else {item.slug for item in pack.for_stacks.all()}
            )
            if stack_row.slug not in slugs:
                continue
        addable.append(pack)
    context = {
        "lab": lab,
        "can_write": can_write,
        "rows": rows,
        "addable": addable,
        "tab_url": reverse("labs:detail", args=[lab.pk]) + "?tab=packs",
    }
    if stack_row is None and not (instance or stack):
        instances = []
        for item in lab.stacks.select_related("stack").order_by("name"):
            state = provisioned(item)
            status = "done" if state["done"] else "partial" if state["run"] else "none"
            instances.append(
                {"instance": item, "status": status, "word": PROVISIONED_WORDS[status]}
            )
        context |= {
            "mode": "lab",
            "instances": instances,
            "can_apply": can_write and lab.state in PROVISIONABLE and bool(rows),
        }
        return context
    received = []
    for row in rows:
        version = row["version"]
        if selected is not None:
            cell = next(c for c in row["cells"] if c["instance"].pk == selected.pk)
            if cell["section"]:
                received.append({"row": row, "on": cell["on"], "steps": cell["steps"]})
        elif stack_row is not None and version is not None and version.has_section(stack_row):
            received.append({"row": row, "on": True, "steps": len(version.steps_for(stack_row))})
    context |= {
        "mode": "instance",
        "instance": selected,
        "stack": stack_row,
        "received": received,
        # An instance not saved yet has no row to tick or leave out.
        "saved": selected is not None,
    }
    return context


def _int(value: str) -> int | None:
    """``value`` as a whole number, None when it is not one."""
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def stack_data(stack: Stack, templates: dict[str, Template]) -> dict:
    """Return one stack for the studio: identity, logo, login and the node of each member."""
    return {
        "slug": stack.slug,
        "name": stack.name,
        "description": stack.description,
        "vendor": stack.vendor,
        "logo": stack.logo,
        "logo_url": static(stack.logo_static),
        "enabled": stack.enabled,
        "instance_name": stack.instance_name,
        "web": stack.web,
        "login": stack.login_hint,
        "members": [
            {
                "key": member["key"],
                # How the member is drawn: its icon (or its template's) and, for the web
                # member, the vendor of the stack (netmap.default_type, default_vendor).
                "netmap_type": default_type(
                    templates.get(member["template"]), stack, member["key"]
                ),
                "vendor": default_vendor(templates.get(member["template"]), stack, member["key"]),
                "node": member_node(member, templates.get(member["template"])),
            }
            for member in stack.members
        ],
    }


def member_node(member: dict, template: Template | None) -> dict:
    """Return the node fields of a stack member, in the payload format.

    The image, CPU and memory are the template defaults unless the member sets them; the
    placeholders stay in the values (resolved at start). ``wait_for`` lists the members
    this one waits for: the studio turns it into ``stages`` once the names are known.
    """
    return {
        "template": member["template"],
        "image_reference": member["image"] or (template.default_image if template else ""),
        "cpu": float(member["cpu"]) if member["cpu"] else float(template.cpu if template else 1),
        "memory_mb": member["memory_mb"] or (template.memory_mb if template else 512),
        "env": dict(member["env"]),
        "exec": list(member["exec"]),
        "entrypoint": member["entrypoint"],
        "cmd": member["cmd"],
        "advanced": dict(member["advanced"]),
        "mgmt_on": member["mgmt"],
        "wait_for": list(member["wait_for"]),
        "forwards": [dict(forward) for forward in member["forwards"]],
        "volumes": [dict(volume) for volume in member["volumes"]],
        "files": [
            {"name": item["name"], "path": item["path"], "content": item["content"]}
            for item in member["files"]
        ],
    }


def palette_groups(templates: list[dict], with_stacks: bool = False) -> list[dict]:
    """Group the enabled ``templates`` by category, in palette order; empty groups are left out.

    With ``with_stacks`` a group of category ``stack`` (the stacks, drawn by the template) comes
    before the apps: the tools of a lab are looked for before a lone Linux host.
    """
    groups = []
    for category, title, icon in PALETTE_GROUPS:
        items = [t for t in templates if t["enabled"] and t["category"] == category]
        if items:
            groups.append({"category": category, "title": title, "icon": icon, "items": items})
    if with_stacks:
        at = next((i for i, g in enumerate(groups) if g["category"] == "app"), len(groups))
        groups.insert(at, {"category": "stack", "title": "Stacks", "items": []})
    return groups


def studio_config(lab: Lab, can_write: bool, user=None) -> dict:
    """Return what the studio script needs besides the topology and the templates.

    ``locked`` is true when the topology cannot change: the lab is deployed or the
    user has read access only. ``forwards_editable``: a user with write access can still add
    and remove the port forwards of a deployed lab, saved as pending.
    """
    host = lab.host
    # An administrator can pull a missing image from the declared registries.
    can_pull = is_administrator(user) if user is not None else False
    return {
        "lab": {"id": lab.pk, "name": lab.name, "state": lab.state},
        "locked": not (can_write and lab.is_editable),
        "can_write": can_write,
        "can_pull": can_pull,
        "forwards_editable": can_write,
        "host": {
            "name": host.name,
            "address": host.shown_address,
            "port_range": host.port_range,
        },
        "mgmt": management(lab),
        # "Boots with" of each stored node, keyed by node id (a new node takes its template's).
        "startup": stored_startup_options(lab),
        "validation": stored_validation(lab, can_write, user),
        "name_prefix": dict(NAME_PREFIX),
        # Largest file the browser reads for a node file or a license: a bigger one is not
        # read at all (the validation reports the size of what is sent).
        "max_file_bytes": MAX_NODE_FILE_BYTES,
        "max_license_bytes": MAX_LICENSE_BYTES,
        # Icons a node can take instead of its template's (inspector "Icon").
        "icons": node_icon_choices(),
        "urls": {
            "save": reverse("labs:topology", args=[lab.pk]),
            "validate": reverse("labs:validate", args=[lab.pk]),
            "pull_reference": reverse("images:pull_reference"),
            # Where a pull stands: the studio replaces the 0 with the id the pull answered.
            "pull_status": reverse("images:pull_status", args=[0]),
            "preview": reverse("labs:clab-preview", args=[lab.pk]),
            "clab": reverse("labs:clab-yaml", args=[lab.pk]),
            "start": reverse("labs:start", args=[lab.pk]),
            "state": reverse("labs:map-state", args=[lab.pk]),
            "lab": reverse("labs:detail", args=[lab.pk]),
            "packs": reverse("labs:studio-packs", args=[lab.pk]),
            # Where an administrator uploads or pulls the image a template lacks.
            "images": reverse("images:list") if can_pull else "",
        },
    }


def stored_validation(lab: Lab, can_write: bool, user=None) -> dict:
    """Return the validation of the stored topology with its ``summary``: the studio
    shows it until its first validation of the topology as edited answers."""
    topology = parse_payload(lab_payload(lab))
    result = validate(lab, topology, user)
    startable = can_start(lab, can_write)
    answer = summary(lab, topology, result, startable=startable, images=True)
    return {**result.as_dict(), "summary": answer}


def management(lab: Lab) -> dict:
    """Return the management subnet and gateway of ``lab``, None before allocation.

    The subnet is allocated at the first start; the gateway is its first address.
    """
    try:
        network = ipaddress.IPv4Network(lab.mgmt_subnet) if lab.mgmt_subnet else None
    except ValueError:
        network = None
    return {
        "subnet": str(network) if network else None,
        "gateway": (lab.mgmt_gateway or None) if network else None,
        "external": lab.mgmt_external.docker_network if lab.is_external_mgmt else None,
        "pool": lab.host.mgmt_pool,
        "prefix_len": lab.host.mgmt_prefix_len,
    }


def node_configs(lab: Lab) -> dict[str, list[dict]]:
    """Return the saved configuration versions of each node of ``lab``, newest first.

    Keyed by node id (a string, as JSON keys are); the studio offers them in "Boots with".
    """
    out: dict[str, list[dict]] = {}
    rows = NodeConfig.objects.filter(node__lab=lab).order_by("node_id", "-version")
    for config in rows.only("pk", "node_id", "version", "comment", "created_at"):
        out.setdefault(str(config.node_id), []).append(
            {
                "id": config.pk,
                "version": config.version,
                "date": local_date(config.created_at),
                "comment": config.comment,
            }
        )
    return out


def startup_options(template: Template | None, configs: list[dict]) -> dict:
    """Return the "Boots with" choices of a node of ``template`` with saved ``configs``:
    ``{options: [{value, label}], help, fixed}``.

    The latest saved version, each version, then the template default. Apps keep no saved
    configuration: they always boot with their default, the only choice (``fixed``),
    worded as the Nodes tab. A router or firewall whose kind does not extract (Cisco XRd)
    chooses like any other: its versions come from an upload, an Import or Git. Labels stay
    short: the select shows them whole at the inspector width.
    """
    if template is not None and not template.keeps_configs:
        return {
            "options": [{"value": Node.StartupChoice.LATEST.value, "label": "Template default"}],
            "help": "Apps keep no saved configuration.",
            "fixed": True,
        }
    latest = f"Latest saved version (v{configs[0]['version']})" if configs else None
    options = [{"value": "latest", "label": latest or "Latest saved version"}]
    for config in configs:
        comment = f": {config['comment']}" if config["comment"] else ""
        options.append(
            {
                "value": f"version:{config['id']}",
                "label": f"v{config['version']}, saved {config['date']}{comment}",
            }
        )
    options.append({"value": "template", "label": "Template default"})
    help_text = (
        None
        if configs
        else "No configuration saved yet: the latest saved version is the template default."
    )
    return {"options": options, "help": help_text, "fixed": False}


def stored_startup_options(lab: Lab) -> dict[str, dict]:
    """Return the "Boots with" choices of each node of ``lab``, keyed by node id."""
    configs = node_configs(lab)
    return {
        str(node.pk): startup_options(node.template, configs.get(str(node.pk), []))
        for node in lab.nodes.select_related("template")
    }


def template_data(template: Template, library: list[str] | None = None) -> dict:
    """Return one template with what a new node takes from it, ready to use.

    ``library``: the references of the library (``library_references``, read when None).
    """
    if library is None:
        library = library_references()
    return {
        "slug": template.slug,
        "name": template.name,
        "category": template.category,
        "vendor": template.vendor,
        "kind": template.kind,
        # The NetMap icon: ``tpl-<slug>`` for a custom icon (registered by template-icons.js).
        "netmap_type": template.map_icon,
        "icon_url": template.icon_url,
        # The images a new node can take (topology.images.image_choices).
        "image_choices": image_choices(None, template, library),
        # False for a template shipped without an image (licensed routers): the palette says so.
        "has_image": bool(template.default_image),
        "config_extraction": template.config_extraction,
        # Saved configurations and "Boots with": every router and firewall, extraction or not.
        "keeps_configs": template.keeps_configs,
        # "Boots with" of a new node, which has no saved configuration yet.
        "startup": startup_options(template, []),
        # The data interfaces, from if_start (XRd Gi0-0-0-0).
        "interfaces": interfaces(template),
        # Routers and firewalls are always on the management network; an app chooses.
        "mgmt_always": not template.is_app,
        "enabled": template.enabled,
        # Defaults a node override replaces: shown as placeholders.
        "type": template.clab_type,
        "login": template.login_hint,
        "credentials_username": template.credentials_username,
        "has_license": template.has_license,
        # The node a drop creates, ids, name and position apart (topology.payload.new_node).
        "new_node": new_node(template),
        # The management services: a node ticks one by forwarding its port.
        "services": [
            {
                "service": item.service,
                "label": item.get_service_display(),
                "port": item.port,
                "protocol": item.protocol,
                "default_on": item.default_on,
            }
            for item in template.services.all()
        ],
    }
