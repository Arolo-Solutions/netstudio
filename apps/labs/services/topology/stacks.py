"""Stack instances in a topology save.

``stack_issues`` lists what a payload cannot do with stack instances; every one is blocking
(the save refuses it, writes nothing), because each breaks the tie between an instance and
its members:

- an instance names a stack, a new one dropped from the palette an enabled stack; its
  name is a valid node name part, unique in the lab; a stored instance keeps its stack and can
  be renamed (its members take the new name with it);
- each member node belongs to an instance of the payload, under a member name of the
  instance, once, with the name the instance gives it (``collector1-db``, the instance name
  for the web member): a member is never renamed alone;
- an instance has all its members: a member is never deleted alone (the instance is);
- a stored node never changes instance, a plain node never becomes a member;
- a member has no data link (the management network only);
- the container name of a member, ``clab-<lab>-<node>``, is what ``${node:<member>}`` resolves
  to: one DNS label, at most 63 characters.

The rules of an instance follow the **snapshot** of its stack taken when it was created
(``LabStack.take_snapshot``): editing a stack changes the instances dropped
afterwards only. A new instance takes the stack as it is now, or, for a copy of a lab
(``copies``), the snapshot of the instance it copies, whose stack may be disabled since.

``write_stacks`` then deletes the instances left out (their members go with them), creates the
new ones with their snapshot and secrets (the packs belong to the lab: the Duplicate
copies them), and returns
the row id of each instance id and the instances created; ``member_stages`` gives the
``stages`` of a member of a new instance from its ``wait_for`` (the server is the source
of truth, whatever the payload says).
"""

import re
from collections import Counter
from dataclasses import dataclass

from apps.catalog.models import Stack
from apps.labs.models import Lab, LabStack
from apps.labs.models.lab_stack import node_name
from apps.labs.services.stack_render import container_name
from apps.labs.services.topology.payload import ElementId, Topology, is_client_id, target

#: An instance name: lower case, it starts the member node names.
INSTANCE_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,28}[a-z0-9])?\Z")
#: Longest DNS label: the container name ``${node:<member>}`` resolves to (RFC 1035).
MAX_DNS_LABEL = 63

#: An issue: (target, field, code, message).
StackIssue = tuple[str, str | None, str, str]


@dataclass(frozen=True)
class Rules:
    """What an instance is checked against: its snapshot, or the stack for a new drop."""

    stack: Stack
    web: str
    secret_names: tuple[str, ...]
    members: tuple[dict, ...]

    @classmethod
    def of_stack(cls, stack: Stack) -> Rules:
        """The rules of a new drop: the stack definition as it is now."""
        return cls(stack, stack.web, tuple(stack.secrets), tuple(stack.members))

    @classmethod
    def of_instance(cls, instance: LabStack) -> Rules:
        """The rules of a stored instance (or of the instance a copy is made from)."""
        return cls(
            instance.stack,
            instance.web,
            tuple(instance.secret_names),
            tuple(instance.definition_members),
        )

    @property
    def member_keys(self) -> list[str]:
        """The member names, in the order of the definition."""
        return [member["key"] for member in self.members]

    def member(self, key: str) -> dict | None:
        """Return the member ``key``, or None."""
        return next((member for member in self.members if member["key"] == key), None)


def stack_issues(
    lab: Lab,
    topology: Topology,
    stored_node_stacks: dict[int, int | None],
    copies: dict[ElementId, LabStack] | None = None,
) -> list[StackIssue]:
    """Return the blocking issues of the stack instances of ``topology`` (module docstring).

    ``stored_node_stacks`` maps each stored node id of ``lab`` to its instance id (or None);
    ``copies`` maps the client id of a new instance to the instance it copies (Duplicate).
    """
    copies = copies or {}
    issues: list[StackIssue] = []
    stored = {
        instance.pk: instance
        for instance in LabStack.objects.filter(lab=lab).select_related("stack")
    }
    stacks_by_slug = {
        stack.slug: stack
        for stack in Stack.objects.filter(slug__in={spec.stack for spec in topology.stacks})
    }
    names = Counter(spec.name for spec in topology.stacks)
    instances: dict[ElementId, tuple] = {}
    for spec in topology.stacks:
        where = target("stack", spec.id)
        stack = stacks_by_slug.get(spec.stack)
        old = None if is_client_id(spec.id) else stored.get(spec.id)
        if not is_client_id(spec.id) and old is None:
            issues.append((where, None, "unknown_stack", "This stack instance is not in the lab."))
            continue
        if stack is None:
            issues.append((where, "stack", "unknown_stack", f"No stack {spec.stack!r}."))
            continue
        source = copies.get(spec.id) if old is None else None
        if old is None and source is None and not stack.enabled:
            # A disabled stack leaves the palette: no new drop (a copy of a lab keeps it).
            issues.append((where, "stack", "stack_disabled", f"Stack {stack.name} is disabled."))
        if old is not None and old.stack_id != stack.pk:
            issues.append(
                (where, "stack", "stack_changed", f"Instance {old.name} keeps its stack.")
            )
        if not INSTANCE_NAME.match(spec.name):
            issues.append(
                (
                    where,
                    "name",
                    "invalid_name",
                    "Instance name: lower case letters, digits and -, at most 30.",
                )
            )
        if names[spec.name] > 1:
            issues.append(
                (where, "name", "duplicate_name", f"Another instance is named {spec.name}.")
            )
        if old is not None:
            rules = Rules.of_instance(old)
        elif source is not None:
            rules = Rules.of_instance(source)
        else:
            rules = Rules.of_stack(stack)
        instances[spec.id] = (spec, rules)
    issues += _member_issues(lab, topology, instances, stored_node_stacks)
    issues += _link_issues(topology)
    return issues


