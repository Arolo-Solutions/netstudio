"""JSON shapes of the public API and the MCP tools.

One function per object, so the REST answers and the ``structuredContent`` of the MCP tools are
the same. Secrets never appear: no registry or Git credential, no SSH private key, no
license text (a license shows as its file name), no token hash. A node login (user name and
password of the lab image) is shown, as the Access tab shows it.
"""

from django.core.exceptions import ObjectDoesNotExist
from django.urls import reverse
from django.utils import timezone

from apps.api.models import ApiToken
from apps.gitsync.services.urls import strip_userinfo
from apps.hosts.models import Host
from apps.hosts.services import active_enrollment_token
from apps.labs.models import Lab, LabShare, Node, NodeConfig, PortForward
from apps.labs.services.forwards import rule_access
from apps.labs.services.labs import HostChoice, share_name
from apps.operations.models import Operation
from apps.operations.services import active_operation
from apps.operations.services.activity import (
    log_lines,
    operation_steps,
    operation_title,
    operation_user_label,
)


def when(value) -> str | None:
    """Return a date and time as ISO 8601 (UTC), or None."""
    return value.isoformat() if value else None


def user_ref(user) -> dict | None:
    """Return ``{id, username, name}`` of a user, or None."""
    if user is None:
        return None
    return {"id": user.pk, "username": user.get_username(), "name": user.get_full_name()}


def lab_state(lab: Lab) -> str:
    """Return the state shown for ``lab``: ``unknown`` while its host is unreachable."""
    return "unknown" if lab.host_unreachable else lab.state


def lab_summary(lab: Lab, access: str | None = None) -> dict:
    """Return a lab as the lab list shows it."""
    return {
        "id": lab.pk,
        "name": lab.name,
        "description": lab.description,
        "tags": list(lab.tags or []),
        "state": lab_state(lab),
        "host": {"id": lab.host_id, "name": lab.host.name},
        "owner": user_ref(lab.owner),
        "access": access or getattr(lab, "api_access", None),
        "node_count": getattr(lab, "node_count", None),
        "topology_version": lab.topology_version,
        "updated_at": when(lab.updated_at),
        "url": reverse("labs:detail", args=[lab.pk]),
    }


def lab_detail(lab: Lab) -> dict:
    """Return a lab with its settings, nodes, links and the operation in progress."""
    nodes = list(lab.nodes.select_related("template").order_by("name", "id"))
    operation = active_operation(lab)
    data = lab_summary(lab)
    data["node_count"] = len(nodes)
    data.update(
        {
            "state_changed_at": when(lab.state_changed_at),
            "everyone_access": lab.everyone_access or None,
            "update_images_at_start": lab.update_images_at_start,
            "mgmt": {
                "network": lab.mgmt_external.docker_network if lab.is_external_mgmt else None,
                "subnet": lab.mgmt_subnet or None,
                "gateway": lab.mgmt_gateway or None,
                "outbound": lab.mgmt_outbound,
            },
            "last_started_at": when(lab.last_started_at),
            "pending_forward_changes": lab.pending_forward_changes,
            "operation": operation.pk if operation is not None else None,
            "git_linked": hasattr(lab, "git_remote"),
            "created_at": when(lab.created_at),
            "nodes": [node_summary(node) for node in nodes],
            "links": [link_row(link) for link in lab.links.select_related("a_node", "b_node")],
        }
    )
    return data


def node_summary(node: Node) -> dict:
    """Return a node as the Nodes tab lists it."""
    return {
        "id": node.pk,
        "name": node.name,
        "template": node.template.slug,
        "kind": node.template.kind,
        "category": node.template.category,
        "image": node.image_reference,
        "runtime_state": node.runtime_state,
        "mgmt_ipv4": node.mgmt_ipv4 or None,
    }


def link_row(link) -> dict:
    """Return a link with the names of its nodes."""
    return {
        "id": link.pk,
        "a": {"node": link.a_node.name, "node_id": link.a_node_id, "interface": link.a_interface},
        "b": {"node": link.b_node.name, "node_id": link.b_node_id, "interface": link.b_interface},
        "label": link.label,
        "mtu": link.mtu,
    }


