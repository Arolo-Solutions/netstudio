"""Granular edits of the topology of a lab, once, for the REST API and the MCP tools: add or
remove a node, a link or a stack instance, change fields of a node.

``TopologyEdits(user)`` loads the stored payload (``TopologyCrud.get``, read access), checks
write access, changes the payload and saves it with ``TopologyCrud.save_stored`` at the version
it was read at, or at the ``expected_version`` the caller passed: a caller and a user in the
studio never overwrite each other silently, one of them gets ``conflict``. The save applies
the rules of the studio save (validation, stack instances, deployed lab read-only).

Each edit returns ``{changed, topology_version, ids, errors, warnings}``: ``changed`` says what
was done, ``ids`` maps the client ids of the new elements to their row ids.
"""

from collections.abc import Callable

from apps.catalog.models import Stack, Template
from apps.core.errors import BadRequest, Conflict, NotFound
from apps.labs.services.access import Access, lab_for
from apps.labs.services.studio import member_node, next_instance_name, next_node_name
from apps.labs.services.topology import interfaces
from apps.labs.services.topology.payload import new_node
from apps.labs.services.topology_crud import TopologyCrud

#: Fields of a node ``set_node`` changes, with the payload key they set.
NODE_FIELDS = {
    "name": "name",
    "image": "image_reference",
    "image_reference": "image_reference",
    "label": "label",
    "cpu": "cpu",
    "memory_mb": "memory_mb",
    "env": "env",
    "exec": "exec",
    "type": "type",
    "credentials": "credentials",
    "entrypoint": "entrypoint",
    "cmd": "cmd",
    "startup_delay": "startup_delay",
    "stages": "stages",
    "enforce_startup_config": "enforce_startup_config",
    "suppress_startup_config": "suppress_startup_config",
    "advanced": "advanced",
    "startup_choice": "startup_choice",
    "startup_version": "startup_version",
    "mgmt_on": "mgmt_on",
    "mgmt_mode": "mgmt_mode",
    "mgmt_ipv4": "mgmt_ipv4",
    "x": "x",
    "y": "y",
}
#: Spacing of the grid new nodes are placed on when no position is given.
GRID_STEP, GRID_COLUMNS = 160, 6


class _Edit:
    """The stored payload of a lab being changed by one edit."""

    def __init__(self, payload: dict) -> None:
        """Keep the payload and number the client ids of this edit."""
        self.payload = payload
        self.seq = 0

    def client_id(self) -> str:
        """Return a new client id (``new-api-<n>``) for an element of this edit."""
        self.seq += 1
        return f"new-api-{self.seq}"

    def node(self, ref) -> dict:
        """Return the node named or numbered ``ref`` (404 otherwise)."""
        text = str(ref).strip() if ref is not None else ""
        for node in self.payload["nodes"]:
            if node["name"] == text or str(node["id"]) == text:
                return node
        raise NotFound(f"No node {text or '(none)'} in this lab.")

    def links_of(self, node: dict) -> list[dict]:
        """Return the links of ``node``."""
        return [
            link for link in self.payload["links"] if node["id"] in (link["a_node"], link["b_node"])
        ]

    def used(self, node: dict) -> set[str]:
        """Return the interfaces of ``node`` that carry a link."""
        names = set()
        for link in self.links_of(node):
            if link["a_node"] == node["id"]:
                names.add(link["a_interface"])
            if link["b_node"] == node["id"]:
                names.add(link["b_interface"])
        return names


def _template(slug: str) -> Template:
    """Return the enabled template ``slug`` (the studio palette)."""
    template = (
        Template.objects.filter(slug=slug, enabled=True)
        .prefetch_related("services", "port_forwards", "env", "volumes")
        .first()
    )
    if template is None:
        raise NotFound(f"No enabled template {slug!r}: see list_templates.")
    return template


