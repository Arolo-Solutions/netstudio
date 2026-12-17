"""Stack instances in the Export and the Import of a lab (issue #3).

Export: each member node carries three Docker labels, ``netstudio.stack`` (the stack slug),
``netstudio.instance`` (the instance name) and ``netstudio.member`` (its member name), and the
zip holds ``netstudio.json``: per instance, the copy of the stack definition the instance keeps
(``web``, ``secret_names``, ``definition_members``) and the values of its settings. The secrets
and the provisioning state are never written.

Import: the nodes with the same ``netstudio.instance`` form one instance again when its stack
is in the catalog and enabled and the members of the file are exactly the members of the
definition: the one of ``netstudio.json`` (the instance comes back as it was exported), else the
stack as it is today (a ``.clab.yml`` alone). Anything else leaves the nodes plain, with a
warning naming the instance and the reason. ``attach_instances`` writes the instances into the
import payload and returns the unsaved ``LabStack`` each new instance copies (``save_topology``
``copies``): the save gives it new secrets.
"""

import json
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from apps.catalog.models import Stack, Template
from apps.catalog.services.instance_settings import check_value
from apps.catalog.services.stack_definition import definition_data, dump_definition
from apps.labs.models import Lab, LabStack
from apps.labs.models.lab_stack import node_name
from apps.labs.services.clab_files import FileRefused

#: Docker labels of a member node in the Export.
STACK_LABEL = "netstudio.stack"
INSTANCE_LABEL = "netstudio.instance"
MEMBER_LABEL = "netstudio.member"
INSTANCE_LABELS = (STACK_LABEL, INSTANCE_LABEL, MEMBER_LABEL)
#: The file of the Export that holds the instances, next to the topology file.
MANIFEST_NAME = "netstudio.json"
MANIFEST_VERSION = 1
#: Largest ``netstudio.json`` read (a definition is at most 256 kB, files included).
MAX_MANIFEST_BYTES = 10 * 1024 * 1024


# Export.


def member_labels(node) -> dict[str, str]:
    """Return the three instance labels of a member ``node`` (empty for a plain node)."""
    if node.stack_id is None:
        return {}
    return {
        STACK_LABEL: node.stack.stack.slug,
        INSTANCE_LABEL: node.stack.name,
        MEMBER_LABEL: node.stack_member,
    }


def manifest(lab: Lab) -> dict | None:
    """Return the ``netstudio.json`` of ``lab``, or None when it has no instance.

    Never the secrets, the provisioning state nor the login of an instance.
    """
    instances = LabStack.objects.filter(lab=lab).select_related("stack").order_by("name")
    if not instances:
        return None
    return {
        "version": MANIFEST_VERSION,
        "instances": {
            instance.name: {
                "stack": instance.stack.slug,
                "web": instance.web,
                "secret_names": list(instance.secret_names),
                "definition_members": [dict(member) for member in instance.definition_members],
                "settings": dict(instance.provision_settings or {}),
            }
            for instance in instances
        },
    }


def manifest_text(lab: Lab) -> str | None:
    """Return ``manifest(lab)`` as the text of ``netstudio.json`` (None without instance)."""
    data = manifest(lab)
    return None if data is None else json.dumps(data, indent=2, sort_keys=True) + "\n"


# Import.


@dataclass
class _Definition:
    """What the members of an imported instance are checked against."""

    web: str
    secret_names: list[str]
    members: list[dict]
    settings: dict[str, str]

    @property
    def member_keys(self) -> list[str]:
        """The member names, in the order of the definition."""
        return [member["key"] for member in self.members]

    def member(self, key: str) -> dict | None:
        """Return the member ``key``, or None."""
        return next((member for member in self.members if member["key"] == key), None)


class InstanceRefused(Exception):
    """An instance of the file cannot be imported; the message says why."""


def read_manifest(files) -> tuple[dict, str]:
    """Return the instances of ``netstudio.json`` next to the topology (empty without one)
    and why the file was not read ("" when read or missing)."""
    if files is None or not files.has(MANIFEST_NAME):
        return {}, ""
    try:
        data = json.loads(files.read_file(MANIFEST_NAME, MAX_MANIFEST_BYTES).decode("utf-8"))
    except (FileRefused, UnicodeDecodeError, ValueError) as exc:
        return {}, f"{MANIFEST_NAME} cannot be read: {exc}"
    instances = data.get("instances") if isinstance(data, dict) else None
    if not isinstance(instances, dict):
        return {}, f"{MANIFEST_NAME} has no instances map."
    return instances, ""