def lab_live_state(lab: Lab) -> dict:
    """Return the live state of a lab: its state, ``ready`` (running, every node running, no
    operation in progress), the nodes per runtime state, each node with its runtime state and
    address, and the operation in progress (the map state)."""
    live = lab.is_deployed and not lab.host_unreachable
    operation = active_operation(lab)
    nodes = list(lab.nodes.select_related("template").order_by("name", "id"))
    counts: dict[str, int] = {}
    for node in nodes:
        key = node.runtime_state if live else "not_deployed"
        counts[key] = counts.get(key, 0) + 1
    state = lab_state(lab)
    return {
        # At the top for agents: the lab state, and ready once every node runs.
        "state": state,
        "ready": state == Lab.State.RUNNING
        and operation is None
        and bool(nodes)
        and counts.get("running", 0) == len(nodes),
        "node_counts": counts,
        "operation": operation.pk if operation is not None else None,
        "lab": {
            "id": lab.pk,
            "name": lab.name,
            "state": lab_state(lab),
            "live": live,
            "host": lab.host.name,
            "host_status": lab.host.status,
            "mgmt_subnet": lab.mgmt_subnet or None,
            "operation": operation.pk if operation is not None else None,
        },
        "nodes": [
            {
                **node_summary(node),
                "runtime_state": node.runtime_state if live else None,
                "runtime_seen_at": when(node.runtime_seen_at) if live else None,
            }
            for node in nodes
        ],
    }


def instance_row(instance, panel: dict | None) -> dict:
    """Return a stack instance of a lab with its provisioning panel (``panel`` None: its stack
    runs nothing). Never a secret: the account password and the token stay in the UI."""
    row = {
        "id": instance.pk,
        "name": instance.name,
        "stack": instance.stack.name,
        "provisioning": panel is not None,
    }
    if panel is None:
        return row
    last = panel["last"]
    row.update(
        {
            "provisioned": panel["done"],
            "provisioned_at": panel["done_at"] or None,
            "blocker": panel["blocker"] or None,
            "reset_blocker": panel["reset_blocker"] or None,
            "packs": panel["packs"],
            "settings": [
                {key: item[key] for key in ("name", "label", "default", "value", "effective")}
                for item in panel["settings"]
            ],
            "needs": [
                {"name": need["name"], "provisioned": need["provisioned"]}
                for need in panel["needs"]
            ],
            "last_run": None
            if last is None
            else {
                "operation": last["operation"].pk,
                "status": last["status"],
                "started_at": when(last["started_at"]),
                "finished_at": when(last["finished_at"]),
                "active": last["active"],
                "error": last["error"] or None,
                "steps": last["steps"],
            },
        }
    )
    return row


def read_outcome(outcome) -> dict:
    """Return where a read request stands: ``state`` (pending, done, failed), its data and its
    error. A file read keeps its content out (``download`` says how to take it)."""
    data = {key: value for key, value in outcome.data.items() if key != "content"}
    return {
        "operation": outcome.operation.pk,
        "state": outcome.state,
        "data": data,
        "error": outcome.error or None,
    }


def stack_row(row: dict) -> dict:
    """Return a stack (``stacks.stack_rows``) with where it is used. Never its
    default login password."""
    stack, usage = row["stack"], row["usage"]
    return {
        "id": stack.pk,
        "slug": stack.slug,
        "name": stack.name,
        "vendor": stack.vendor,
        "description": stack.description,
        "logo": stack.logo,
        "instance_name": stack.instance_name,
        "enabled": stack.enabled,
        "web": stack.web,
        "members": stack.members,
        "secret_names": list(stack.secrets or []),
        "settings": stack.instance_settings or [],
        "steps": len(stack.steps or []),
        "api": {
            "url": (stack.api or {}).get("url", ""),
            "insecure_tls": bool((stack.api or {}).get("insecure_tls")),
        },
        "login_username": (stack.login or {}).get("username", ""),
        "packs": list(stack.packs.order_by("stack_links__position").values_list("id", flat=True)),
        "used_by": {"instances": usage.instances, "labs": usage.labs},
    }