def _free_interface(edit: _Edit, node: dict, wanted: str | None) -> str:
    """Return ``wanted`` (checked free) or the first free interface of ``node``."""
    template = Template.objects.filter(slug=node["template"]).first()
    names = interfaces(template) if template is not None else []
    used = edit.used(node)
    if wanted:
        if wanted in used:
            raise Conflict(f"{node['name']} {wanted} already carries a link.", code="interface")
        return wanted
    for name in names:
        if name not in used:
            return name
    raise Conflict(f"Every interface of {node['name']} is already linked.", code="interface")


def _set_fields(node: dict, args: dict) -> list[str]:
    """Set the ``NODE_FIELDS`` of ``args`` on ``node``; return the keys set."""
    changed = []
    for key, value in args.items():
        target = NODE_FIELDS.get(key)
        if target is None or value is None and key not in ("mgmt_ipv4", "startup_version"):
            continue
        # A value of the wrong shape (cpu "abc", an env line without "=") is reported by the
        # validation on its field, as for the studio: the save refuses it (invalid).
        node[target] = value
        changed.append(target)
    return changed


def _matches(link: dict, node_id, interface: str | None) -> bool:
    """True when ``link`` uses ``interface`` on node ``node_id`` (any interface when None)."""
    if not interface:
        return True
    return (link["a_node"] == node_id and link["a_interface"] == interface) or (
        link["b_node"] == node_id and link["b_interface"] == interface
    )