def split_labels(labels: dict) -> tuple[dict, dict]:
    """Return the instance labels of a node and its other labels."""
    own = {key: labels[key] for key in INSTANCE_LABELS if key in labels}
    rest = {key: value for key, value in labels.items() if key not in INSTANCE_LABELS}
    return own, rest


def attach_instances(
    payload_nodes: list[dict],
    links: list[dict],
    labels: dict[str, dict],
    files,
    warn: Callable[[str, str], None],
    replacing: Lab | None = None,
    denied: Collection[int] = (),
) -> tuple[list[dict], dict[str, LabStack], list[str]]:
    """Group the member nodes of the file into instances (module docstring).

    ``labels`` holds the instance labels of each node, by name. The member nodes of an
    accepted instance get ``stack`` and ``stack_member`` (in place). Returns the payload
    ``stacks``, by the client id of each instance the unsaved ``LabStack`` it copies, and the
    members given the empty volumes of their definition (``_add_member_volumes``).
    ``replacing``: an instance of that lab with the same name and stack is that instance; its
    members are checked against its own definition. ``denied``: the templates the user cannot add:
    no new instance has one.
    """
    from apps.labs.services.topology.stacks import INSTANCE_NAME

    groups: dict[str, list[dict]] = {}
    nodes = {node["name"]: node for node in payload_nodes}
    for name, own in labels.items():
        if name in nodes and own:
            groups.setdefault(str(own.get(INSTANCE_LABEL) or ""), []).append(nodes[name])
    if not groups:
        return [], {}, []
    entries, manifest_problem = read_manifest(files)
    stored = {}
    if replacing is not None:
        stored = {
            (instance.name, instance.stack.slug): instance
            for instance in LabStack.objects.filter(lab=replacing).select_related("stack")
        }
    linked = {link.get(end) for link in links for end in ("a_node", "b_node")}
    stacks: list[dict] = []
    copies: dict[str, LabStack] = {}
    with_volumes: list[str] = []
    for number, (instance_name, members) in enumerate(sorted(groups.items()), start=1):
        member_names = ", ".join(sorted(node["name"] for node in members))
        try:
            if not instance_name:
                raise InstanceRefused(f"{member_names}: {INSTANCE_LABEL} is missing.")
            if not INSTANCE_NAME.match(instance_name):
                raise InstanceRefused("the name is not a valid instance name.")
            slugs = {str(labels[node["name"]].get(STACK_LABEL) or "") for node in members}
            if len(slugs) != 1 or not next(iter(slugs)):
                raise InstanceRefused(f"its members do not name one {STACK_LABEL}.")
            slug = slugs.pop()
            stack = Stack.objects.filter(slug=slug).first()
            if stack is None:
                raise InstanceRefused(f"no stack {slug} in the catalog.")
            if not stack.enabled:
                raise InstanceRefused(f"the stack {stack.name} is disabled.")
            old = stored.get((instance_name, slug))
            if old is not None:
                definition = _Definition(
                    old.web, list(old.secret_names), list(old.definition_members), {}
                )
            else:
                definition = _definition(stack, entries.get(instance_name), manifest_problem)
                _check_allowed(definition, denied)
            _check_members(instance_name, members, labels, definition, linked)
        except InstanceRefused as exc:
            warn(
                f"Stack instance {instance_name or '(no name)'} not imported",
                f"{exc} {member_names} are imported as plain nodes: their placeholders"
                " (${node:...}, ${secret:...}) will not be replaced.",
            )
            continue
        instance_id = f"new-stack-{number}"
        for node in members:
            node["stack"] = instance_id
            node["stack_member"] = str(labels[node["name"]][MEMBER_LABEL])
        stacks.append({"id": instance_id, "stack": slug, "name": instance_name})
        if old is None:
            copies[instance_id] = _new_instance(stack, instance_name, definition, warn)
            with_volumes += _add_member_volumes(members, definition, warn)
    return stacks, copies, with_volumes