def lab_pack_row(row: dict) -> dict:
    """Return a pack of a lab (``lab_packs.version_rows``): its version and the instances it
    reaches with the steps of their section."""
    version = row["version"]
    return {
        "id": row["pack"].pk,
        "name": row["pack"].name,
        "git": row["git"],
        "ref": (row["pin"] or {}).get("ref") or None,
        "commit": version.commit if version is not None else None,
        "label": row["label"],
        "read": version is not None,
        "moved": row["moved"],
        "files": row["files"],
        "steps": row["steps"],
        "reaches": [
            {"instance": item["instance"].name, "steps": item["steps"]} for item in row["reached"]
        ],
        "left_out": [
            cell["instance"].name for cell in row["cells"] if cell["section"] and not cell["on"]
        ],
        "unused_sections": row["unused"],
    }


def pack_row(pack, *, files: bool = False) -> dict:
    """Return a pack; ``files`` adds the names and sizes of its files.
    ``sections``: the steps of its current version by stack slug; ``steps`` is the
    content of a pack written in NetStudio."""
    from apps.catalog.services.packs import current_version

    version = current_version(pack)
    data = {
        "id": pack.pk,
        "slug": pack.slug,
        "name": pack.name,
        "description": pack.description,
        "source": pack.source.name if pack.source_id else None,
        "folder": pack.folder if pack.source_id else None,
        "steps": pack.steps,
        "for_stacks": [{"id": stack.pk, "name": stack.name} for stack in pack.for_stacks.all()],
        "sections": version.all_sections if version is not None else {},
    }
    if files:
        data["files"] = [
            {"id": file.pk, "name": file.name, "size": file.size} for file in pack.files.all()
        ]
    return data


def pack_layout_rows(groups: dict, runs_on: list) -> dict:
    """Return how the files and steps of a pack fit together: the files grouped by the request
    that sends them, the files no step sends, and where it runs in each stack."""
    return {
        "groups": [
            {
                "verb": group["verb"],
                "path": group["path"],
                "steps": group["steps"],
                "files": [
                    {
                        "id": entry["file"].pk,
                        "name": entry["file"].name,
                        "step": entry["step"],
                        "label": entry["label"],
                    }
                    for entry in group["files"]
                ],
            }
            for group in groups["groups"]
        ],
        "unused": [{"id": file.pk, "name": file.name} for file in groups["unused"]],
        "runs_on": [
            {
                "stack": {"id": item["stack"].pk, "name": item["stack"].name},
                "applied": item["applied"],
                "start": item["start"],
                "end": item["end"],
            }
            for item in runs_on
        ],
    }


def stack_provisioning(rows: list) -> list[dict]:
    """Return the last provisioning of each instance of a stack."""
    out = []
    for row in rows:
        run, failed = row["run"], row["failed"]
        out.append(
            {
                "instance": row["instance"].name,
                "lab": {"id": row["instance"].lab_id, "name": row["instance"].lab.name},
                "status": run["status"] if run else None,
                "operation": run["operation"].pk if run else None,
                "finished_at": when(run["finished_at"]) if run else None,
                "failed_step": failed,
            }
        )
    return out


def source_row(source) -> dict:
    """Return a Git source of packs. No credential: the URL loses its user info, the token and
    the private key are never returned (``has_token`` says a token is stored; the public key is
    public)."""
    from apps.gitsync.services.keys import host_fingerprint

    fingerprint, kind = host_fingerprint(source.host_key) if source.host_key else ("", "")
    return {
        "id": source.pk,
        "name": source.name,
        "url": strip_userinfo(source.url),
        "default_ref": source.default_ref,
        "auth": source.auth,
        "username": source.username or None,
        "has_token": source.auth == source.Auth.HTTPS_TOKEN and source.has_secret,
        "ssh_public_key": source.ssh_public_key or None,
        "host_key": {"fingerprint": fingerprint, "type": kind or None} if fingerprint else None,
        "host_key_pending": bool(source.host_key_pending),
        "fetched_at": when(source.fetched_at),
        "last_error": source.last_error or None,
        "packs": source.packs.count(),
    }


