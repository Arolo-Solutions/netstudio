"""Tools of the MCP server: the public API with agent-friendly names.

Each tool is one action of ``apps.api.services.actions``, so it sees and does exactly what
the API (and the UI) lets its user. ``writes`` tools change something: a ``read`` token is
refused before they run (and again by the action). The annotations tell the client what a
tool changes: ``readOnlyHint``, ``destructiveHint`` (removes or stops something),
``idempotentHint``.
"""

from django.conf import settings
from django.utils.module_loading import import_string

from apps.api.mcp.account_tools import ACCOUNT_TOOLS
from apps.api.mcp.base import EXPECTED, LAB_ID, NODE, STRINGS, Tool
from apps.api.mcp.base import page as _page
from apps.api.mcp.build_tools import BUILD_TOOLS
from apps.api.mcp.git_tools import GIT_LINK_TOOLS
from apps.api.mcp.host_tools import HOST_TOOLS
from apps.api.mcp.image_tools import IMAGE_TOOLS
from apps.api.mcp.pack_source_tools import PACK_SOURCE_TOOLS
from apps.api.mcp.template_tools import TEMPLATE_TOOLS
from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.actions import access as access_actions
from apps.api.services.actions import (
    configs,
    git,
    images,
    instances,
    lifecycle,
    packs,
    reads,
    shares,
    topology,
)
from apps.api.services.actions import hosts as host_actions
from apps.api.services.actions import labs as lab_actions
from apps.api.services.actions import templates as template_actions
from apps.api.services.actions.me import me
from apps.api.services.actions.server_settings import get_settings
from apps.api.services.actions.ssh import get_ssh_config
from apps.api.services.errors import BadRequest
from apps.api.views.base import MAX_PAGE_SIZE


def _list_labs(caller: Caller, args: dict) -> dict:
    """Run ``list_labs``: the filters of the lab list and of ``GET /labs``."""
    keys = ("scope", "q", "host", "state", "owner", "team", "tag")
    query = {key: str(args[key]) for key in keys if args.get(key)}
    labs, row = lab_actions.list_labs(caller, query)
    return _page(args, labs, row)


def _clab_yaml(caller: Caller, args: dict) -> dict:
    """Run ``get_clab_yaml``."""
    name, text = lab_actions.clab_yaml(caller, args.get("lab_id"))
    return {"name": f"{name}.clab.yml", "content": text}


def _lab_operations(caller: Caller, args: dict) -> dict:
    """Run ``list_lab_operations``: one page of the activity of a lab, newest first."""
    rows = lifecycle.lab_operation_rows(caller, args.get("lab_id"))
    return _page(args, rows, serialize.operation_row)


def _list_operations(caller: Caller, args: dict) -> dict:
    """Run ``list_operations``: one page of the Activity page, its filters applied."""
    rows = lifecycle.activity_rows(caller, args)
    return _page(args, rows, serialize.operation_row)


def _lab_metrics(caller: Caller, args: dict) -> dict:
    """Run ``get_lab_metrics``."""
    query = {key: args[key] for key in ("range", "from", "to") if args.get(key)}
    return lab_actions.metrics(caller, args.get("lab_id"), query)


def _get_node_config(caller: Caller, args: dict) -> dict:
    """Run ``get_node_config`` (and ``node_config`` ``get``): the versions of every node, or one
    version of a node with its text."""
    lab_id = args.get("lab_id")
    if not args.get("node"):
        return configs.list_configs(caller, lab_id)
    return configs.get_config(caller, lab_id, args["node"], args.get("version") or "latest")


def _node_config(caller: Caller, args: dict) -> dict:
    """Run ``node_config``: get a version, upload a new one, or extract now."""
    action = args.get("action") or "get"
    lab_id = args.get("lab_id")
    if action == "get":
        return _get_node_config(caller, args)
    if action == "upload":
        data = {"content": args.get("content"), "comment": args.get("comment") or ""}
        return configs.upload_config(caller, lab_id, args.get("node"), data)
    if action == "extract":
        data = {"node": args.get("node"), "comment": args.get("comment") or ""}
        return configs.extract(caller, lab_id, data)
    raise BadRequest("action must be get, upload or extract.")


def _node_action(caller: Caller, args: dict) -> dict:
    """Run ``node_action``: restart, stop or start one node."""
    return lifecycle.node_action(
        caller, args.get("lab_id"), args.get("node"), args.get("action"), args
    )


def _node_exec(caller: Caller, args: dict) -> dict:
    """Run ``node_exec``: queue the commands, then wait for their outputs (``wait`` s)."""
    wait = args.get("wait", 15)
    if not isinstance(wait, int | float) or isinstance(wait, bool):
        raise BadRequest("wait must be a number of seconds.")
    started = lifecycle.exec_nodes(caller, args.get("lab_id"), args)
    return lifecycle.wait_operation(caller, started["operation"]["id"], wait)


def _discard_forwards(caller: Caller, args: dict) -> dict:
    """Run ``discard_forwards``: one rule, or every pending rule change."""
    if args.get("forward_id") is None:
        return access_actions.discard_forwards(caller, args.get("lab_id"))
    return access_actions.discard_forward(caller, args.get("lab_id"), args["forward_id"])


def _manage_config(caller: Caller, args: dict) -> dict:
    """Run ``manage_config``: change a saved version or the startup choice."""
    lab_id, node = args.get("lab_id"), args.get("node")
    version = args.get("version") or "latest"
    match args.get("action"):
        case "pin":
            return configs.pin_config(caller, lab_id, node, version, {"pinned": True})
        case "unpin":
            return configs.pin_config(caller, lab_id, node, version, {"pinned": False})
        case "delete":
            return configs.delete_config(caller, lab_id, node, version)
        case "ascii_copy":
            return configs.ascii_copy(caller, lab_id, node, version)
        case "set_startup":
            return configs.set_startup(caller, lab_id, node, {"startup": args.get("startup")})
        case "reset_startup":
            return configs.reset_startup(caller, lab_id)
    raise BadRequest("action must be pin, unpin, delete, ascii_copy, set_startup or reset_startup.")


def _instance_action(caller: Caller, args: dict) -> dict:
    """Run ``instance_action``: provision, reset, forget and settings of an instance."""
    lab_id, instance = args.get("lab_id"), args.get("instance")
    match args.get("action"):
        case "provision":
            return instances.provision(caller, lab_id, instance)
        case "reset":
            return instances.reset(caller, lab_id, instance)
        case "forget":
            return instances.forget(caller, lab_id, instance)
        case "set_settings":
            return instances.set_settings(caller, lab_id, instance, {"values": args.get("values")})
    raise BadRequest("action must be provision, reset, forget or set_settings.")


def _lab_packs(caller: Caller, args: dict) -> dict:
    """Run ``lab_packs``: list or change the packs of a lab."""
    lab_id, action = args.get("lab_id"), args.get("action") or "list"
    match action:
        case "list":
            return instances.lab_packs(caller, lab_id)
        case "set":
            if "packs" not in args:
                raise BadRequest("set needs packs: a list of pack ids.")
            return instances.set_lab_packs(caller, lab_id, {"packs": args["packs"]})
        case "refs":
            return instances.pack_refs(caller, lab_id, args.get("pack_id"))
        case "apply":
            return instances.apply_lab_packs(caller, lab_id)
        case "add" | "remove" | "up" | "down" | "include" | "exclude" | "pin" | "update":
            return instances.lab_pack_action(caller, lab_id, args.get("pack_id"), action, args)
    raise BadRequest(
        "action must be list, set, add, remove, up, down, include, exclude, pin, update, refs"
        " or apply."
    )


