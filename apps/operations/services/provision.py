"""Provisioning of a stack instance: build the ``tool.provision`` job and queue it.

The sequence is data on the stack (``Stack.steps``) followed by the steps of its packs, in the
order chosen on the stack. It is read at the moment of the run, so an administrator's fix
reaches the next run. Django resolves ``${node:..}`` (container name), ``${ip:..}`` (management
address), ``${secret:..}``, ``${account:..}``, ``${instance}`` and ``${lab}``; the daemon
resolves ``${capture:..}``, ``${router:..}``, ``${firewall:..}``, ``${file:..}`` and
``${filejson:..}``.

Node phases (firewall provisioning): the sections of node
templates of the packs of the lab (``PackVersion.template_sections``) run against each node of
those templates, before the stack steps, in the same job (``nodes`` of the payload). There
``${node:..}`` is a field of the node and ``${nodejson:license_b64}`` its license; what a phase
keeps is stored on the node (``Node.provision_state``) and a completed phase is not run again.
``firewalls`` lists the firewalls of the lab with the token their phase kept.

Secrets rule: the stored job keeps only the names of what runs; the whole payload,
which carries the account password, the stack secrets, the router passwords, the kept token
and the pack files, is sealed in ``payload_encrypted`` and opened for the daemon alone
(``deploy_files.daemon_payload``). The kept values (``LabStack.provision_state``) come back
from the daemon in the result; ``provision_results`` stores them encrypted and strips them from
the stored result.
"""

import base64
import json
import logging
import re
import uuid
from typing import Any

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from apps.catalog.services.pack_git import PackRefused
from apps.catalog.services.provision_steps import has_http, runnable
from apps.core import crypto
from apps.gitsync.services.errors import GitError
from apps.hosts.models import Host
from apps.labs.models import Lab, LabStack, Node
from apps.labs.models.lab_stack import generate_secret
from apps.labs.services.access import Access, has_access
from apps.labs.services.lab_packs import (
    PackNotRead,
    PacksRefused,
    applied,
    ensure_pinned,
    label,
    links,
    version_or_none,
)
from apps.labs.services.stack_render import StackSecretsError, container_name
from apps.operations.models import Job, Operation
from apps.operations.services.deploy_files import SEALED_PAYLOAD
from apps.operations.services.operations import create_operation

logger = logging.getLogger(__name__)

#: The account NetStudio creates in each tool, and its mail.
ACCOUNT_USER = "netstudio"
ACCOUNT_EMAIL = "netstudio@netstudio.local"
#: Keys of the kept values NetStudio itself writes.
KEY_PASSWORD = "netstudio_password"
KEY_DONE = "provisioned_at"
#: Prefix of the kept values made by ``${generated:<name>}``.
GENERATED_PREFIX = "generated_"
#: Lab states in which a tool runs and can be provisioned.
PROVISIONABLE = (Lab.State.RUNNING, Lab.State.DEGRADED)
_PLACEHOLDER = re.compile(r"\$\{([^}]*)\}")
_PEER_REF = re.compile(r"\$\{peer:([a-z][a-z0-9-]*):")
_GENERATED_REF = re.compile(r"\$\{generated:([a-z][a-z0-9_]{0,30})\}")
#: The ``netos`` name Maestro asks for, by containerlab kind of the router template; a kind
#: Maestro does not drive gives an empty ``netos`` (its device creation then says so).
KIND_NETOS = {
    "cisco_xrd": "ios-xr",
    "cisco_xrv9k": "ios-xr",
    "cisco_c8000v": "ios-xe",
    "cisco_csr1000v": "ios-xe",
    "cisco_n9kv": "nxos",
    "arista_ceos": "eos",
    "nokia_srlinux": "srlinux",
}
#: ``netos`` and ``scope`` Maestro asks for, by containerlab kind of the firewall template.
KIND_FIREWALL = {
    "fortinet_fortigate": ("fortios", "root"),
    "paloalto_panos": ("panos", "vsys1"),
}
#: The shortest kept value of a node that is hidden from the logs (an id would hide itself).
MIN_MASKED = 8
#: Seconds a node phase waits for its node to be healthy (a PA-VM boots in about 10 minutes):
#: the SSH and the API of a booting VM do not answer.
NODE_READY_TIMEOUT = 1200


class ProvisionRefused(Exception):
    """The provisioning cannot run now; the message says why, for the user."""


def instance_steps(instance: LabStack) -> list[dict]:
    """The steps of the stack followed by the section of its stack in each of its packs, in
    order."""
    steps = list(instance.stack.steps or [])
    for _, version in applied(instance):
        steps.extend(version.steps_for(instance.stack))
    return steps


def has_provisioning(instance: LabStack) -> bool:
    """True when the stack has steps (its own or of its packs): the instance panel shows its
    Provisioning section."""
    return bool(instance_steps(instance))


def address_missing(instance: LabStack) -> str:
    """Why the steps of ``instance`` cannot run: API request steps (a pack may bring them) on a
    stack without API address, "" otherwise."""
    if (instance.stack.api or {}).get("url") or not has_http(instance_steps(instance)):
        return ""
    return (
        f"{instance.stack.name} has API request steps (its own or of a pack) but no API"
        " address: set it in the Provisioning tab of the stack."
    )