def forward_row(rule: PortForward, address: str, gateways: dict | None = None) -> dict:
    """Return a port forward rule with its ready-to-copy access string, whether it is
    a web app and its lab gateway address and state (``gateways`` from
    ``gateway.services.display.lab_gateways``; null when not web or the gateway is off)."""
    gateway = (gateways or {}).get(rule.pk)
    return {
        "id": rule.pk,
        "node": rule.node.name,
        "node_id": rule.node_id,
        "node_port": rule.node_port,
        "protocol": rule.protocol,
        "host_port": rule.host_port,
        "description": rule.description,
        "status": rule.status,
        "access": rule_access(rule, address) if rule.host_port else None,
        "web": rule.web,
        "gateway": {"url": gateway.url, "state": gateway.state} if gateway else None,
    }


def lab_access(lab: Lab) -> dict:
    """Return the Access tab: host address, rules with their access strings, node logins."""
    from apps.gateway.services.display import lab_gateways

    address = lab.host.shown_address
    gateways = lab_gateways(lab)
    rules = (
        lab.port_forwards.select_related("node", "node__template")
        .prefetch_related("node__template__services")
        .order_by("node__name", "node_port", "protocol")
    )
    nodes = lab.nodes.select_related("template").order_by("name")
    return {
        "host": {"name": lab.host.name, "address": address},
        "forwards": [forward_row(rule, address, gateways) for rule in rules],
        "logins": [
            {"node": node.name, "template": node.template.name, "login": node.login_hint or None}
            for node in nodes
        ],
        "pending_changes": lab.pending_forward_changes,
    }


def config_row(config: NodeConfig, *, content: bool = False) -> dict:
    """Return a saved configuration version; ``content`` adds its text."""
    data = {
        "id": config.pk,
        "node": config.node.name,
        "version": config.version,
        "origin": config.origin,
        "comment": config.comment,
        "pinned": config.pinned,
        "sha256": config.sha256,
        "archive": bool(config.file),
        "created_by": user_ref(config.created_by),
        "git_commit": config.git_commit or None,
        "created_at": when(config.created_at),
    }
    if content:
        from apps.labs.services.configs import config_text

        data["content"] = config_text(config)
    return data


def share_row(share: LabShare) -> dict:
    """Return a share of a lab: ``user:<id>`` or ``team:<id>`` and its access."""
    target = f"team:{share.team_id}" if share.team_id else f"user:{share.user_id}"
    return {"id": share.pk, "target": target, "name": share_name(share), "access": share.access}


def host_choice(choice: HostChoice) -> dict:
    """Return a host as the new lab dialog offers it (any role that creates labs)."""
    host = choice.host
    return {
        "id": host.pk,
        "name": host.name,
        "status": host.status,
        "address": host.shown_address,
        "accepts_labs": choice.open,
        "deployed_labs": choice.deployed,
        "external_networks": [
            {"id": net.pk, "docker_network": net.docker_network, "subnet": net.subnet}
            for net in host.external_networks.order_by("docker_network")
        ],
    }


def host_detail(choice: HostChoice) -> dict:
    """Return a host as its page shows it (administrators): versions, facts, labs found."""
    host: Host = choice.host
    data = host_choice(choice)
    data.update(
        {
            "description": host.description,
            "maintenance": host.maintenance,
            "last_seen_at": when(host.last_seen_at),
            "daemon_version": host.daemon_version or None,
            "docker_version": host.docker_version or None,
            "clab_version": host.clab_version or None,
            "port_range": host.port_range,
            "mgmt_pool": host.mgmt_pool,
            "mgmt_prefix_len": host.mgmt_prefix_len,
            "facts": host.facts or {},
            "error": host.error_message or None,
            "settings": host_settings_row(host),
            "daemon": host_daemon(host),
            "unmanaged_labs": [
                {
                    "name": row.name,
                    "nodes": len(row.nodes or []),
                    "network": row.network or None,
                    "subnet": row.subnet or None,
                    "managed_as": row.managed_as_id,
                }
                for row in host.unmanaged_labs.order_by("name")
            ],
        }
    )
    return data