def _read(caller: Caller, args: dict, start: dict, kind: str) -> dict:
    """Return a read request with where it stands, waiting ``wait`` seconds (15 by default)."""
    wait = args.get("wait", 15)
    return reads.result(caller, args.get("lab_id"), start["operation"], kind, wait=wait)


def _node_logs(caller: Caller, args: dict) -> dict:
    """Run ``node_logs``."""
    start = reads.logs(caller, args.get("lab_id"), args.get("node"), args)
    return _read(caller, args, start, "logs")


def _volume_files(caller: Caller, args: dict) -> dict:
    """Run ``volume_files``."""
    start = reads.volume(
        caller, args.get("lab_id"), args.get("volume_id"), args, file=bool(args.get("file"))
    )
    return _read(caller, args, start, "volume")


def _stacks(caller: Caller, args: dict) -> dict:
    """Run ``list_stacks``: one stack by id, or the stacks (``q``, ``state``)."""
    if args.get("stack_id") is not None:
        return packs.get_stack(caller, args["stack_id"])
    return packs.list_stacks(caller, args.get("q") or "", args.get("state") or "")


def _list_packs(caller: Caller, args: dict) -> dict:
    """Run ``list_packs``: one pack by id (with its files), or the packs."""
    if args.get("pack_id") is not None:
        return packs.get_pack(caller, args["pack_id"])
    return packs.list_packs(caller, args.get("stack") or "")


def _pack_file(caller: Caller, args: dict) -> dict:
    """Run ``pack_file``: add or replace a file of a pack, remove one, or read one as text."""
    pack_id = args.get("pack_id")
    match args.get("action"):
        case "put":
            return packs.put_pack_file(caller, pack_id, args)
        case "delete":
            return packs.delete_pack_file(caller, pack_id, args.get("file_id"))
        case "read":
            name, data = packs.get_pack_file(caller, pack_id, args.get("file_id"))
            try:
                return {"name": name, "size": len(data), "content": data.decode()}
            except UnicodeDecodeError:
                raise BadRequest(
                    f"{name} is not text ({len(data)} bytes): use the REST download."
                ) from None
    raise BadRequest("action must be put, delete or read.")


def _pack_git(caller: Caller, args: dict) -> dict:
    """Run ``pack_source``: the Git sources of packs, and the packs read from them."""
    source = args.get("source_id")
    match args.get("action"):
        case "list":
            return packs.list_sources(caller)
        case "refresh":
            return packs.refresh_source(caller, source)
        case "folders":
            return packs.source_folders(caller, source, args.get("ref") or "")
        case "add_pack":
            return packs.add_source_pack(caller, source, args)
        case "delete":
            return packs.delete_source(caller, source)
        case "read_version":
            return packs.read_pack_version(caller, args.get("pack_id"), args)
        case "move_to_git":
            return packs.move_pack_to_git(
                caller, args.get("pack_id"), {"source": source, "folder": args.get("folder")}
            )
    raise BadRequest(
        "action must be list, refresh, folders, add_pack, delete, read_version or move_to_git."
    )