def can_run(instance: LabStack) -> bool:
    """True when ``instance`` is a target of the automatic provisioning and of Apply the packs:
    it has steps and they can run (one that cannot is skipped, the others go on)."""
    return has_provisioning(instance) and not address_missing(instance)


def is_provisioned(instance: LabStack) -> bool:
    """True after a complete run (no later reset)."""
    return KEY_DONE in instance.get_provision_state()


def node_login(node: Node) -> tuple[str, str]:
    """Return the (user, password) of the login of a node: its override or the template's."""
    hint = node.login_hint or ""
    user, _, password = hint.partition(" / ")
    return user.strip(), password.strip()


def routers_of(lab: Lab) -> list[dict[str, str]]:
    """Return the routers of ``lab`` with a management address: the provisioning sets up all
    of them (owner 2026-11-10; a router is left out in the tool itself when needed).

    One map per router: ``name``, ``mgmt_ip``, ``username``, ``password`` (the login of the
    node), ``vendor``, ``kind``, ``netos`` (the OS name Maestro asks for).
    """
    from apps.catalog.models import Template

    rows = []
    nodes = lab.nodes.select_related("template").filter(template__category=Template.Category.ROUTER)
    for node in nodes.order_by("name"):
        if not node.mgmt_ipv4:
            continue
        user, password = node_login(node)
        rows.append(
            {
                "name": node.name,
                "mgmt_ip": str(node.mgmt_ipv4),
                "username": user,
                "password": password,
                "vendor": node.template.vendor,
                "kind": node.template.kind,
                "netos": KIND_NETOS.get(node.template.kind, ""),
            }
        )
    return rows


def firewalls_of(lab: Lab) -> list[dict[str, str]]:
    """Return the firewalls of ``lab`` with a management address, by name: ``name``,
    ``mgmt_ip``, ``kind``, ``vendor``, ``netos``, ``scope`` (what Maestro asks for) and
    ``token`` (what the phase of the node kept, "" when none: the daemon then leaves the
    firewall out of a ``foreach firewalls``, unless the phase of this run keeps one)."""
    from apps.catalog.models import Template

    rows = []
    nodes = lab.nodes.select_related("template").filter(
        template__category=Template.Category.FIREWALL, mgmt_ipv4__isnull=False
    )
    for node in nodes.order_by("name"):
        netos, scope = KIND_FIREWALL.get(node.template.kind, ("", ""))
        rows.append(
            {
                "name": node.name,
                "mgmt_ip": str(node.mgmt_ipv4),
                "kind": node.template.kind,
                "vendor": node.template.vendor,
                "netos": netos,
                "scope": scope,
                "token": node.get_provision_state().get("token", ""),
            }
        )
    return rows


def template_sections(lab: Lab) -> dict[str, list[dict]]:
    """The sections of node templates of the packs of ``lab``, by template slug, in the order
    the packs run (a pack not read yet gives none)."""
    sections: dict[str, list[dict]] = {}
    for link in links(lab):
        version = version_or_none(link)
        if version is None:
            continue
        for slug, section in (version.template_sections or {}).items():
            sections.setdefault(slug, []).append(section)
    return sections


def _node_values(node: Node) -> dict[str, str]:
    """What ``${node:..}`` and ``${nodejson:..}`` give in a template section, for ``node``."""
    from apps.labs.services.node_options import node_license
    from apps.terminals.services.sessions import node_login as login_of

    user, password = login_of(node)
    license_text = node_license(node)
    encoded = base64.b64encode(license_text.encode()).decode("ascii") if license_text else ""
    return {
        "lab": node.lab.name,
        "node:name": node.name,
        "node:mgmt_ip": str(node.mgmt_ipv4),
        "node:username": user,
        "node:password": password,
        "node:license": license_text,
        "nodejson:license_b64": json.dumps(encoded),
    }


def section_steps(section: dict) -> list[dict]:
    """The steps of a template section as the daemon receives them: without the keys only
    NetStudio reads (``group``, ``example``)."""
    return runnable(section.get("steps") or [])


def node_phases(lab: Lab) -> tuple[list[dict[str, Any]], list[str]]:
    """Return the node phases of a run and the values they carry to mask.

    One phase per node of ``lab`` with a management address whose template has a section in a
    pack of the lab, by node name, unless its phase completed in an earlier run (``KEY_DONE``
    kept on the node). Several sections for one template (two packs) run one after the other;
    the API address is the first one's.
    """
    sections = template_sections(lab)
    if not sections:
        return [], []
    phases, mask = [], []
    nodes = lab.nodes.select_related("template", "lab").filter(
        template__slug__in=sections, mgmt_ipv4__isnull=False
    )
    for node in nodes.order_by("name"):
        state = node.get_provision_state()
        if KEY_DONE in state:
            continue
        values = _node_values(node)

        def resolve(value: Any, values: dict[str, str] = values) -> Any:
            if isinstance(value, str):
                return _PLACEHOLDER.sub(lambda m: values.get(m[1], m[0]), value)
            if isinstance(value, list):
                return [resolve(item) for item in value]
            if isinstance(value, dict):
                return {key: resolve(item) for key, item in value.items()}
            return value

        own = sections[node.template.slug]
        api = own[0].get("api") or {}
        phases.append(
            {
                "name": node.name,
                "kind": node.template.kind,
                "address": str(node.mgmt_ipv4),
                "username": values["node:username"],
                "password": values["node:password"],
                "base_url": resolve(api.get("url", "")).rstrip("/"),
                "insecure_tls": bool(api.get("insecure_tls")),
                "captured": state,
                "steps": [step for section in own for step in resolve(section_steps(section))],
                "container": container_name(lab.name, node.name),
                "ready_timeout": NODE_READY_TIMEOUT,
            }
        )
        mask += [values["node:password"], values["node:license"]]
        mask.append(json.loads(values["nodejson:license_b64"]))
        mask += [value for value in state.values() if len(value) >= MIN_MASKED]
    return phases, [value for value in mask if value]


