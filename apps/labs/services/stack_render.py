"""Placeholders of the stack members, resolved for a start only.

A member node keeps the placeholders of its stack in its env, exec commands, entrypoint, cmd
and files (``${node:db}``, ``${secret:db_password}``, ``${instance}``, ``${lab}``): the studio,
the YAML preview, the Topology tab, the Export and Git show them as they are, never a secret.
The ``.clab.yml`` and the node files of a start (``lab.deploy``) get them resolved:

- ``${node:<member>}``: the container name of that member, ``clab-<lab>-<node>``, which Docker
  resolves on the lab management network (internal or external alike); management addresses
  are not known before the first start, names are;
- ``${secret:<name>}``: the decrypted secret of the instance (``LabStack.get_secrets``);
- ``${instance}``, ``${lab}``: the instance and lab names.

A placeholder that resolves to nothing (a member or secret the definition no longer has) is
left as it is. Nodes outside a stack are never touched: ``${...}`` in their values stays for
containerlab, as before.
"""

import json
import re
from dataclasses import dataclass, field

from apps.core import crypto
from apps.labs.models import Lab, LabStack

#: Container name prefix of the generated ``.clab.yml`` (``prefix: clab``).
CONTAINER_PREFIX = "clab"
_PLACEHOLDER = re.compile(r"\$\{([^}]*)\}")


@dataclass(frozen=True)
class StackContext:
    """What the placeholders of the members of one instance resolve to."""

    instance: str
    lab: str
    members: dict[str, str] = field(default_factory=dict)
    secrets: dict[str, str] = field(default_factory=dict)
    #: Values the provisioning of the other instances of the lab kept, by instance name.
    peers: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def has_secrets(self) -> bool:
        """True when a value of this instance may carry a secret."""
        return bool(self.secrets)


def container_name(lab_name: str, node_name: str) -> str:
    """Return the Docker container name of a node: ``clab-<lab>-<node>``."""
    return f"{CONTAINER_PREFIX}-{lab_name}-{node_name}"


def resolve(text: str, context: StackContext) -> str:
    """Return ``text`` with the placeholders of ``context`` replaced (unknown ones kept)."""

    def value(match: re.Match) -> str:
        name = match[1]
        if name == "instance":
            return context.instance
        if name == "lab":
            return context.lab
        kind, _, target = name.partition(":")
        if kind == "node" and target in context.members:
            return context.members[target]
        if kind == "secret" and target in context.secrets:
            return context.secrets[target]
        if kind == "peer":
            instance, _, kept = target.partition(":")
            # Not provisioned yet: empty (the start log says so, ``missing_peers``).
            return context.peers.get(instance, {}).get(kept, "")
        return match[0]

    return _PLACEHOLDER.sub(value, text)


def uses_secret(text: str) -> bool:
    """True when ``text`` holds a ``${secret:...}`` or ``${peer:...}`` placeholder (a peer value
    is a token or a password: the file that holds it is sealed like one with a secret)."""
    return any(name.startswith(("secret:", "peer:")) for name in _PLACEHOLDER.findall(text))


def missing_peers(text: str, context: StackContext) -> list[str]:
    """Return the ``${peer:...}`` of ``text`` the other instances have not kept a value for."""
    missing = []
    for name in _PLACEHOLDER.findall(text):
        kind, _, target = name.partition(":")
        if kind == "peer":
            instance, _, kept = target.partition(":")
            if not context.peers.get(instance, {}).get(kept):
                missing.append(f"${{{name}}}")
    return missing


class StackSecretsError(Exception):
    """The secrets of a stack instance cannot be decrypted: the start cannot resolve them."""


def lab_contexts(lab: Lab, *, secrets: bool) -> dict[int, StackContext]:
    """Return the context of each stack instance of ``lab``, by instance id.

    ``secrets``: decrypt the secrets (a start only); without, ``${secret:...}`` stays. A secret
    that cannot be decrypted raises ``StackSecretsError``, naming the instance.
    """
    contexts = {}
    instances = list(LabStack.objects.filter(lab=lab).prefetch_related("members"))
    states = _peer_states(instances) if secrets else {}
    for instance in instances:
        members = {
            node.stack_member: container_name(lab.name, node.name)
            for node in instance.members.all()
        }
        values = {}
        if secrets and instance.secret_names:
            try:
                values = instance.get_secrets()
            except (crypto.DecryptionError, ValueError) as exc:
                raise StackSecretsError(
                    f"The secrets of stack instance {instance.name} cannot be decrypted (the"
                    " encryption key changed?): restore the key, or delete the instance and"
                    " drop it again (its volumes go with it)."
                ) from exc
        peers = {name: state for name, state in states.items() if name != instance.name}
        contexts[instance.pk] = StackContext(
            instance=instance.name, lab=lab.name, members=members, secrets=values, peers=peers
        )
    return contexts


def uses_peers(instance: LabStack) -> bool:
    """True when the members of ``instance`` read a ``${peer:...}`` value."""
    return "${peer:" in json.dumps(instance.definition_members)


def _peer_states(instances: list[LabStack]) -> dict[str, dict[str, str]]:
    """Return the kept values of each instance, by name: only when one of them reads a peer.

    An instance whose values cannot be decrypted has none (the placeholders of the others
    then resolve empty and the start log says so).
    """
    if not any(uses_peers(instance) for instance in instances):
        return {}
    states = {}
    for instance in instances:
        try:
            states[instance.name] = instance.get_provision_state()
        except crypto.DecryptionError, ValueError:
            states[instance.name] = {}
    return states


def has_secrets(lab: Lab) -> bool:
    """True when an instance of ``lab`` has secrets or reads a peer value (no decryption: the
    names of its snapshot)."""
    instances = LabStack.objects.filter(lab=lab)
    return any(instances.exclude(secret_names=[]).values_list("pk")) or any(
        uses_peers(instance) for instance in instances
    )


def peer_warnings(lab: Lab) -> list[str]:
    """Return the lines a start logs for the ``${peer:...}`` its members read that no instance
    has a value for yet (they resolve empty). Never a value."""
    contexts = lab_contexts(lab, secrets=True)
    lines = []
    for instance in LabStack.objects.filter(lab=lab).order_by("name"):
        if not uses_peers(instance):
            continue
        missing = sorted(
            set(missing_peers(json.dumps(instance.definition_members), contexts[instance.pk]))
        )
        if missing:
            lines.append(
                f"{instance.name}: {', '.join(missing)} has no value yet and is left empty. "
                "Provision the tools it reads first; its provisioning steps read the values as "
                "soon as they exist, and a redeploy gives them to its environment."
            )
    return lines


def resolve_entry(entry: dict, context: StackContext) -> dict:
    """Return the ``topology.nodes`` entry of a member with its placeholders resolved."""
    out = dict(entry)
    if "env" in out:
        out["env"] = {key: resolve(str(value), context) for key, value in out["env"].items()}
    if "exec" in out:
        out["exec"] = [resolve(command, context) for command in out["exec"]]
    for key in ("entrypoint", "cmd"):
        if key in out:
            out[key] = resolve(out[key], context)
    return out