class TopologyEdits:
    """The granular edits ``user`` may make on the topology of labs (write access)."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def apply(self, lab_id, change: Callable[[_Edit], str], expected=None) -> dict:
        """Apply ``change`` to the stored topology and save it (write access).

        ``expected`` is the ``topology_version`` the caller read; without it, the version the
        payload was loaded at, so an edit made meanwhile in the studio is a ``conflict``.
        """
        crud = TopologyCrud(self.user)
        payload = crud.get(lab_id)
        lab_for(self.user, lab_id, Access.WRITE)
        if expected is not None:
            if not isinstance(expected, int) or isinstance(expected, bool):
                raise BadRequest("expected_version must be an integer.")
            if expected != payload["expected_version"]:
                raise Conflict(
                    f"The topology was saved since version {expected} (now"
                    f" {payload['expected_version']}): read it again.",
                    code="conflict",
                    details={"topology_version": payload["expected_version"]},
                )
        work = _Edit(payload)
        done = change(work)
        return {"changed": done, **crud.save_stored(lab_id, payload)}

    def add_node(self, lab_id, args: dict) -> dict:
        """Add a node of template ``template`` with its defaults: image, resources,
        environment, proposed port forwards and app volumes; ``name`` defaults to ``r1``,
        ``fw1``, ``app1``..."""
        slug = args.get("template")
        if not isinstance(slug, str) or not slug:
            raise BadRequest("template is required: a template slug from list_templates.")
        template = _template(slug)

        def change(work: _Edit) -> str:
            """Append the node."""
            nodes = work.payload["nodes"]
            name = args.get("name") or next_node_name(
                template.category, (node["name"] for node in nodes)
            )
            count = len(nodes)
            defaults = new_node(template)
            node = {
                "id": work.client_id(),
                "name": name,
                **defaults,
                "image_reference": args.get("image") or template.default_image,
                "x": float(GRID_STEP * (count % GRID_COLUMNS)),
                "y": float(GRID_STEP * (count // GRID_COLUMNS)),
                "forwards": [{"id": work.client_id(), **rule} for rule in defaults["forwards"]],
                "volumes": [{"id": work.client_id(), **volume} for volume in defaults["volumes"]],
            }
            _set_fields(node, {key: value for key, value in args.items() if key != "name"})
            nodes.append(node)
            return f"node {name} ({template.slug}) added"

        return self.apply(lab_id, change, args.get("expected_version"))

    def remove_node(self, lab_id, args: dict) -> dict:
        """Remove a node (``node``: name or id) and its links (and its forwards and volumes)."""

        def change(work: _Edit) -> str:
            """Drop the node and every link of it."""
            node = work.node(args.get("node"))
            links = work.links_of(node)
            work.payload["nodes"] = [item for item in work.payload["nodes"] if item is not node]
            work.payload["links"] = [item for item in work.payload["links"] if item not in links]
            return f"node {node['name']} removed with {len(links)} link(s)"

        return self.apply(lab_id, change, args.get("expected_version"))

    def set_node(self, lab_id, args: dict) -> dict:
        """Change ``fields`` of a node (``NODE_FIELDS``: image, cpu, memory, env, exec, startup
        choice, management address, position...); the save validates them."""

        def change(work: _Edit) -> str:
            """Set the fields given."""
            node = work.node(args.get("node"))
            fields = args.get("fields")
            if not isinstance(fields, dict) or not fields:
                raise BadRequest(
                    f"fields must be an object with some of: {', '.join(NODE_FIELDS)}."
                )
            unknown = sorted(set(fields) - set(NODE_FIELDS))
            if unknown:
                raise BadRequest(f"Unknown node fields: {', '.join(unknown)}.")
            changed = _set_fields(node, fields)
            return f"node {node['name']}: {', '.join(changed) or 'nothing'} changed"

        return self.apply(lab_id, change, args.get("expected_version"))

    def add_link(self, lab_id, args: dict) -> dict:
        """Link two nodes; each interface defaults to the first free one of its node."""

        def change(work: _Edit) -> str:
            """Append the link."""
            a, b = work.node(args.get("a_node")), work.node(args.get("b_node"))
            if a is b:
                raise BadRequest("A link joins two different nodes.")
            a_interface = _free_interface(work, a, args.get("a_interface"))
            b_interface = _free_interface(work, b, args.get("b_interface"))
            work.payload["links"].append(
                {
                    "id": work.client_id(),
                    "a_node": a["id"],
                    "a_interface": a_interface,
                    "b_node": b["id"],
                    "b_interface": b_interface,
                    "label": args.get("label") or "",
                    "mtu": args.get("mtu"),
                }
            )
            return f"link {a['name']}:{a_interface} - {b['name']}:{b_interface} added"

        return self.apply(lab_id, change, args.get("expected_version"))

    def remove_link(self, lab_id, args: dict) -> dict:
        """Remove a link, given by ``link`` (its id) or by its two nodes (and interfaces)."""

        def change(work: _Edit) -> str:
            """Drop the matching link; refuse when several match."""
            links = work.payload["links"]
            if args.get("link") is not None:
                found = [link for link in links if str(link["id"]) == str(args["link"])]
            else:
                a, b = work.node(args.get("a_node")), work.node(args.get("b_node"))
                found = [
                    link
                    for link in links
                    if {link["a_node"], link["b_node"]} == {a["id"], b["id"]}
                    and _matches(link, a["id"], args.get("a_interface"))
                    and _matches(link, b["id"], args.get("b_interface"))
                ]
            if not found:
                raise NotFound("No such link in this lab.")
            if len(found) > 1:
                raise BadRequest("Several links match: give the link id or the interfaces.")
            link = found[0]
            work.payload["links"] = [item for item in links if item is not link]
            return f"link {link['id']} removed"

        return self.apply(lab_id, change, args.get("expected_version"))

    def add_instance(self, lab_id, args: dict) -> dict:
        """Drop an instance of the enabled stack ``stack`` (slug or id) under ``name`` (by
        default the first free ``<instance name><n>``, as the studio names it), its members
        built as the studio builds them (``studio.member_node``): the web member takes the
        name, the others ``<name>-<member>``; the save gives them their ``stages`` from
        ``wait_for`` and the instance its snapshot and secrets."""
        ref = str(args.get("stack") or "").strip()
        stack = Stack.objects.filter(enabled=True, slug=ref).first()
        if stack is None and ref.isdigit():
            stack = Stack.objects.filter(enabled=True, pk=int(ref)).first()
        if stack is None:
            raise NotFound(f"No enabled stack {ref or '(none)'}: see list_stacks.")
        slugs = {member["template"] for member in stack.members}
        templates = {t.slug: t for t in Template.objects.filter(slug__in=slugs)}

        def change(work: _Edit) -> str:
            """Append the instance and its member nodes."""
            name = str(args.get("name") or "").strip() or _free_instance_name(work, stack)
            instance_id = work.client_id()
            work.payload.setdefault("stacks", []).append(
                {"id": instance_id, "stack": stack.slug, "name": name}
            )
            count = len(work.payload["nodes"])
            for index, member in enumerate(stack.members):
                work.payload["nodes"].append(
                    _member(work, stack, member, templates, name, instance_id, count + index)
                )
            return f"stack instance {name} ({stack.slug}) added with {len(stack.members)} member(s)"

        return self.apply(lab_id, change, args.get("expected_version"))

    def remove_instance(self, lab_id, args: dict) -> dict:
        """Remove a stack instance (``instance``: name or id) with its members, their links,
        forwards and volumes, as the studio does."""

        def change(work: _Edit) -> str:
            """Drop the instance, its member nodes and every link of them."""
            text = str(args.get("instance") or "").strip()
            stacks = work.payload.get("stacks") or []
            found = [s for s in stacks if s["name"] == text or str(s["id"]) == text]
            if not found:
                raise NotFound(f"No stack instance {text or '(none)'} in this lab.")
            instance = found[0]
            members = [
                n for n in work.payload["nodes"] if str(n.get("stack")) == str(instance["id"])
            ]
            ids = {n["id"] for n in members}
            links = [
                link
                for link in work.payload["links"]
                if link["a_node"] in ids or link["b_node"] in ids
            ]
            work.payload["nodes"] = [n for n in work.payload["nodes"] if n["id"] not in ids]
            work.payload["links"] = [link for link in work.payload["links"] if link not in links]
            work.payload["stacks"] = [s for s in stacks if s is not instance]
            return (
                f"stack instance {instance['name']} removed with {len(members)} member(s) and"
                f" {len(links)} link(s)"
            )

        return self.apply(lab_id, change, args.get("expected_version"))


def _member(work: _Edit, stack, member: dict, templates: dict, name, instance_id, position):
    """Return the payload node of ``member`` of a new instance ``name`` of ``stack``."""
    template = templates.get(member["template"])
    fields = member_node(member, template)
    base = new_node(template) if template is not None else {}
    return {
        **base,
        **{k: v for k, v in fields.items() if k not in ("wait_for", "files")},
        "id": work.client_id(),
        "name": name if member["key"] == stack.web else f"{name}-{member['key']}",
        "x": float(GRID_STEP * (position % GRID_COLUMNS)),
        "y": float(GRID_STEP * (position // GRID_COLUMNS)),
        "forwards": [
            {
                "id": work.client_id(),
                "node_port": f["port"],
                "protocol": f["protocol"],
                "host_port": None,
                "description": f["description"],
            }
            for f in fields["forwards"]
        ],
        "volumes": [
            {"id": work.client_id(), "name": v["name"], "path": v["path"]}
            for v in fields["volumes"]
        ],
        "files": [
            {"id": work.client_id(), **f, "encoding": "text", "read_only": True}
            for f in fields["files"]
        ],
        "stack": instance_id,
        "stack_member": member["key"],
    }


def _free_instance_name(work: _Edit, stack) -> str:
    """The first free instance name of ``stack`` in the payload being edited."""
    return next_instance_name(
        stack,
        (node["name"] for node in work.payload["nodes"]),
        (item["name"] for item in work.payload.get("stacks") or []),
    )