def settings_rows(instance: LabStack) -> list[dict[str, str]]:
    """The settings the stack declares with the user's value: ``name``, ``label``, ``default``,
    ``value`` (what the user gave, "" for none) and ``effective`` (the value a run uses)."""
    given = instance.provision_settings or {}
    rows = []
    for setting in instance.stack.instance_settings or []:
        value = str(given.get(setting["name"], ""))
        rows.append(
            {
                "name": setting["name"],
                "label": setting.get("label") or setting["name"],
                "default": setting["default"],
                "value": value,
                "effective": value or setting["default"],
            }
        )
    return rows


def set_settings(instance: LabStack, values: dict[str, str]) -> None:
    """Keep the values the user gave to the settings the stack declares.

    An empty value goes back to the default; a name the stack does not declare is ignored; a
    value outside the safe alphabet refuses everything (``ProvisionRefused``, nothing saved).
    """
    from apps.catalog.services.instance_settings import check_value

    declared = {s["name"]: s for s in instance.stack.instance_settings or []}
    kept: dict[str, str] = {}
    for name, raw in values.items():
        if name not in declared:
            continue
        value = str(raw).strip()
        if problem := check_value(value):
            label = declared[name].get("label") or name
            raise ProvisionRefused(f"{label}: {problem}")
        if value and value != declared[name]["default"]:
            kept[name] = value
    LabStack.objects.filter(pk=instance.pk).update(provision_settings=kept)
    instance.provision_settings = kept


def ensure_account_password(instance: LabStack) -> dict[str, str]:
    """Return the kept values, with the account password generated the first time."""
    state = instance.get_provision_state()
    if KEY_PASSWORD not in state:
        state[KEY_PASSWORD] = generate_secret()
        instance.set_provision_state(state)
        instance.save(update_fields=["provision_state_encrypted", "updated_at"])
    return state


def ensure_generated(instance: LabStack, state: dict[str, str]) -> dict[str, str]:
    """Make the ``${generated:<name>}`` the sequence reads: 24 random characters each, once,
    kept (``generated_<name>``) until the instance goes back to its start state."""
    text = json.dumps([instance_steps(instance), instance.stack.api or {}])
    changed = False
    for name in sorted(set(_GENERATED_REF.findall(text))):
        if f"{GENERATED_PREFIX}{name}" not in state:
            state[f"{GENERATED_PREFIX}{name}"] = generate_secret()
            changed = True
    if changed:
        instance.set_provision_state(state)
        instance.save(update_fields=["provision_state_encrypted", "updated_at"])
    return state


def peer_names(instance: LabStack) -> list[str]:
    """Return the instances of the lab ``instance`` reads values of (``${peer:<instance>:..}``
    in its steps, its API settings and its members), by name; never itself."""
    text = json.dumps(
        [instance_steps(instance), instance.stack.api or {}, instance.definition_members]
    )
    found = {name for name in _PEER_REF.findall(text) if name != instance.name}
    return sorted(found)


def peer_status(instance: LabStack) -> list[dict[str, Any]]:
    """Return what ``instance`` needs: the instances it reads, each with ``provisioned``."""
    rows = []
    others = {s.name: s for s in LabStack.objects.filter(lab=instance.lab)}
    for name in peer_names(instance):
        other = others.get(name)
        rows.append(
            {
                "name": name,
                "exists": other is not None,
                "provisioned": bool(other) and is_provisioned(other),
            }
        )
    return rows