def host_settings_row(host: Host) -> dict:
    """Return the settings of a host as ``PATCH /hosts/<id>`` takes them."""
    return {
        "name": host.name,
        "description": host.description,
        "address": host.address,
        "public_address": host.public_address or None,
        "port_range": host.port_range,
        "mgmt_pool": host.mgmt_pool,
        "note": host.note,
    }


def host_daemon(host: Host) -> dict:
    """Return the daemon of a host as its Daemon tab shows it, without any secret: when it
    enrolled, whether its credential is revoked, and until when the unused enrollment token
    works (never the token: NetStudio keeps its hash only)."""
    try:
        credential = host.daemon_credential
    except ObjectDoesNotExist:
        credential = None
    token = active_enrollment_token(host)
    return {
        "enrolled": host.active_credential is not None,
        "enrolled_at": when(credential.issued_at) if credential else None,
        "revoked_at": when(credential.revoked_at) if credential else None,
        "last_used_at": when(credential.last_used_at) if credential else None,
        "enrollment_token_expires_at": when(token.expires_at) if token else None,
        "update_available": host.daemon_update_available,
        "below_minimum": host.daemon_below_minimum,
    }


def operation_row(operation: Operation, *, log: bool = False, log_tail: int = 200) -> dict:
    """Return an operation: kind, status, steps; ``log`` adds its last log lines."""
    data = {
        "id": operation.pk,
        "kind": operation.kind,
        "title": operation_title(operation),
        "status": operation.status,
        "active": operation.is_active,
        "lab": {"id": operation.lab_id, "name": operation.lab_name} if operation.lab_name else None,
        "host": operation.host_name or None,
        "image": operation.image_reference or None,
        "user": operation_user_label(operation),
        "api_token": operation.api_token_name or None,
        "summary": operation.summary,
        "created_at": when(operation.created_at),
        "started_at": when(operation.started_at),
        "finished_at": when(operation.finished_at),
        "steps": [
            {"number": step.number, "label": step.label, "state": step.state}
            for step in operation_steps(operation)
        ],
    }
    if log:
        lines = log_lines(operation.log)
        data["log"] = [
            {"time": when(line.time), "level": line.level, "text": line.text}
            for line in (lines[-log_tail:] if log_tail > 0 else [])
        ]
        data["log_truncated"] = len(lines) > max(log_tail, 0)
    return data


def exec_outputs(operation: Operation) -> list[dict]:
    """The answer of each node of a finished Run command (secrets masked by the daemon)."""
    from apps.operations.models import Job
    from apps.operations.services.node_exec import outputs

    job = operation.jobs.filter(type=Job.Type.NODE_EXEC).first()
    if job is None:
        return []
    return [
        {"node": o.node, "ok": o.ok, "output": o.output, "error": o.error, "seconds": o.seconds}
        for o in outputs(job)
    ]


def token_row(token: ApiToken, *, with_user: bool = False) -> dict:
    """Return a token as its lists show it: never the token itself nor its hash."""
    data = {
        "id": token.pk,
        "name": token.name,
        "prefix": token.prefix,
        "scope": token.scope,
        "status": token.status,
        "expires_at": when(token.expires_at),
        "last_used_at": when(token.last_used_at),
        "last_used_ip": token.last_used_ip,
        "created_at": when(token.created_at),
    }
    if with_user:
        data["user"] = user_ref(token.user)
    return data


def now_iso() -> str:
    """Return the current time, ISO 8601."""
    return timezone.now().isoformat()