def _member_issues(lab: Lab, topology: Topology, instances: dict, stored_node_stacks: dict):
    """Each member in a known instance, under its member name and its name, all present."""
    issues = []
    for node in topology.nodes:
        where = target("node", node.id)
        stored = not is_client_id(node.id) and node.id in stored_node_stacks
        if stored and stored_node_stacks[node.id] != node.stack:
            issues.append(
                (
                    where,
                    None,
                    "stack_changed",
                    f"{node.name} cannot join or leave a stack instance.",
                )
            )
            continue
        if node.stack is None:
            continue
        if node.stack not in instances:
            issues.append(
                (where, None, "unknown_stack", f"{node.name}: its stack instance is not saved.")
            )
            continue
        spec, rules = instances[node.stack]
        if rules.member(node.stack_member) is None:
            issues.append(
                (
                    where,
                    None,
                    "unknown_member",
                    f"{node.name}: {node.stack_member or '(none)'} is not a member of {spec.name}.",
                )
            )
            continue
        expected = node_name(spec.name, node.stack_member, rules.web)
        if node.name != expected:
            issues.append(
                (
                    where,
                    "name",
                    "member_renamed",
                    f"A member of {spec.name} keeps its name: {expected}.",
                )
            )
            continue
        name = container_name(lab.name, node.name)
        if len(name) > MAX_DNS_LABEL:
            issues.append(
                (
                    where,
                    "name",
                    "container_name_too_long",
                    f"The container of {node.name} in lab {lab.name} is named {name}"
                    f" ({len(name)} characters): other members reach it by that name, a DNS"
                    f" label of at most {MAX_DNS_LABEL}. Use a shorter lab name.",
                )
            )
    for stack_id, (spec, rules) in instances.items():
        members = Counter(node.stack_member for node in topology.members(stack_id))
        for key in rules.member_keys:
            if members[key] == 0:
                issues.append(
                    (
                        target("stack", stack_id),
                        None,
                        "member_missing",
                        f"{spec.name} misses its member {key}: delete the whole instance,"
                        " not one member.",
                    )
                )
            elif members[key] > 1:
                issues.append(
                    (
                        target("stack", stack_id),
                        None,
                        "member_twice",
                        f"{spec.name} has its member {key} twice.",
                    )
                )
    return issues


def _link_issues(topology: Topology) -> list:
    """A stack member has no data link: it talks over the management network only."""
    members = {node.id: node.name for node in topology.nodes if node.stack is not None}
    issues = []
    for link in topology.links:
        for end in (link.a_node, link.b_node):
            if end in members:
                issues.append(
                    (
                        target("link", link.id),
                        None,
                        "stack_member_link",
                        f"{members[end]} is a stack member: it has no data link, only the"
                        " management network.",
                    )
                )
                break
    return issues


def write_stacks(
    lab: Lab, topology: Topology, remember, copies: dict[ElementId, LabStack] | None = None
) -> tuple[dict[ElementId, int], dict[int, LabStack]]:
    """Delete the instances left out, create the new ones with their snapshot and secrets.

    Returns the row id of each instance id of the payload, and the instances created, by row
    id. A stored instance is not touched (its secrets are not even decrypted).
    """
    copies = copies or {}
    stored = {instance.pk: instance for instance in LabStack.objects.filter(lab=lab)}
    wanted = {spec.id for spec in topology.stacks if not is_client_id(spec.id)}
    # Their members are not in the payload (stack_issues): they go with the instance.
    LabStack.objects.filter(pk__in=set(stored) - wanted).delete()
    stacks_by_slug = {
        stack.slug: stack
        for stack in Stack.objects.filter(slug__in={spec.stack for spec in topology.stacks})
    }
    ids: dict[ElementId, int] = {}
    created: dict[int, LabStack] = {}
    for spec in topology.stacks:
        instance = stored.get(spec.id) if not is_client_id(spec.id) else None
        if instance is None:
            instance = LabStack(lab=lab, stack=stacks_by_slug[spec.stack], name=spec.name)
            source = copies.get(spec.id)
            if source is not None:
                instance.web = source.web
                instance.secret_names = list(source.secret_names)
                instance.definition_members = [dict(m) for m in source.definition_members]
                # What the user set on the source, not what its provisioning made on the host:
                # the copy provisions its own tool, with the same settings and login.
                instance.provision_settings = dict(source.provision_settings)
                instance.login_username = source.login_username
                instance.login_password_encrypted = source.login_password_encrypted
            else:
                instance.take_snapshot(stacks_by_slug[spec.stack])
            instance.fill_secrets(instance.secret_names)
            instance.save()
            created[instance.pk] = instance
        elif instance.name != spec.name:
            # A rename: the member nodes take the new name in the same save (save.py).
            LabStack.objects.filter(pk=instance.pk).update(name=spec.name)
            instance.name = spec.name
        ids[spec.id] = instance.pk
        remember(spec.id, instance.pk)
    return ids, created


def member_stages(instance: LabStack, member: str) -> dict:
    """Return the ``stages`` of ``member`` of a new instance: ``wait_for`` as wait-for healthy.

    Each member waited for gets ``{node, stage: healthy}``; a member that waits for
    nothing gets no ``stages``.
    """
    spec = instance.member(member) or {}
    waits = [
        {"node": instance.member_node_name(key), "stage": "healthy"}
        for key in spec.get("wait_for", [])
    ]
    return {"create": {"wait-for": waits}} if waits else {}