def _definition(stack: Stack, entry: Any, problem: str) -> _Definition:
    """The definition of a new instance: its ``netstudio.json`` entry, else the stack today."""
    if entry is None:
        if problem:
            raise InstanceRefused(problem)
        return _Definition(stack.web, list(stack.secrets), list(stack.members), {})
    if not isinstance(entry, dict) or entry.get("stack") != stack.slug:
        raise InstanceRefused(f"its {MANIFEST_NAME} entry is not an instance of {stack.slug}.")
    from apps.catalog.services.stacks import check_definition

    try:
        text = dump_definition(
            definition_data(
                entry.get("web") or "",
                None,
                list(entry.get("secret_names") or []),
                list(entry.get("definition_members") or []),
            )
        )
    except AttributeError, KeyError, TypeError, ValueError:
        raise InstanceRefused(f"its definition in {MANIFEST_NAME} does not read.") from None
    checked = check_definition(text)
    if checked.definition is None:
        raise InstanceRefused(
            f"its definition in {MANIFEST_NAME} does not read: {checked.errors[0]}"
        )
    settings = entry.get("settings") or {}
    if not isinstance(settings, dict):
        raise InstanceRefused(f"its settings in {MANIFEST_NAME} are not a map.")
    return _Definition(
        checked.definition["web"],
        list(checked.definition["secrets"]),
        list(checked.definition["members"]),
        {str(key): value for key, value in settings.items()},
    )


def _check_allowed(definition: _Definition, denied: Collection[int]) -> None:
    """Refuse a definition with a template the user cannot add."""
    slugs = {member.get("template") for member in definition.members}
    refused = Template.objects.filter(pk__in=denied, slug__in=slugs).order_by("name").first()
    if refused is not None:
        raise InstanceRefused(f"you cannot use the template {refused.name}.")


def _check_members(
    instance: str, members: list[dict], labels: dict, definition: _Definition, linked: set
) -> None:
    """The members of the file are the members of the definition, named as it names them."""
    found: dict[str, str] = {}
    for node in members:
        key = str(labels[node["name"]].get(MEMBER_LABEL) or "")
        if definition.member(key) is None:
            raise InstanceRefused(f"{node['name']}: {key or '(none)'} is not a member.")
        if key in found:
            raise InstanceRefused(f"the member {key} is there twice.")
        found[key] = node["name"]
        expected = node_name(instance, key, definition.web)
        if node["name"] != expected:
            raise InstanceRefused(f"the member {key} must be named {expected}.")
        if node["id"] in linked:
            raise InstanceRefused(f"{node['name']} has a data link; a member has none.")
    missing = [key for key in definition.member_keys if key not in found]
    if missing:
        raise InstanceRefused(f"the members {', '.join(missing)} are missing.")


def _new_instance(
    stack: Stack, name: str, definition: _Definition, warn: Callable[[str, str], None]
) -> LabStack:
    """Return the unsaved instance a new instance copies (``write_stacks``): no secret, no
    provisioning state; the settings the stack declares, the others dropped with a warning."""
    declared = {item["name"] for item in stack.instance_settings or [] if "name" in item}
    settings = {}
    dropped = []
    for key, value in definition.settings.items():
        if key in declared and isinstance(value, str) and not check_value(value):
            settings[key] = value
        else:
            dropped.append(key)
    if dropped:
        warn(
            f"Settings of {name} not imported: {', '.join(sorted(dropped))}",
            f"The stack {stack.name} does not declare them, or their value is not valid.",
        )
    return LabStack(
        stack=stack,
        name=name,
        web=definition.web,
        secret_names=list(definition.secret_names),
        definition_members=[dict(member) for member in definition.members],
        provision_settings=settings,
    )


def _add_member_volumes(members: list[dict], definition: _Definition, warn: Callable) -> list[str]:
    """Give a member with no volume of the file the volumes of its definition, empty (the data
    of the volumes is not exported); return the names of those members."""
    names = []
    for node in members:
        spec = definition.member(node["stack_member"]) or {}
        volumes = spec.get("volumes") or []
        if node.get("volumes") or not volumes:
            continue
        node["volumes"] = [
            {"id": f"{node['id']}-stack-vol-{index}", "name": v["name"], "path": v["path"]}
            for index, v in enumerate(volumes, start=1)
        ]
        warn(
            f"volumes: {node['name']} starts with empty volumes",
            f"{', '.join(v['name'] for v in volumes)}, as its stack declares them: the data of"
            " the volumes is not exported.",
        )
        names.append(node["name"])
    return names