class _Resolver:
    """Resolves the placeholders Django owns; the daemon's are left as they are."""

    def __init__(self, instance: LabStack, state: dict[str, str]) -> None:
        lab = instance.lab
        members = instance.members.all()
        self.values: dict[str, str] = {
            "instance": instance.name,
            "lab": lab.name,
            "account:user": ACCOUNT_USER,
            "account:password": state[KEY_PASSWORD],
            "account:email": ACCOUNT_EMAIL,
        }
        for row in settings_rows(instance):
            self.values[f"setting:{row['name']}"] = row["effective"]
        self.missing_ip: set[str] = set()
        self.secrets: list[str] = []
        for key, value in state.items():
            if key.startswith(GENERATED_PREFIX):
                self.values[f"generated:{key[len(GENERATED_PREFIX) :]}"] = value
                self.secrets.append(value)
        self.instance = instance
        self.others = {s.name: s for s in LabStack.objects.filter(lab=lab).exclude(pk=instance.pk)}
        self._other_states: dict[str, dict[str, str]] = {}
        for node in members:
            self.values[f"node:{node.stack_member}"] = container_name(lab.name, node.name)
            if node.mgmt_ipv4:
                self.values[f"ip:{node.stack_member}"] = str(node.mgmt_ipv4)
            else:
                self.missing_ip.add(node.stack_member)
        if instance.secret_names:
            try:
                for name, value in instance.get_secrets().items():
                    self.values[f"secret:{name}"] = value
                    self.secrets.append(value)
            except (crypto.DecryptionError, ValueError) as exc:
                raise StackSecretsError(
                    f"The secrets of stack instance {instance.name} cannot be decrypted."
                ) from exc

    def text(self, value: str) -> str:
        """Resolve the placeholders of one string."""

        def one(match: re.Match) -> str:
            name = match[1]
            if name in self.values:
                return self.values[name]
            kind, _, target = name.partition(":")
            if kind == "peer":
                return self.peer(target)
            if kind == "ip" and target in self.missing_ip:
                raise ProvisionRefused(
                    f"{target} has no management address yet: start the lab before provisioning."
                )
            return match[0]

        return _PLACEHOLDER.sub(one, value)

    def peer(self, target: str) -> str:
        """Return the value ``<instance>:<kept value>`` of another instance of the lab.

        Refused, saying what to do, when the instance or the value does not exist; the value is
        masked from every log.
        """
        name, _, kept = target.partition(":")
        placeholder = f"${{peer:{target}}}"
        other = self.others.get(name)
        if other is None:
            known = ", ".join(sorted(self.others)) or "none"
            raise ProvisionRefused(
                f"{placeholder}: {self.instance.lab.name} has no instance {name!r}"
                f" (instances: {known})."
            )
        if name not in self._other_states:
            try:
                self._other_states[name] = other.get_provision_state()
            except (crypto.DecryptionError, ValueError) as exc:
                raise ProvisionRefused(
                    f"{placeholder}: the values of {name} cannot be decrypted."
                ) from exc
        value = self._other_states[name].get(kept)
        if not value or kept == KEY_DONE:
            raise ProvisionRefused(
                f"{placeholder}: {name} has not kept a value {kept!r}. Provision {name} first:"
                f" {self.instance.name} is provisioned after the tools it reads."
            )
        self.secrets.append(value)
        return value

    def any(self, value: Any) -> Any:
        """Resolve every string of a step (lists, objects, strings)."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.any(item) for item in value]
        if isinstance(value, dict):
            return {key: self.any(item) for key, item in value.items()}
        return value


def build_payload(instance: LabStack) -> tuple[dict[str, Any], list[str]]:
    """Return the ``tool.provision`` payload (secrets in clear) and the values to mask.

    Raises ``ProvisionRefused`` when the stack has nothing to run or a management address
    the sequence needs is not known yet.
    """
    if not has_provisioning(instance):
        raise ProvisionRefused(f"{instance.stack.name} has no provisioning steps.")
    if missing := address_missing(instance):
        raise ProvisionRefused(missing)
    api = instance.stack.api or {}
    state = ensure_generated(instance, ensure_account_password(instance))
    resolver = _Resolver(instance, state)
    routers = routers_of(instance.lab)
    try:
        versions = applied(instance, strict=True)
    except PackNotRead as exc:
        raise ProvisionRefused(str(exc)) from None
    files = {
        file.name: base64.b64encode(bytes(file.content)).decode("ascii")
        for _, version in versions
        for file in version.files.all()
    }
    # Resolved first: the peer values it reads join the values to mask.
    base_url = resolver.text(api.get("url", "")).rstrip("/")
    auth = resolver.text(api.get("auth", ""))
    # Without the keys only NetStudio reads (group, example): the daemon never sees them.
    steps = resolver.any(runnable(instance_steps(instance)))
    phases, phase_mask = node_phases(instance.lab)
    firewalls = firewalls_of(instance.lab)
    mask = [state[KEY_PASSWORD], *resolver.secrets, *phase_mask]
    mask += [router["password"] for router in routers if router["password"]]
    mask += [row["token"] for row in firewalls if len(row["token"]) >= MIN_MASKED]
    captured = {key: value for key, value in state.items() if key not in (KEY_PASSWORD, KEY_DONE)}
    payload = {
        "lab": instance.lab.name,
        "instance": instance.name,
        "base_url": base_url,
        "auth": auth,
        "auth_header": "Authorization",
        "insecure_tls": bool(api.get("insecure_tls")),
        "captured": captured,
        "mask": sorted(set(mask)),
        "files": files,
        "routers": routers,
        "nodes": phases,
        "firewalls": firewalls,
        "steps": steps,
    }
    return payload, payload["mask"]


def seal_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the stored form of a payload: names in clear, everything else sealed."""
    return {
        "lab": payload["lab"],
        "instance": payload["instance"],
        SEALED_PAYLOAD: crypto.encrypt(json.dumps(payload)),
    }


def check_runnable(lab: Lab, user) -> None:
    """Refuse when the user cannot write, the lab does not run or the host is not online."""
    if user is not None and not has_access(user, lab, Access.WRITE):
        raise PermissionDenied("Write access to the lab is needed.")
    if lab.state not in PROVISIONABLE:
        raise ProvisionRefused(f"{lab.name} is {lab.get_state_display().lower()}: start it first.")
    host = Host.objects.get(pk=lab.host_id)
    if host.status != Host.Status.ONLINE:
        raise ProvisionRefused(f"Host {host.name} is {host.get_status_display().lower()}.")