TOOLS: tuple[Tool, ...] = (
    Tool(
        "list_labs",
        "List labs",
        "List the labs you can open, with their state, host and your access. Filters: scope"
        " (all, mine, shared), q (name contains), host (id, list_hosts), state, owner (user"
        " id), team (team id), tag.",
        {
            "scope": {"enum": ["all", "mine", "shared"]},
            "q": {"type": "string"},
            "host": {"type": "integer", "description": "Host id (list_hosts)."},
            "state": {"type": "string"},
            "owner": {"type": "integer", "description": "User id of the owner."},
            "team": {"type": "integer", "description": "Team id: labs shared with the team."},
            "tag": {"type": "string"},
            "page": {"type": "integer", "minimum": 1},
            "page_size": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
        },
        _list_labs,
    ),
    Tool(
        "get_lab",
        "Get a lab",
        "Read one lab: settings, nodes (with runtime state and management address), links and"
        " the operation in progress.",
        {"lab_id": LAB_ID},
        lambda caller, args: lab_actions.get_lab(caller, args.get("lab_id")),
        required=("lab_id",),
    ),
    Tool(
        "create_lab",
        "Create a lab",
        "Create an empty draft lab on a host (list_hosts). Changes: a new lab you own."
        " host left out or auto: NetStudio picks an online host with the"
        " most free disk. Optional: share it with everyone (everyone_access"
        " read|write|admin) or with users and teams (shared_with: user:<id>, team:<id>).",
        {
            "name": {"type": "string"},
            "host": {
                "type": ["integer", "string"],
                "description": "Host id or name; auto or left out: the host NetStudio picks.",
            },
            "description": {"type": "string"},
            "tags": STRINGS,
            "everyone_access": {"enum": ["", "read", "write", "admin"]},
            "shared_with": STRINGS,
            "share_access": {"enum": ["read", "write", "admin"]},
            "mgmt_network": {
                "type": ["integer", "string"],
                "description": "isolated (default) or an external network id of the host.",
            },
        },
        lab_actions.create,
        required=("name",),
        writes=True,
    ),
    Tool(
        "update_lab",
        "Change a lab",
        "Change the settings of a lab (write access), as its Settings tab: name, description,"
        " tags, update_images_at_start, and while the lab is stopped or a draft its management"
        " network (mgmt_network: isolated or an external network id of the host) and"
        " mgmt_outbound. Arguments left out keep their value; nothing is saved when one is"
        " refused.",
        {
            "lab_id": LAB_ID,
            "name": {"type": "string"},
            "description": {"type": "string"},
            "tags": STRINGS,
            "update_images_at_start": {"type": "boolean"},
            "mgmt_network": {
                "type": ["integer", "string"],
                "description": "isolated or an external network id of the host.",
            },
            "mgmt_outbound": {"type": "boolean"},
        },
        lambda caller, args: lab_actions.update(
            caller, args.get("lab_id"), {k: v for k, v in args.items() if k != "lab_id"}
        ),
        required=("lab_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "get_clab_yaml",
        "Get the containerlab file",
        "Read the .clab.yml NetStudio generates for a lab (read access): what containerlab"
        " deploys on the host. Also the resource netstudio://labs/<id>/clab.yml.",
        {"lab_id": LAB_ID},
        _clab_yaml,
        required=("lab_id",),
    ),
    Tool(
        "list_lab_operations",
        "Activity of a lab",
        "List the operations of a lab, newest first (its Activity tab): kind, status, who, when"
        " and steps. wait_operation or the REST GET /operations/<id> give the log of one.",
        {
            "lab_id": LAB_ID,
            "page": {"type": "integer", "minimum": 1},
            "page_size": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
        },
        _lab_operations,
        required=("lab_id",),
    ),
    Tool(
        "get_shares",
        "Shares of a lab",
        "Read who opens a lab (read access): everyone_access (read, write, admin or null) and"
        " the user and team shares, each with its target (user:<id>, team:<id>) and access.",
        {"lab_id": LAB_ID},
        lambda caller, args: shares.get(caller, args.get("lab_id")),
        required=("lab_id",),
    ),
    Tool(
        "set_shares",
        "Replace the shares of a lab",
        "Replace who opens a lab (admin access on the lab), as PUT /labs/<id>/shares:"
        " everyone_access (read, write, admin, or null for the listed users and teams only) and"
        " shares ([{target: user:<id> or team:<id>, access: read|write|admin}]). Shares left out"
        " are removed; all or nothing. Read get_shares first to keep the others.",
        {
            "lab_id": LAB_ID,
            "everyone_access": {"enum": [None, "read", "write", "admin"]},
            "shares": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "access": {"enum": ["read", "write", "admin"]},
                    },
                    "required": ["target", "access"],
                    "additionalProperties": False,
                },
            },
        },
        lambda caller, args: shares.put(
            caller, args.get("lab_id"), {k: v for k, v in args.items() if k != "lab_id"}
        ),
        required=("lab_id",),
        writes=True,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "add_share",
        "Share a lab",
        "Share a lab with a user or a team (admin access on the lab), as Add of the Shares"
        " panel: target user:<id> or team:<id>, access read, write or admin. Returns the share"
        " and the shares of the lab.",
        {
            "lab_id": LAB_ID,
            "target": {"type": "string", "description": "user:<id> or team:<id>."},
            "access": {"enum": ["read", "write", "admin"]},
        },
        lambda caller, args: shares.add(caller, args.get("lab_id"), args),
        required=("lab_id", "target", "access"),
        writes=True,
    ),
    Tool(
        "set_share_access",
        "Change a share",
        "Change the access one share of a lab gives (admin access on the lab): share_id"
        " (get_shares), access read, write or admin.",
        {
            "lab_id": LAB_ID,
            "share_id": {"type": "integer", "description": "Share id (get_shares)."},
            "access": {"enum": ["read", "write", "admin"]},
        },
        lambda caller, args: shares.set_access(
            caller, args.get("lab_id"), args.get("share_id"), args
        ),
        required=("lab_id", "share_id", "access"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "remove_share",
        "Remove a share",
        "Remove one share of a lab (admin access on the lab): share_id (get_shares). Its user"
        " or team no longer opens the lab, unless another share or the Everyone access lets it.",
        {"lab_id": LAB_ID, "share_id": {"type": "integer", "description": "Share id."}},
        lambda caller, args: shares.remove(caller, args.get("lab_id"), args.get("share_id")),
        required=("lab_id", "share_id"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "set_everyone_access",
        "Open a lab to everyone",
        "Open a lab to every user at everyone_access (read, write or admin), or to the listed"
        " users and teams only (null), as the Everyone choice of the Shares panel (admin access"
        " on the lab). The user and team shares stay.",
        {"lab_id": LAB_ID, "everyone_access": {"enum": [None, "read", "write", "admin"]}},
        lambda caller, args: shares.set_everyone(caller, args.get("lab_id"), args),
        required=("lab_id", "everyone_access"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "get_lab_metrics",
        "Lab metrics",
        "Read the CPU (% of one core) and memory (bytes) of the nodes of a lab over a range,"
        " summed and per node, as the charts of the lab page: range 1h (default), 24h, 7d, or"
        " custom with from and to (ISO 8601). Each series is a list of [ms since the epoch,"
        " value].",
        {
            "lab_id": LAB_ID,
            "range": {"enum": ["1h", "24h", "7d", "custom"]},
            "from": {"type": "string", "description": "custom: start, ISO 8601."},
            "to": {"type": "string", "description": "custom: end, ISO 8601."},
        },
        _lab_metrics,
        required=("lab_id",),
    ),
    Tool(
        "list_operations",
        "Activity",
        "Administrators: list the operations on every lab, host and image, newest first, as"
        " the Activity page. Filters: q (lab, host, image, user or summary contains), target"
        " (lab, host, image), kind, result (success, failed, running, cancelled), user (an id"
        " or system), period (7, 30 days or all; default 7).",
        {
            "q": {"type": "string"},
            "target": {"enum": ["lab", "host", "image"]},
            "kind": {"type": "string"},
            "result": {"enum": ["success", "failed", "running", "cancelled"]},
            "user": {"type": "string", "description": "A user id, or system."},
            "period": {"enum": ["7", "30", "all"]},
            "page": {"type": "integer", "minimum": 1},
            "page_size": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
        },
        _list_operations,
    ),
    Tool(
        "import_lab",
        "Import a lab",
        "Create a draft lab from a containerlab topology: the .clab.yml text, or a zip"
        " (base64) holding it and its startup configurations; or import it into a lab you can"
        " edit (replace), as the Import of the lab menu: a draft or stopped lab takes any file,"
        " a running one only port forward and configuration changes. dry_run (with replace):"
        " what the file would change (nodes, links, forwards, configurations, needs_stop),"
        " nothing written. Changes: a new lab you own, or that lab.",
        {
            "text": {"type": "string", "description": ".clab.yml text (1 MB at most)."},
            "zip_base64": {
                "type": "string",
                "description": "A zip, base64: about 10 MB at most through MCP (the MCP"
                " message is 16 MB at most); larger zips: POST /api/v1/labs/import multipart.",
            },
            "name": {"type": "string", "description": "Lab name; default: name: of the file."},
            "host": {"type": ["integer", "string"], "description": "Host id or name (a new lab)."},
            "mgmt_network": {"type": ["integer", "string"]},
            "replace": {
                "type": "integer",
                "description": "Id of the lab whose topology the file replaces:"
                " it keeps its name, host, subnet, Git link and shares; nodes of the same name"
                " keep their saved versions and host ports; the others are deleted.",
            },
            "dry_run": {
                "type": "boolean",
                "description": "With replace: answer what the file would change, write nothing.",
            },
        },
        lambda caller, args: lab_actions.import_(caller, args),
        writes=True,
    ),
    Tool(
        "duplicate_lab",
        "Duplicate a lab",
        "Copy a lab (topology, configurations) as a new draft lab you own, on the same host or"
        " another one. Needs write access to the lab. Changes: a new lab.",
        {
            "lab_id": LAB_ID,
            "name": {"type": "string", "description": "Default: the proposed copy name."},
            "host": {"type": ["integer", "string"], "description": "Default: the same host."},
        },
        lambda caller, args: lab_actions.duplicate(caller, args.get("lab_id"), args),
        required=("lab_id",),
        writes=True,
    ),
    Tool(
        "delete_lab",
        "Delete a lab",
        "Delete a stopped or draft lab with its configurations, files and volumes on the host"
        " (admin access on the lab). Destructive, cannot be undone. Returns the operation;"
        " deleted true when it is already gone, else it waits for the host. forget (host not"
        " online only): delete it now without its host; what is left there is listed in the"
        " activity.",
        {"lab_id": LAB_ID, "forget": {"type": "boolean"}},
        lambda caller, args: lab_actions.delete(
            caller, args.get("lab_id"), forget=bool(args.get("forget"))
        ),
        required=("lab_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "get_topology",
        "Get the topology",
        "Read the stored topology of a lab in the studio payload format (nodes, links,"
        " forwards, layout) with its topology_version.",
        {"lab_id": LAB_ID},
        lambda caller, args: topology.get(caller, args.get("lab_id")),
        required=("lab_id",),
    ),
    Tool(
        "save_topology",
        "Save the topology",
        "Replace the topology of a lab with a payload in the studio format, as PUT"
        " /labs/<id>/topology and the studio Save: take get_topology, change it, send it back"
        " with its expected_version (conflict when someone saved since). Nodes, links, stack"
        " instances, forwards and volumes left out are removed. A deployed lab takes forward"
        " changes only (read_only otherwise); a blocking error saves nothing (invalid, with the"
        " issues). Returns the new topology_version, the row ids of the new elements, the"
        " stored topology, errors, warnings and summary.",
        {
            "lab_id": LAB_ID,
            "topology": {
                "type": "object",
                "description": "The payload of get_topology, changed, with expected_version.",
            },
        },
        lambda caller, args: topology.save(caller, args.get("lab_id"), args.get("topology")),
        required=("lab_id", "topology"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "add_node",
        "Add a node",
        "Add a node of a template (list_templates) to a draft or stopped lab, with the"
        " template defaults (image, CPU, memory, port forwards, volumes). Changes the"
        " topology (version checked). Name defaults to r1, fw1, app1...",
        {
            "lab_id": LAB_ID,
            "template": {"type": "string", "description": "Template slug."},
            "name": {"type": "string"},
            "image": {"type": "string", "description": "Image reference; default: template's."},
            "cpu": {"type": "number"},
            "memory_mb": {"type": "integer"},
            "env": {"type": "object", "additionalProperties": {"type": "string"}},
            "mgmt_mode": {"enum": ["auto", "fixed"]},
            "mgmt_ipv4": {"type": ["string", "null"]},
            "x": {"type": "number"},
            "y": {"type": "number"},
            "expected_version": EXPECTED,
        },
        lambda caller, args: topology.add_node(caller, args.get("lab_id"), args),
        required=("lab_id", "template"),
        writes=True,
    ),
    Tool(
        "remove_node",
        "Remove a node",
        "Remove a node from a draft or stopped lab, with its links, port forwards and"
        " volumes. Destructive: its saved configurations go with it.",
        {"lab_id": LAB_ID, "node": NODE, "expected_version": EXPECTED},
        lambda caller, args: topology.remove_node(caller, args.get("lab_id"), args),
        required=("lab_id", "node"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "add_instance",
        "Add a stack instance",
        "Drop an instance of an enabled stack (list_stacks) in a draft or stopped lab, as the"
        " studio does: its members are nodes, the web member named name (the stack's instance"
        " name by default), the others name-member. Provision it after the start"
        " (instance_action).",
        {
            "lab_id": LAB_ID,
            "stack": {"type": "string", "description": "Slug or id of the stack."},
            "name": {"type": "string"},
            "expected_version": EXPECTED,
        },
        lambda caller, args: topology.add_instance(caller, args.get("lab_id"), args),
        required=("lab_id", "stack"),
        writes=True,
    ),
    Tool(
        "remove_instance",
        "Remove a stack instance",
        "Remove a stack instance (name or id) from a draft or stopped lab with its members, their"
        " links, port forwards and volumes. Destructive: their saved configurations and the"
        " values its provisioning kept go with it.",
        {
            "lab_id": LAB_ID,
            "instance": {"type": "string", "description": "Name or id (list_instances)."},
            "expected_version": EXPECTED,
        },
        lambda caller, args: topology.remove_instance(caller, args.get("lab_id"), args),
        required=("lab_id", "instance"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "add_link",
        "Add a link",
        "Link two nodes of a draft or stopped lab. Each interface defaults to the first free"
        " data interface of its node.",
        {
            "lab_id": LAB_ID,
            "a_node": NODE,
            "b_node": NODE,
            "a_interface": {"type": "string"},
            "b_interface": {"type": "string"},
            "mtu": {"type": ["integer", "null"]},
            "label": {"type": "string"},
            "expected_version": EXPECTED,
        },
        lambda caller, args: topology.add_link(caller, args.get("lab_id"), args),
        required=("lab_id", "a_node", "b_node"),
        writes=True,
    ),
    Tool(
        "remove_link",
        "Remove a link",
        "Remove a link of a draft or stopped lab, given by its id or by its two nodes (and"
        " interfaces when several links join them).",
        {
            "lab_id": LAB_ID,
            "link": {"type": ["integer", "string"]},
            "a_node": NODE,
            "b_node": NODE,
            "a_interface": {"type": "string"},
            "b_interface": {"type": "string"},
            "expected_version": EXPECTED,
        },
        lambda caller, args: topology.remove_link(caller, args.get("lab_id"), args),
        required=("lab_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "set_node",
        "Change a node",
        "Change fields of a node of a draft or stopped lab: name, image, label, cpu,"
        " memory_mb, env, exec, type, credentials, entrypoint, cmd, startup_delay, stages,"
        " enforce_startup_config, suppress_startup_config, advanced, startup_choice"
        " (latest, version, template, none), startup_version, mgmt_on, mgmt_mode, mgmt_ipv4,"
        " x, y. The server validates the result.",
        {
            "lab_id": LAB_ID,
            "node": NODE,
            "fields": {"type": "object", "description": "Field names and their new values."},
            "expected_version": EXPECTED,
        },
        lambda caller, args: topology.set_node(caller, args.get("lab_id"), args),
        required=("lab_id", "node", "fields"),
        writes=True,
    ),
    Tool(
        "validate_lab",
        "Validate a lab",
        "Check the stored topology of a lab (or a topology payload) as the studio does:"
        " errors block the start, warnings do not. Writes nothing.",
        {"lab_id": LAB_ID, "topology": {"type": "object", "description": "Optional payload."}},
        lambda caller, args: topology.check(caller, args.get("lab_id"), args.get("topology")),
        required=("lab_id",),
        idempotent=True,
    ),
    Tool(
        "start_lab",
        "Start a lab",
        "Start a lab on its host: images are transferred, the lab is deployed. Returns the"
        " operation: follow it with wait_operation.",
        {
            "lab_id": LAB_ID,
            "update_images": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "References to pull first; null follows the lab setting.",
            },
        },
        lambda caller, args: lifecycle.start(caller, args.get("lab_id"), args),
        required=("lab_id",),
        writes=True,
    ),
    Tool(
        "stop_lab",
        "Stop a lab",
        "Stop a lab. mode 'destroy' (default) stops it: containers removed, running state lost,"
        " the lab, its configurations and volumes kept. mode 'pause' keeps the containers."
        " extract_configs saves the configurations first; when it fails for a node, the"
        " operation waits (waiting_user) for continue_lab or cancel_lab. Returns the operation.",
        {
            "lab_id": LAB_ID,
            "mode": {"enum": ["destroy", "pause"]},
            "extract_configs": {"type": "boolean"},
        },
        lambda caller, args: lifecycle.stop(caller, args.get("lab_id"), args),
        required=("lab_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "lab_state",
        "Lab state",
        "Read the live state of a lab: state and ready (running, every node running, no"
        " operation) at the top, node_counts per runtime state, each node's runtime state and"
        " management address, and the operation in progress.",
        {"lab_id": LAB_ID},
        lambda caller, args: lifecycle.state(caller, args.get("lab_id")),
        required=("lab_id",),
    ),
    Tool(
        "wait_operation",
        "Wait for an operation",
        "Wait until an operation ends (up to timeout seconds, 20 at most) and return its"
        " status, steps and last log lines; timed_out true means it still runs: call again."
        " Status waiting_user: an extraction failed before a stop, pause or apply_lab; answer"
        " with continue_lab or cancel_lab (the wait does not end by itself)."
        " Waits at once are capped: over the cap it answers at once (waited false).",
        {
            "operation_id": {"type": "integer"},
            "timeout": {"type": "number", "minimum": 0, "maximum": 20},
        },
        lambda caller, args: lifecycle.wait_operation(
            caller, args.get("operation_id"), args.get("timeout", 20)
        ),
        required=("operation_id",),
        idempotent=True,
    ),
    Tool(
        "lab_access",
        "Lab access",
        "Read how to reach the nodes of a lab: port forwards with host:port and a ready"
        " command (ssh, gnmic...), their web app and lab gateway address (web, gateway), and the"
        " node logins.",
        {"lab_id": LAB_ID},
        lambda caller, args: access_actions.get(caller, args.get("lab_id")),
        required=("lab_id",),
    ),
    Tool(
        "node_config",
        "Node configuration",
        "Saved configurations of the routers and firewalls of a lab. action get (default):"
        " the versions of every node, or one node's version (latest by default) with its"
        " text (get_node_config does the same, announced read-only); upload: save content as"
        " the next version of a node; extract: save the running configuration of every node"
        " (or one) now, returns the operation.",
        {
            "lab_id": LAB_ID,
            "action": {"enum": ["get", "upload", "extract"]},
            "node": NODE,
            "version": {"type": ["integer", "string"], "description": "Number or latest."},
            "content": {
                "type": "string",
                "description": "upload: the configuration text (10 MB at most).",
            },
            "comment": {"type": "string"},
        },
        _node_config,
        required=("lab_id",),
        mixed=True,
    ),
    Tool(
        "get_node_config",
        "Read node configurations",
        "Read the saved configurations of the routers and firewalls of a lab (read access):"
        " without node, the versions of every node; with node, one version (latest by"
        " default) with its text. The read of node_config, announced read-only.",
        {
            "lab_id": LAB_ID,
            "node": NODE,
            "version": {"type": ["integer", "string"], "description": "Number or latest."},
        },
        _get_node_config,
        required=("lab_id",),
    ),
    Tool(
        "git_status",
        "Git status",
        "Read the Git status of the repository linked to a lab: branch, commits ahead and"
        " behind, status of each node. fetch (write access and a write token) refreshes a"
        " stale status from the Git server.",
        {"lab_id": LAB_ID, "fetch": {"type": "boolean"}},
        lambda caller, args: git.status(caller, args.get("lab_id"), fetch=bool(args.get("fetch"))),
        required=("lab_id",),
        mixed=True,
    ),
    Tool(
        "git_commit",
        "Git commit",
        "Commit saved configurations to the linked repository (and push unless push is"
        " false). nodes: names (default: those with an uncommitted latest version);"
        " versions: {node: version}. Returns the operation.",
        {
            "lab_id": LAB_ID,
            "nodes": STRINGS,
            "versions": {"type": "object", "additionalProperties": {"type": "integer"}},
            "message": {"type": "string"},
            "push": {"type": "boolean"},
        },
        lambda caller, args: git.commit(caller, args.get("lab_id"), args),
        required=("lab_id",),
        writes=True,
    ),
    Tool(
        "git_push",
        "Git push",
        "Push the commits waiting in NetStudio to the linked repository. Returns the operation.",
        {"lab_id": LAB_ID},
        lambda caller, args: git.push(caller, args.get("lab_id")),
        required=("lab_id",),
        writes=True,
    ),
    Tool(
        "git_pull",
        "Git pull",
        "Pull the configurations changed in the linked repository as new versions. A node"
        " changed on both sides needs resolutions: {node: netstudio|repository}. Returns the"
        " operation.",
        {
            "lab_id": LAB_ID,
            "resolutions": {
                "type": "object",
                "additionalProperties": {"enum": ["netstudio", "repository"]},
            },
        },
        lambda caller, args: git.pull(caller, args.get("lab_id"), args),
        required=("lab_id",),
        writes=True,
    ),
    Tool(
        "list_hosts",
        "List hosts",
        "List the lab hosts you can create labs on, with their state and external networks"
        " (administrators: versions, facts and labs started by hand too).",
        {},
        lambda caller, args: {"results": host_actions.list_hosts(caller)},
    ),
    Tool(
        "get_host",
        "Get a host",
        "Read one lab host (host_id, list_hosts): its state and external networks; for"
        " administrators also its versions, facts and the labs started by hand on it.",
        {"host_id": {"type": "integer"}},
        lambda caller, args: host_actions.get_host(caller, args.get("host_id")),
        required=("host_id",),
    ),
    Tool(
        "get_me",
        "Who am I",
        "Read who the token acts as: the user (id, name, email), the role and the token"
        " (name, scope, expiry; never its value).",
        {},
        lambda caller, args: me(caller),
    ),
    Tool(
        "get_settings",
        "Server settings",
        "Administrators: read the settings of this server, as the Settings page shows them, by"
        " group (Server, Lab gateway...): name, value, origin (env: set in .env, default) and"
        " description. A secret shows only whether it is set; a URL has its password masked."
        " Read-only: the settings are changed in .env on the server.",
        {},
        lambda caller, args: get_settings(caller),
    ),
    Tool(
        "get_ssh_config",
        "SSH config",
        "Read the OpenSSH client file of a lab (lab_id) or of every lab you can read (no"
        " lab_id): one Host block per SSH (node port 22) or NETCONF (830, alias <node>-<lab>-"
        "netconf) forward, from <node>-<lab> to the lab host and the host port, with the node"
        " login as User (never a password). Save it under ~/.ssh/netstudio/ with 'Include"
        " ~/.ssh/netstudio/*.conf' at the top of ~/.ssh/config, then ssh <node>-<lab>.",
        {"lab_id": {"type": "integer"}},
        lambda caller, args: get_ssh_config(caller, args.get("lab_id")),
    ),
    Tool(
        "list_templates",
        "List templates",
        "List the templates (router, firewall and app kinds) with their id, slug, default"
        " image, interfaces and resources: the slug is the template argument of add_node, the"
        " id that of get_template.",
        {},
        lambda caller, args: {"results": template_actions.list_templates(caller)},
    ),
    Tool(
        "pull_image",
        "Pull an image",
        "Administrators: pull into the library, from the declared registries, (a) repository +"
        " tag in one registry (default: the default one), e.g. nginx 1.29-alpine; (b) reference:"
        " the image as a node names it (postgres:18-alpine, ghcr.io/x/y:1), looked for in the"
        " registry it names or else in the declared ones; (c) repositories: a list of paths in"
        " one registry, e.g. every image of a folder (tag optional: each takes its latest or"
        " newest). Returns the image(s) with their status (pulling) and the pull operation(s);"
        " follow with wait_operation or list_images.",
        {
            "registry": {
                "type": ["integer", "string"],
                "description": "Registry id or name; default: the default registry.",
            },
            "repository": {"type": "string", "description": "Repository in the registry."},
            "tag": {"type": "string"},
            "reference": {
                "type": "string",
                "description": "Image reference, with or without host.",
            },
            "repositories": {"type": "array", "items": {"type": "string"}},
        },
        lambda caller, args: images.pull_image(caller, args),
        writes=True,
    ),
    Tool(
        "list_images",
        "List images",
        "List the image library: the references a template can use, with the state of each"
        " (ready, pulling, failed with its message).",
        {},
        lambda caller, args: {"results": images.list_images(caller)},
    ),
    Tool(
        "resume_lab",
        "Resume a lab",
        "Resume a paused lab: its nodes start again. Returns the operation.",
        {"lab_id": LAB_ID},
        lambda caller, args: lifecycle.resume(caller, args.get("lab_id")),
        required=("lab_id",),
        writes=True,
    ),
    Tool(
        "apply_lab",
        "Apply port forward changes now",
        "Redeploy a running lab to apply its pending port forward changes now (the nodes"
        " restart). extract_configs (default true) saves the configurations first. Returns the"
        " operation.",
        {"lab_id": LAB_ID, "extract_configs": {"type": "boolean"}},
        lambda caller, args: lifecycle.apply(caller, args.get("lab_id"), args),
        required=("lab_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "continue_lab",
        "Go on after a failed extraction",
        "Answer a stop, pause or apply_lab whose operation waits (status waiting_user) because"
        " the configuration of some nodes could not be saved: go on without them. Their unsaved"
        " changes are lost. Returns the operation: follow it with wait_operation.",
        {"lab_id": LAB_ID},
        lambda caller, args: lifecycle.continue_without_configs(caller, args.get("lab_id")),
        required=("lab_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "cancel_lab",
        "Cancel after a failed extraction",
        "Answer a stop, pause or apply_lab whose operation waits (status waiting_user) because"
        " the configuration of some nodes could not be saved: cancel it. Nothing is stopped, the"
        " lab keeps running. Returns the cancelled operation.",
        {"lab_id": LAB_ID},
        lambda caller, args: lifecycle.cancel_after_extraction(caller, args.get("lab_id")),
        required=("lab_id",),
        writes=True,
    ),
    Tool(
        "force_stop_lab",
        "Force stop a lab",
        "Mark a lab stopped at once and clean the host later; the operation in progress is"
        " cancelled. Use when a stop is stuck or the host is gone. Returns the operation.",
        {"lab_id": LAB_ID},
        lambda caller, args: lifecycle.force_stop(caller, args.get("lab_id")),
        required=("lab_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "refresh_lab",
        "Refresh a lab",
        "Ask the daemon of the host for its inventory now, so the state of the lab and of its"
        " nodes is read again. Returns the operation.",
        {"lab_id": LAB_ID},
        lambda caller, args: lifecycle.refresh(caller, args.get("lab_id")),
        required=("lab_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "node_action",
        "Restart, stop or start a node",
        "Act on one node of a running lab. restart: restart_peers lists the linked nodes that"
        " restart with it; stop: extract_configs saves its configuration first; start: a node"
        " stopped from NetStudio. Returns the operation.",
        {
            "lab_id": LAB_ID,
            "node": NODE,
            "action": {"enum": ["restart", "stop", "start"]},
            "restart_peers": STRINGS,
            "extract_configs": {"type": "boolean"},
        },
        _node_action,
        required=("lab_id", "node", "action"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "act_on_nodes",
        "Act on several nodes",
        "Act on several nodes of a running lab at once, as the bar of the Nodes tab, as one"
        " operation: start (nodes stopped from NetStudio), stop (extract_configs saves their"
        " configurations first), restart (one after the other; restart_peers is on node_action"
        " only), extract (those whose template extracts, comment on the versions), run"
        " (commands and timeout, as node_exec without the wait). One node that the action does"
        " not apply to refuses the whole request. Returns the operation.",
        {
            "lab_id": LAB_ID,
            "action": {"enum": ["start", "stop", "restart", "extract", "run"]},
            "nodes": {
                "type": "array",
                "items": {"type": ["string", "integer"]},
                "description": "Node names or ids.",
            },
            "extract_configs": {"type": "boolean"},
            "comment": {"type": "string"},
            "commands": {
                "oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]
            },
            "timeout": {"type": "integer", "enum": [30, 60, 120, 300]},
        },
        lambda caller, args: lifecycle.nodes_action(caller, args.get("lab_id"), args),
        required=("lab_id", "action", "nodes"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "node_exec",
        "Run commands on nodes",
        "Run commands on nodes of a running lab, as Run command of the Nodes tab: routers and"
        " firewalls in their CLI over SSH with the node login, apps in a shell of their"
        " container. commands: a list (or one text, one command per line); timeout 30, 60, 120"
        " or 300 s per node. Secrets of the lab are masked in the outputs; it shows in the"
        " Activity. Waits wait seconds (15 by default, 20 at most) and returns the operation"
        " with outputs once it ended; timed_out true: call wait_operation.",
        {
            "lab_id": LAB_ID,
            "nodes": STRINGS,
            "commands": {
                "oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]
            },
            "timeout": {"type": "integer", "enum": [30, 60, 120, 300]},
            "wait": {"type": "number", "minimum": 0, "maximum": 20},
        },
        _node_exec,
        required=("lab_id", "nodes", "commands"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "set_node_login",
        "Change a node login",
        "Change the login NetStudio signs in to a router or firewall with (terminal, access"
        " strings, configuration extraction), in any lab state, as the login dialog of the"
        " Nodes tab: username and password; an empty or missing username goes back to the"
        " template login."
        " It does not change the node itself. set_node with credentials does the same on a"
        " draft or stopped lab only. The password is never returned.",
        {
            "lab_id": LAB_ID,
            "node": NODE,
            "username": {"type": "string"},
            "password": {"type": "string"},
        },
        lambda caller, args: access_actions.set_node_login(
            caller, args.get("lab_id"), args.get("node"), args
        ),
        required=("lab_id", "node"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "set_instance_login",
        "Change a stack instance login",
        "Change the login shown for a stack instance (after the password was changed in the"
        " tool), in any lab state: username and password; an empty username goes back to the"
        " login of the stack. Nothing signs in with it and the tool is not changed. The"
        " password is never returned.",
        {
            "lab_id": LAB_ID,
            "instance": {"type": "string", "description": "Name or id (list_instances)."},
            "username": {"type": "string"},
            "password": {"type": "string"},
        },
        lambda caller, args: access_actions.set_instance_login(
            caller, args.get("lab_id"), args.get("instance"), args
        ),
        required=("lab_id", "instance"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "add_forward",
        "Add a port forward",
        "Publish a port of a node on the host (see lab_access for the result). host_port null"
        " allocates one. On a deployed lab the rule is pending until the next start or"
        " apply_lab.",
        {
            "lab_id": LAB_ID,
            "node": NODE,
            "node_port": {"type": "integer"},
            "protocol": {"enum": ["tcp", "udp"]},
            "host_port": {"type": ["integer", "null"]},
            "description": {"type": "string"},
            "web": {
                "enum": ["", "none", "http", "https"],
                "description": "Web app of the lab gateway; empty: from the template.",
            },
        },
        lambda caller, args: access_actions.add_forward(caller, args.get("lab_id"), args),
        required=("lab_id", "node", "node_port"),
        writes=True,
    ),
    Tool(
        "set_forward_web",
        "Set the web app of a port forward",
        "Say whether a port forward rule is a web app published by the lab gateway (none, http,"
        " https): at once, in any lab state. lab_access shows its gateway address and state.",
        {
            "lab_id": LAB_ID,
            "forward_id": {"type": "integer"},
            "web": {"enum": ["none", "http", "https"]},
        },
        lambda caller, args: access_actions.set_forward_web(
            caller, args.get("lab_id"), args.get("forward_id"), args.get("web")
        ),
        required=("lab_id", "forward_id", "web"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "remove_forward",
        "Remove a port forward",
        "Remove a port forward rule (lab_access lists their ids). On a deployed lab the removal"
        " is pending until the next start or apply_lab.",
        {"lab_id": LAB_ID, "forward_id": {"type": "integer"}},
        lambda caller, args: access_actions.remove_forward(
            caller, args.get("lab_id"), args.get("forward_id")
        ),
        required=("lab_id", "forward_id"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "discard_forwards",
        "Discard pending port forward changes",
        "Put the pending port forward changes back as they are deployed: one rule"
        " (forward_id), or every pending change of the lab.",
        {"lab_id": LAB_ID, "forward_id": {"type": ["integer", "null"]}},
        _discard_forwards,
        required=("lab_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "diff_configs",
        "Compare two configurations",
        "Read the unified diff of two saved versions of a node (read access), as the Compare"
        " panel: new defaults to the latest version, old to the version before new.",
        {
            "lab_id": LAB_ID,
            "node": NODE,
            "old": {"type": ["integer", "string"], "description": "Number or latest."},
            "new": {"type": ["integer", "string"], "description": "Number or latest."},
        },
        lambda caller, args: configs.diff_configs(
            caller, args.get("lab_id"), args.get("node"), args.get("old"), args.get("new")
        ),
        required=("lab_id", "node"),
    ),
    Tool(
        "manage_config",
        "Manage saved configurations",
        "Change a saved configuration. pin / unpin: a pinned version is never deleted by the"
        " retention; delete: a version and its file (a node that booted with it boots with its"
        " latest); ascii_copy: save a version without accented characters as the next version;"
        " set_startup: what a node boots with at the next start (startup: latest, template or a"
        " version number); reset_startup: every node boots with its template default.",
        {
            "lab_id": LAB_ID,
            "action": {
                "enum": ["pin", "unpin", "delete", "ascii_copy", "set_startup", "reset_startup"]
            },
            "node": NODE,
            "version": {"type": ["integer", "string"], "description": "Number or latest."},
            "startup": {"type": ["string", "integer"]},
        },
        _manage_config,
        required=("lab_id", "action"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "set_host_maintenance",
        "Host maintenance",
        "Put a lab host in maintenance (no new lab goes there) or end it. Administrators.",
        {"host_id": {"type": "integer"}, "maintenance": {"type": "boolean"}},
        lambda caller, args: host_actions.maintenance(caller, args.get("host_id"), args),
        required=("host_id", "maintenance"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "refresh_host",
        "Refresh a host",
        "Ask the daemon of a lab host for a fresh report (versions, facts, checks), as its"
        " Refresh button. Administrators. An offline daemon gets it when it reconnects. Returns"
        " the operation.",
        {"host_id": {"type": "integer"}},
        lambda caller, args: host_actions.refresh_host(caller, args.get("host_id")),
        required=("host_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "prune_host",
        "Free disk space on a host",
        "Remove unused Docker data on a lab host. types: a list among the kinds the host"
        " reports (see list_hosts). Administrators. Destructive. Returns the operation.",
        {"host_id": {"type": "integer"}, "types": STRINGS},
        lambda caller, args: host_actions.prune(caller, args.get("host_id"), args),
        required=("host_id", "types"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "list_instances",
        "List stack instances",
        "List the stack instances of a lab (tools such as Maestro, Topology Engine, NetBox) with"
        " their provisioning state: provisioned, what blocks a run, packs applied,"
        " settings and the last run with its steps. No secret.",
        {"lab_id": LAB_ID, "instance": {"type": "string", "description": "Name or id."}},
        lambda caller, args: (
            instances.get_instance(caller, args.get("lab_id"), args["instance"])
            if args.get("instance")
            else instances.list_instances(caller, args.get("lab_id"))
        ),
        required=("lab_id",),
    ),
    Tool(
        "instance_action",
        "Act on a stack instance",
        "provision: run the steps of its stack and the sections of the packs of the lab now;"
        " reset: back to the start state (members recreated, volumes empty, kept values"
        " forgotten; destructive); forget: the values the steps kept (a token) are forgotten"
        " without a reset, the next provision fetches them again; set_settings (values:"
        " {name: value}). provision and reset return the"
        " operation. The packs are chosen for the whole"
        " lab: lab_packs.",
        {
            "lab_id": LAB_ID,
            "instance": {"type": "string", "description": "Name or id (list_instances)."},
            "action": {"enum": ["provision", "reset", "forget", "set_settings"]},
            "values": {"type": "object", "additionalProperties": {"type": "string"}},
        },
        _instance_action,
        required=("lab_id", "action"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "lab_packs",
        "Packs of a lab",
        "A pack is one demo: for each stack, the steps that set up its tool. The packs are chosen"
        " for the whole lab, in order; each stack instance receives the section of its stack at"
        " its next provisioning. list (read access): each pack, its version and the instances it"
        " reaches (list_lab_packs does the same, announced read-only). Write access: set (packs:"
        " ids in order), add, remove, up, down (pack_id), pin"
        " (pack_id, ref: branch, tag or commit; empty: default branch), update (read the branch"
        " it follows again), include, exclude (pack_id, instance: an instance of a stack the pack"
        " has a section for receives it, or is left out), refs (read the branches and tags of its"
        " repository again), apply"
        " (running lab: provision each instance a pack reaches, one after the other; returns the"
        " first operation).",
        {
            "lab_id": LAB_ID,
            "action": {
                "enum": [
                    "list",
                    "set",
                    "add",
                    "remove",
                    "up",
                    "down",
                    "include",
                    "exclude",
                    "pin",
                    "update",
                    "refs",
                    "apply",
                ]
            },
            "packs": {"type": "array", "items": {"type": "integer"}},
            "pack_id": {"type": "integer"},
            "ref": {"type": "string"},
            "instance": {"type": "string", "description": "Name or id (list_instances)."},
        },
        _lab_packs,
        required=("lab_id",),
        mixed=True,
    ),
    Tool(
        "list_lab_packs",
        "List the packs of a lab",
        "The packs a lab applies, in the order they run (read access): each pack, its version"
        " and the instances it reaches. The list of lab_packs, announced read-only.",
        {"lab_id": LAB_ID},
        lambda caller, args: instances.lab_packs(caller, args.get("lab_id")),
        required=("lab_id",),
        idempotent=True,
    ),
    Tool(
        "node_logs",
        "Container log of a node",
        "Read the last lines of the log of a node's container (the daemon of the host is asked;"
        " secrets of the lab are masked). Write access on the lab and a write token: the request"
        " acts on the host and is recorded in the lab's activity. wait (15 s by default, 20 at"
        " most): while pending, call read_result with the operation.",
        {
            "lab_id": LAB_ID,
            "node": NODE,
            "lines": {"type": "integer", "description": "50, 200, 1000..."},
            "wait": {"type": "number", "minimum": 0, "maximum": 20},
        },
        _node_logs,
        required=("lab_id", "node"),
        writes=True,
    ),
    Tool(
        "volume_files",
        "Files of a volume",
        "List a folder of a volume of the lab (path, default /), or with file true read one file"
        " (1 MB at most: its size is returned, the bytes are taken with the REST download"
        " endpoint). Write access on the lab and a write token: the request acts on the host and"
        " is recorded in the lab's activity. Pending: call read_result.",
        {
            "lab_id": LAB_ID,
            "volume_id": {"type": "integer"},
            "path": {"type": "string"},
            "file": {"type": "boolean"},
            "wait": {"type": "number", "minimum": 0, "maximum": 20},
        },
        _volume_files,
        required=("lab_id", "volume_id"),
        writes=True,
    ),
    Tool(
        "clear_volume",
        "Clear a volume",
        "Delete the data of one volume of an app of a stopped or draft lab (volume ids:"
        " get_topology): it starts empty at the next start. Write access. Destructive, cannot be"
        " undone. Returns the operation.",
        {"lab_id": LAB_ID, "volume_id": {"type": "integer"}},
        lambda caller, args: lifecycle.clear_volume(
            caller, args.get("lab_id"), args.get("volume_id")
        ),
        required=("lab_id", "volume_id"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "read_result",
        "Result of a read",
        "Where a node_logs or volume_files request stands: pending, done (with its data) or"
        " failed. wait up to 20 seconds for it to end. Changes nothing, but needs what the"
        " request needed (write access on the lab, a write token): a log or a file may hold"
        " what a reader must not see.",
        {
            "lab_id": LAB_ID,
            "operation_id": {"type": "integer"},
            "kind": {"enum": ["logs", "volume"]},
            "wait": {"type": "number", "minimum": 0, "maximum": 20},
        },
        lambda caller, args: reads.result(
            caller,
            args.get("lab_id"),
            args.get("operation_id"),
            args.get("kind") or "logs",
            wait=args.get("wait", 0),
        ),
        required=("lab_id", "operation_id"),
        idempotent=True,
    ),
    Tool(
        "list_stacks",
        "List stacks",
        "List the stacks (administrators) with their members, settings, steps"
        " and where they are used, or one stack (stack_id) with its definition text and its"
        " steps in full (what save_stack takes). Filters: q, state (enabled, disabled).",
        {
            "stack_id": {"type": "integer"},
            "q": {"type": "string"},
            "state": {"enum": ["enabled", "disabled"]},
        },
        _stacks,
    ),
    Tool(
        "save_stack",
        "Create or change a stack",
        "Create a stack, or change one (stack_id): definition (the YAML text:"
        " web, login, secrets, members, as list_stacks gives it), steps (the provisioning"
        " sequence), instance_settings ([{name, default, label}]), api ({url, auth,"
        " insecure_tls}: needed by API request steps only), and name, vendor, description, logo"
        " (prelude, arolo), instance_name (a change keeps those left out). Same checks as the"
        " stack page; errors name the member and the field. Administrators.",
        {
            "stack_id": {"type": "integer"},
            "name": {"type": "string"},
            "vendor": {"type": "string"},
            "description": {"type": "string"},
            "logo": {"enum": ["prelude", "arolo", "netbox", "infrahub"]},
            "instance_name": {"type": "string"},
            "definition": {"type": "string"},
            "steps": {"type": "array", "items": {"type": "object"}},
            "instance_settings": {"type": "array", "items": {"type": "object"}},
            "api": {"type": "object"},
        },
        lambda caller, args: packs.save_stack(caller, args, args.get("stack_id")),
        required=("definition",),
        writes=True,
    ),
    Tool(
        "set_stack_enabled",
        "Enable or disable a stack",
        "Show a stack in the studio palette, or hide it. Administrators.",
        {"stack_id": {"type": "integer"}, "enabled": {"type": "boolean"}},
        lambda caller, args: packs.set_stack_enabled(caller, args.get("stack_id"), args),
        required=("stack_id", "enabled"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "delete_stack",
        "Delete a stack",
        "Delete a stack no lab has an instance of (disable it otherwise). Administrators."
        " Destructive.",
        {"stack_id": {"type": "integer"}},
        lambda caller, args: packs.delete_stack(caller, args.get("stack_id")),
        required=("stack_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "list_packs",
        "List packs",
        "List the packs (one demo each: steps per stack, and files),"
        " or one pack (pack_id) with its steps and files. Administrators. stack narrows to the"
        " packs written for a stack (slug).",
        {"pack_id": {"type": "integer"}, "stack": {"type": "string"}},
        _list_packs,
    ),
    Tool(
        "save_pack",
        "Create or change a pack",
        "Create a pack, or change one that is not read from Git (pack_id). name, description,"
        " steps (a list of step objects) and stacks (ids of the stacks it is written for, at"
        " least one). Administrators.",
        {
            "pack_id": {"type": ["integer", "null"], "description": "Omit to create."},
            "name": {"type": "string"},
            "description": {"type": "string"},
            "steps": {"type": "array", "items": {"type": "object"}},
            "stacks": {"type": "array", "items": {"type": "integer"}},
        },
        lambda caller, args: packs.save_pack(caller, args, args.get("pack_id")),
        required=("name", "stacks"),
        writes=True,
    ),
    Tool(
        "delete_pack",
        "Delete a pack",
        "Delete a pack no stack or lab applies. Administrators. Destructive.",
        {"pack_id": {"type": "integer"}},
        lambda caller, args: packs.delete_pack(caller, args.get("pack_id")),
        required=("pack_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "pack_file",
        "Files of a pack",
        "put: add a file to a pack that is not read from Git, or replace the one of the same name"
        " (name, content: text, 10 MB at most); delete: remove one (file_id); read: a file as text"
        " (file_id). Administrators.",
        {
            "pack_id": {"type": "integer"},
            "action": {"enum": ["put", "delete", "read"]},
            "name": {"type": "string"},
            "content": {"type": "string"},
            "file_id": {"type": "integer"},
        },
        _pack_file,
        required=("pack_id", "action"),
        mixed=True,
        destructive=True,
    ),
    Tool(
        "pack_source",
        "Git sources of packs",
        "list: the Git sources (no credential; add_pack_source and set_pack_source save one);"
        " refresh: read the"
        " branches and tags of one (source_id); folders: those that hold a pack.json and are not"
        " a pack yet (ref); add_pack: add a folder as a pack (source_id, folder, ref); delete: a"
        " source no pack is read from; read_version: one more version of a Git pack (pack_id,"
        " ref); move_to_git: attach a pack to a folder of a source (pack_id, source_id, folder)."
        " Administrators.",
        {
            "action": {
                "enum": [
                    "list",
                    "refresh",
                    "folders",
                    "add_pack",
                    "delete",
                    "read_version",
                    "move_to_git",
                ]
            },
            "source_id": {"type": "integer"},
            "pack_id": {"type": "integer"},
            "folder": {"type": "string"},
            "ref": {"type": "string"},
        },
        _pack_git,
        required=("action",),
        mixed=True,
        destructive=True,
    ),
    *HOST_TOOLS,
    *GIT_LINK_TOOLS,
    *IMAGE_TOOLS,
    *PACK_SOURCE_TOOLS,
    *BUILD_TOOLS,
    *ACCOUNT_TOOLS,
    *TEMPLATE_TOOLS,
    # The tools of the edition, when an add-on package brings some.
    *(import_string(settings.EDITION.mcp_tools) if settings.EDITION.mcp_tools else ()),
)

#: The tools by name.
BY_NAME = {tool.name: tool for tool in TOOLS}