def provision(
    instance: LabStack, user=None, *, auto: bool = False, apply: dict | None = None
) -> Operation:
    """Queue the provisioning of ``instance``: operation ``tool_provision``, one job.

    ``user`` None is NetStudio itself (the first start). ``apply``: the chain of an Apply the packs
    (``apply_packs``). Refused while another operation holds the lab (``ProvisionRefused``).
    """
    from apps.operations.services.labs import active_operation

    lab = instance.lab
    # The packs that come from Git are pinned at their default branch the first time (network:
    # never inside the transaction that holds the lab).
    try:
        ensure_pinned(lab, instance.stack)
    except GitError as exc:
        raise ProvisionRefused(f"A pack cannot be read from its repository: {exc}") from None
    except (PackRefused, PacksRefused) as exc:
        raise ProvisionRefused(f"A pack is refused: {exc}") from None
    with transaction.atomic():
        locked = Lab.objects.select_for_update().get(pk=lab.pk)
        lab.state = locked.state
        check_runnable(lab, user)
        current = active_operation(lab)
        if current is not None:
            raise ProvisionRefused(
                f"{current.get_kind_display()} is in progress on {lab.name}: wait for it to end."
            )
        payload, _ = build_payload(instance)
        operation = create_operation(
            Operation.Kind.TOOL_PROVISION,
            host=lab.host,
            lab=lab,
            user=user,
            jobs=[(Job.Type.TOOL_PROVISION, seal_payload(payload))],
            options={
                "instance": instance.name,
                "instance_id": instance.pk,
                "auto": auto,
                **({"apply": apply} if apply else {}),
            },
        )
    who = user.get_username() if user is not None else "NetStudio"
    operation.append_log([f"Provisioning of {instance.name} asked by {who}."])
    logger.info(
        "Lab %s: provisioning of %s queued (operation %s)", lab.pk, instance.pk, operation.pk
    )
    return operation


def apply_targets(lab: Lab) -> list[LabStack]:
    """The instances of ``lab`` Apply the packs provisions: those a pack of the lab reaches, that
    have steps to run, by name, the tools another one reads first (``${peer:..}``)."""
    targets = [
        instance
        for instance in lab.stacks.select_related("stack", "lab").order_by("name")
        if applied(instance) and can_run(instance)
    ]
    names = {instance.name for instance in targets}
    readers = {instance.pk for instance in targets if set(peer_names(instance)) & names}
    return [i for i in targets if i.pk not in readers] + [i for i in targets if i.pk in readers]


def apply_packs(lab: Lab, user) -> Operation:
    """Apply the packs: queue the full Provision of the first instance a
    pack of ``lab`` reaches; the others follow it one after the other (``apply_next``), whatever the
    outcome of each. ``ProvisionRefused`` says why not (lab stopped, nothing reached, busy)."""
    check_runnable(lab, user)
    # Pin first (network, outside any lock): the targets follow the versions that will run.
    try:
        ensure_pinned(lab)
    except GitError as exc:
        raise ProvisionRefused(f"A pack cannot be read from its repository: {exc}") from None
    except (PackRefused, PacksRefused) as exc:
        raise ProvisionRefused(f"A pack is refused: {exc}") from None
    targets = apply_targets(lab)
    if not targets:
        raise ProvisionRefused(f"No pack of {lab.name} reaches an instance with steps to run.")
    chain = {
        "chain": uuid.uuid4().hex,
        "targets": [instance.pk for instance in targets],
        "names": [instance.name for instance in targets],
        "user": user.pk if user is not None else None,
    }
    operation = provision(targets[0], user, apply=chain)
    operation.append_log([f"Apply the packs: {', '.join(chain['names'])}, one after the other."])
    return operation


def apply_next(operation: Operation) -> Operation | None:
    """After a run of an Apply the packs chain, queue the next instance of the chain not run yet; an
    instance that is gone or refused is skipped (the reason is logged)."""
    chain = operation.options.get("apply") or {}
    lab = operation.lab
    if chain.get("user") is not None and operation.user_id != chain["user"]:
        # The user who asked is gone: the rest of the chain is not run in nobody's name.
        logger.warning("Lab %s: Apply the packs stops, the user who asked is gone", lab.pk)
        return None
    ran = set(
        Operation.objects.filter(
            lab=lab, kind=Operation.Kind.TOOL_PROVISION, options__apply__chain=chain.get("chain")
        ).values_list("options__instance_id", flat=True)
    )
    instances = {i.pk: i for i in lab.stacks.select_related("stack", "lab")}
    for pk in chain.get("targets") or []:
        if pk in ran or pk not in instances:
            continue
        try:
            return provision(instances[pk], operation.user, apply=chain)
        except ProvisionRefused as exc:
            logger.warning("Lab %s: Apply the packs skips %s: %s", lab.pk, instances[pk].name, exc)
        except PermissionDenied:
            logger.warning("Lab %s: Apply the packs stops, its user lost write access", lab.pk)
            return None
    return None


def _chain_start(lab: Lab):
    """When the current chain of automatic runs began: the last start of the lab, or the last
    return of an instance to its start state (whichever is later); None when there is none."""
    kinds = (Operation.Kind.LAB_START, Operation.Kind.STACK_RESET)
    last = Operation.objects.filter(lab=lab, kind__in=kinds).order_by("-created_at").first()
    return last.created_at if last is not None else None


def auto_tried(instance: LabStack, since) -> bool:
    """True when an automatic run of ``instance`` was queued since ``since`` (it ran, it failed,
    or it is running): the chain does not try it again, the user can press Provision."""
    runs = Operation.objects.filter(
        lab=instance.lab,
        kind=Operation.Kind.TOOL_PROVISION,
        options__instance_id=instance.pk,
        options__auto=True,
    )
    if since is not None:
        runs = runs.filter(created_at__gte=since)
    return runs.exists()


def auto_provision(lab: Lab) -> list[Operation]:
    """Queue the provisioning of an instance of ``lab`` never provisioned (first start).

    Called when a start ends and after each automatic run, **whatever its outcome**: one
    operation at a time (the lab holds one operation at a time), so the others follow it
    (``provision_results``). Each instance is tried once per chain (since the last start or return
    to the start state): one that failed is not tried again by the chain, and does not hold the
    others back; its own sequence starts with a wait for its own container to be healthy. An
    instance that reads values of other instances (``${peer:..}``) waits until they are
    provisioned: the tools go first, the application that reads their tokens comes after. A
    refusal is logged, the user can press Provision.
    """
    since = _chain_start(lab)
    pending = [
        instance
        for instance in lab.stacks.select_related("stack").order_by("name")
        if can_run(instance) and not is_provisioned(instance) and not auto_tried(instance, since)
    ]
    ready = [
        instance
        for instance in pending
        if all(need["provisioned"] for need in peer_status(instance))
    ]
    if not ready:
        if pending:
            waiting = ", ".join(instance.name for instance in pending)
            logger.info("Lab %s: %s wait for the tools they read", lab.pk, waiting)
        return []
    if _reads_git(lab):
        # Called by the end handler of an operation, inside the transaction of a job result:
        # a pack read from Git (up to GIT_TIMEOUT) would hold the job and operation locks.
        # A task provisions once that transaction is committed.
        from apps.operations.tasks import provision_first_run  # the tasks import this module

        pk = ready[0].pk
        transaction.on_commit(lambda: provision_first_run.delay(pk))
        logger.info("Lab %s: provisioning of %s queued after a Git read", lab.pk, ready[0].name)
        return []
    try:
        return [provision(ready[0], None, auto=True)]
    except ProvisionRefused as exc:
        logger.warning("Lab %s: automatic provisioning not queued: %s", lab.pk, exc)
        return []


def _reads_git(lab: Lab) -> bool:
    """True when ``provision`` would read a pack of ``lab`` from Git first (``ensure_pinned``)."""
    return any(link.pack.source_id is not None and not link.commit for link in links(lab))


def provision_first_run(instance_id: int) -> Operation | None:
    """Provision ``instance_id`` as the automatic chain does, outside any transaction (the Git
    read of ``auto_provision``); nothing when it is no longer due (run twice, provisioned)."""
    instance = LabStack.objects.select_related("lab", "stack").filter(pk=instance_id).first()
    if instance is None:
        return None
    since = _chain_start(instance.lab)
    if not can_run(instance) or is_provisioned(instance) or auto_tried(instance, since):
        return None
    try:
        return provision(instance, None, auto=True)
    except ProvisionRefused as exc:
        logger.warning("Lab %s: automatic provisioning not queued: %s", instance.lab_id, exc)
        return None


def mark_done(instance: LabStack, captured: dict[str, str]) -> None:
    """Keep the values of a run and the time of its end."""
    state = instance.get_provision_state()
    state.update(captured)
    state[KEY_DONE] = timezone.now().isoformat(timespec="seconds")
    instance.set_provision_state(state)
    instance.save(update_fields=["provision_state_encrypted", "updated_at"])


def keep_node_values(lab: Lab, phases: Any) -> None:
    """Store what each node phase of a run kept on its node; a phase that ended ``ok`` is
    marked done (not run again). A node gone since is skipped."""
    if not isinstance(phases, list):
        return
    nodes = {node.name: node for node in lab.nodes.all()}
    for phase in phases:
        if not isinstance(phase, dict) or phase.get("name") not in nodes:
            continue
        node = nodes[phase["name"]]
        captured = phase.get("captured")
        captured = (
            {str(k): str(v) for k, v in captured.items()} if isinstance(captured, dict) else {}
        )
        state = node.get_provision_state()
        state.update(captured)
        if phase.get("status") == "ok":
            state[KEY_DONE] = timezone.now().isoformat(timespec="seconds")
        if state or node.provision_state_encrypted:
            node.set_provision_state(state)
            node.save(update_fields=["provision_state_encrypted", "updated_at"])


def keep_partial(instance: LabStack, captured: dict[str, str]) -> None:
    """Keep the values of a failed run (a token already made is not made twice)."""
    if not captured:
        return
    state = instance.get_provision_state()
    state.update(captured)
    instance.set_provision_state(state)
    instance.save(update_fields=["provision_state_encrypted", "updated_at"])


def last_run(instance: LabStack) -> dict[str, Any] | None:
    """Describe the last provisioning of ``instance``: status, times and the steps."""
    operation = (
        Operation.objects.filter(
            lab=instance.lab,
            kind=Operation.Kind.TOOL_PROVISION,
            options__instance_id=instance.pk,
        )
        .order_by("-created_at")
        .first()
    )
    if operation is None:
        return None
    job = operation.jobs.first()
    steps = (job.result or {}).get("steps", []) if job is not None else []
    return {
        "operation": operation,
        "status": operation.status,
        "started_at": operation.started_at or operation.created_at,
        "finished_at": operation.finished_at,
        "steps": steps,
        "error": job.error if job is not None else "",
        "active": operation.is_active,
    }


def run_blocker(instance: LabStack) -> str:
    """Why Provision cannot run on ``instance`` now, for people ("" when it can): the lab state,
    an operation in progress, a missing tool address, or a tool it reads not provisioned yet."""
    lab = instance.lab
    blocker = ""
    try:
        from apps.operations.services.labs import active_operation

        check_runnable(lab, None)
        current = active_operation(lab)
        if current is not None:
            blocker = f"{current.get_kind_display()} is in progress."
    except ProvisionRefused as exc:
        blocker = str(exc)
    blocker = address_missing(instance) or blocker
    waiting = [need["name"] for need in peer_status(instance) if not need["provisioned"]]
    if waiting and not blocker:
        blocker = f"Provision {', '.join(waiting)} first: this tool reads their values."
    return blocker


def panel(instance: LabStack, can_write: bool) -> dict[str, Any] | None:
    """What the Provisioning section of the instance panel shows (None: nothing to run)."""
    if not has_provisioning(instance):
        return None
    blocker = run_blocker(instance)
    needs = peer_status(instance)
    waiting = [need["name"] for need in needs if not need["provisioned"]]
    state = instance.get_provision_state() if can_write else {}
    return {
        "packs": [label(pack, version) for pack, version in applied(instance)],
        "last": last_run(instance),
        "done": is_provisioned(instance),
        "done_at": instance.get_provision_state().get(KEY_DONE, ""),
        "blocker": blocker,
        "account_user": ACCOUNT_USER,
        # The password of the account is shown to users with write access, like a node login;
        # the token never is.
        "account_password": state.get(KEY_PASSWORD, ""),
        "reset_blocker": reset_blocker(instance),
        "forget_blocker": forget_blocker(instance),
        "kept_names": forgettable(state),
        "settings": settings_rows(instance),
        "needs": needs,
        # The tools still to provision first: the panel shows its callout only then.
        "waiting": waiting,
        "provisioned": provisioned(instance),
    }


#: Lab states in which an instance can go back to its start state. A paused lab is not one:
#: its stopped nodes would be started by the recreation (resume it first).
RESETTABLE = (Lab.State.RUNNING, Lab.State.DEGRADED, Lab.State.STOPPED)


def reset_instance(instance: LabStack, user) -> Operation | None:
    """Put ``instance`` back to its start state: containers recreated, volumes empty, kept
    values forgotten.

    Only the members of the instance are recreated, the rest of the lab keeps running: a
    ``stack_reset`` operation runs ``lab.recreate_nodes`` (containers destroyed, volumes made
    again empty, nodes created again by containerlab) then ``lab.inspect``; the provisioning
    follows when it ends well (``provision_results``). A stopped lab queues nothing: the
    volumes of its members become ``clear_pending`` (emptied by the next deploy) and the first
    start provisions again. The kept values (the account password and the token) are cleared
    in both cases. Returns the operation, or None for a stopped lab. Raises
    ``ProvisionRefused``, ``LabActionRefused`` or ``PermissionDenied``; nothing changes then.
    """
    from apps.labs.models import NodeVolume
    from apps.operations.services.labs import (
        LabActionRefused,
        _check_host_online,
        _check_idle,
        _create,
        _lab_payload,
        _lock,
    )

    lab = instance.lab
    if user is not None and not has_access(user, lab, Access.WRITE):
        raise PermissionDenied("Write access to the lab is needed.")
    members = list(instance.members.order_by("name"))
    volumes = NodeVolume.objects.filter(
        node__stack=instance, created_on_host_at__isnull=False
    ).exclude(status=NodeVolume.Status.REMOVE_PENDING)
    with transaction.atomic():
        _lock(lab)
        if lab.state not in RESETTABLE:
            raise ProvisionRefused(
                f"{lab.name} is {lab.get_state_display().lower()}: it cannot be reset now."
            )
        if lab.state == Lab.State.STOPPED:
            if not volumes.exists():
                raise ProvisionRefused(
                    f"{instance.name} has no data on the host: nothing to reset."
                )
            volumes.update(status=NodeVolume.Status.CLEAR_PENDING)
            operation = None
        else:
            try:
                _check_idle(lab)
                _check_host_online(lab.host, f"reset {instance.name}")
            except LabActionRefused as exc:
                raise ProvisionRefused(str(exc)) from exc
            payload = _lab_payload(lab)
            recreate = {
                "name": payload["name"],
                "lab_id": lab.pk,
                "nodes": [node.name for node in members],
                "volumes": [{"id": v.pk, "docker_name": v.docker_name} for v in volumes],
            }
            jobs = [
                (Job.Type.LAB_RECREATE_NODES, recreate),
                (Job.Type.LAB_INSPECT, payload),
            ]
            operation = _create(
                Operation.Kind.STACK_RESET,
                lab,
                user,
                jobs,
                {"instance": instance.name, "instance_id": instance.pk},
            )
        LabStack.objects.filter(pk=instance.pk).update(
            provision_state_encrypted="", updated_at=timezone.now()
        )
    instance.provision_state_encrypted = ""
    logger.info(
        "Lab %s: reset of %s (operation %s)", lab.pk, instance.pk, getattr(operation, "pk", None)
    )
    return operation


def forgettable(state: dict[str, str]) -> list[str]:
    """The names of the values the steps kept (a token, an id), sorted: what ``forget_kept``
    forgets (it drops the provisioned mark too: the next automatic chain provisions the
    instance again). The account password and the generated values stay: the tool holds
    them."""
    return sorted(
        key
        for key in state
        if key not in (KEY_PASSWORD, KEY_DONE) and not key.startswith(GENERATED_PREFIX)
    )


def forget_blocker(instance: LabStack) -> str:
    """Why the kept values cannot be forgotten now ("" when they can): an operation runs."""
    from apps.operations.services.labs import active_operation

    current = active_operation(instance.lab)
    return f"{current.get_kind_display()} is in progress." if current is not None else ""


def forget_kept(instance: LabStack, user) -> list[str]:
    """Forget the values the steps of ``instance`` kept, without a reset: a wrong
    token is fetched again at the next provisioning instead of skipping its
    steps (``skip_if_kept``). Returns the names forgotten. Refused (``ProvisionRefused``) while
    an operation runs on the lab: its result would write them back."""
    from apps.operations.services.labs import active_operation

    lab = instance.lab
    if user is not None and not has_access(user, lab, Access.WRITE):
        raise PermissionDenied("Write access to the lab is needed.")
    with transaction.atomic():
        Lab.objects.select_for_update().filter(pk=lab.pk).first()
        current = active_operation(lab)
        if current is not None:
            raise ProvisionRefused(f"{current.get_kind_display()} is in progress: try again after.")
        instance = LabStack.objects.select_for_update().get(pk=instance.pk)
        state = instance.get_provision_state()
        names = forgettable(state)
        if not names:
            return []
        dropped = {*names, KEY_DONE}
        instance.set_provision_state({k: v for k, v in state.items() if k not in dropped})
        instance.save(update_fields=["provision_state_encrypted", "updated_at"])
    logger.info("Lab %s: kept values of %s forgotten by %s: %s", lab.pk, instance.name, user, names)
    return names


def reset_blocker(instance: LabStack) -> str:
    """Why the instance cannot go back to its start state now ("" when it can)."""
    from apps.operations.services.labs import active_operation

    lab = instance.lab
    if lab.state not in RESETTABLE:
        return f"{lab.name} is {lab.get_state_display().lower()}."
    current = active_operation(lab)
    if current is not None:
        return f"{current.get_kind_display()} is in progress."
    host = Host.objects.get(pk=lab.host_id)
    if host.status != Host.Status.ONLINE:
        return f"Host {host.name} is {host.get_status_display().lower()}."
    return ""


#: What a step status is called for a reader.
STATUS_WORDS = {"ok": "done", "skipped": "already there", "failed": "failed"}
#: A detail longer than this (a command output) is not shown.
MAX_DETAIL = 40


def provisioned(instance: LabStack) -> dict[str, Any]:
    """Describe what the provisioning of ``instance`` did, for people: the steps of its last run
    with the routers they ran for, and the names (never the values) of what it kept.

    Taken from the result of the last ``tool.provision`` job, which holds no secret (the kept
    values are stripped from it), so it is readable by anyone who sees the panel.
    """
    last = last_run(instance)
    state = instance.get_provision_state()
    kept = sorted(
        key
        for key in state
        if key not in (KEY_PASSWORD, KEY_DONE) and not key.startswith(GENERATED_PREFIX)
    )
    groups: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    index: dict[str, dict[str, Any]] = {}
    for step in (last or {}).get("steps", []):
        name = step.get("name") or "Step"
        detail = step.get("detail") or ""
        entry = {
            "name": name,
            "index": str(step.get("index") or ""),
            "item": step.get("item") or "",
            "status": step.get("status", ""),
            "word": STATUS_WORDS.get(step.get("status", ""), step.get("status", "")),
            "detail": detail if len(detail) <= MAX_DETAIL else "",
            "message": detail if step.get("status") == "failed" else "",
        }
        group = index.get(name)
        if group is None:
            group = {"name": name, "entries": []}
            index[name] = group
            groups.append(group)
        group["entries"].append(entry)
        entries.append(entry)
    for group in groups:
        statuses = {e["status"] for e in group["entries"]}
        group["status"] = (
            "failed" if "failed" in statuses else "ok" if "ok" in statuses else "skipped"
        )
        group["word"] = STATUS_WORDS.get(group["status"], group["status"])
        # Done or already there: the "2/3" of a step in the stack panel of the map.
        group["ok_count"] = sum(1 for e in group["entries"] if e["status"] != "failed")
    counts = {status: sum(1 for g in groups if g["status"] == status) for status in STATUS_WORDS}
    failed = next((entry for entry in entries if entry["status"] == "failed"), None)
    return {
        "groups": groups,
        # Every step in the order it ran (a step per router: 4.1, 4.2...), for the Packs tab,
        # and the first that failed.
        "entries": entries,
        "failed_at": failed,
        "failed": [g for g in groups if g["status"] == "failed"],
        "counts": counts,
        "kept": kept,
        "done": is_provisioned(instance),
        "done_at": state.get(KEY_DONE, ""),
        "run": last,
    }
