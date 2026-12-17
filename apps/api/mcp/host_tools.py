"""MCP tools of host administration (administrators): the REST endpoints under ``/hosts``, one
action each (``apps.api.services.actions.hosts``), so a tool answers what its endpoint answers.
"""

from apps.api.mcp.base import Tool, page
from apps.api.services.actions import hosts
from apps.api.views.base import MAX_PAGE_SIZE

HOST_ID = {"type": "integer", "description": "Host id (list_hosts)."}
#: The settings of a host, as the Add host dialog and the Settings tab take them.
SETTINGS = {
    "name": {
        "type": "string",
        "description": "Lowercase letters, digits, hyphens and underscores; unique.",
    },
    "description": {"type": "string"},
    "address": {
        "type": "string",
        "description": "FQDN or IP address NetStudio and the users reach the host at.",
    },
    "public_address": {
        "type": ["string", "null"],
        "description": "Address shown to users when it differs (empty: the address).",
    },
    "port_range": {
        "type": "string",
        "description": "Host ports of the port forwards, start-end (default 20000-29999).",
    },
    "mgmt_pool": {
        "type": "string",
        "description": "Pool of the management subnets of the labs (default 172.20.0.0/16).",
    },
    "note": {"type": "string"},
}
#: The fields of an external network, as its dialog takes them.
NETWORK = {
    "docker_network": {"type": "string", "description": "Name of the Docker network on the host."},
    "subnet": {"type": "string", "description": "e.g. 172.31.0.0/24"},
    "gateway": {
        "type": ["string", "null"],
        "description": "Router of the segment; not the address of the host on it.",
    },
    "description": {"type": "string"},
}
PAGING = {
    "page": {"type": "integer", "minimum": 1},
    "page_size": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
}
#: What a tool says about the enrollment token it returns.
TOKEN_NOTE = (
    " The answer holds a secret, shown this once: the enrollment token, in clear and inside"
    " install_command (run it as root on the host; it works once, for 24 hours). No later"
    " read returns it."
)

HOST_TOOLS: tuple[Tool, ...] = (
    Tool(
        "add_host",
        "Register a host",
        "Register a lab host, as the Add host dialog: name and address are needed; the other"
        " settings take the defaults of the dialog. The host stays pending until its daemon"
        " enrolls (get_host: status online, daemon.enrolled). Refused (edition_limit) when the"
        " edition allows no more hosts." + TOKEN_NOTE + " Administrators.",
        SETTINGS,
        lambda caller, args: hosts.create(caller, args),
        required=("name", "address"),
        writes=True,
    ),
    Tool(
        "set_host",
        "Change a host",
        "Change the settings of a lab host, as its Settings tab: only the settings given"
        " change (get_host returns them under settings). The port range and the management"
        " pool must keep what the labs of the host use. Administrators.",
        {"host_id": HOST_ID, **SETTINGS},
        lambda caller, args: hosts.update(
            caller, args.get("host_id"), {k: v for k, v in args.items() if k != "host_id"}
        ),
        required=("host_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "delete_host",
        "Delete a host",
        "Delete a lab host with its tokens, daemon credential and checks. Refused (in_use)"
        " while labs are assigned to it: delete them first. The daemon is not uninstalled from"
        " the machine. Administrators. Destructive, cannot be undone.",
        {"host_id": HOST_ID},
        lambda caller, args: hosts.delete(caller, args.get("host_id")),
        required=("host_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "add_host_token",
        "New enrollment token",
        "Issue a new enrollment token for a lab host, as Generate a new token (a pending host)"
        " or Reinstall daemon (a registered host: the new daemon enrolls the same host, which"
        " keeps its labs and history). The previous token stops working."
        + TOKEN_NOTE
        + " Administrators.",
        {"host_id": HOST_ID},
        lambda caller, args: hosts.issue_token(caller, args.get("host_id")),
        required=("host_id",),
        writes=True,
    ),
    Tool(
        "revoke_host_daemon",
        "Revoke a host daemon",
        "Cut the daemon of a lab host off at once: its credential and its unused enrollment"
        " token stop working, the host goes offline and needs a new installation with a new"
        " token (add_host_token). Refused when no daemon credential is active. Administrators."
        " Destructive.",
        {"host_id": HOST_ID},
        lambda caller, args: hosts.revoke(caller, args.get("host_id")),
        required=("host_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "list_host_networks",
        "List host networks",
        "List the external management networks declared on a lab host, each with its state on"
        " the host (present, missing, unknown) and the labs that use it, and the Docker networks"
        " of the last inventory not declared yet (undeclared). Administrators.",
        {"host_id": HOST_ID},
        lambda caller, args: hosts.list_networks(caller, args.get("host_id")),
        required=("host_id",),
    ),
    Tool(
        "add_host_network",
        "Declare a host network",
        "Declare an external management network of a lab host, as its dialog: docker_network"
        " (an existing Docker network of the host, often one of undeclared), subnet, gateway,"
        " description. Labs can then use it as their management network. Administrators.",
        {"host_id": HOST_ID, **NETWORK},
        lambda caller, args: hosts.add_network(
            caller, args.get("host_id"), {k: v for k, v in args.items() if k != "host_id"}
        ),
        required=("host_id", "docker_network", "subnet"),
        writes=True,
    ),
    Tool(
        "set_host_network",
        "Change a host network",
        "Change an external network of a lab host: only the fields given change. While labs use"
        " it, its name and subnet cannot change (refused). Administrators.",
        {"host_id": HOST_ID, "network_id": {"type": "integer"}, **NETWORK},
        lambda caller, args: hosts.change_network(
            caller,
            args.get("host_id"),
            args.get("network_id"),
            {k: v for k, v in args.items() if k not in ("host_id", "network_id")},
        ),
        required=("host_id", "network_id"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "remove_host_network",
        "Remove a host network",
        "Remove the declaration of an external network of a lab host; the Docker network on the"
        " host is not touched. Refused (in_use) while labs use it. Administrators. Destructive.",
        {"host_id": HOST_ID, "network_id": {"type": "integer"}},
        lambda caller, args: hosts.remove_network(
            caller, args.get("host_id"), args.get("network_id")
        ),
        required=("host_id", "network_id"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "list_host_images",
        "List the images of a host",
        "Compare the image library with a lab host, as its Images tab: each ready image with"
        " present (on the host), loaded_at, the transfer in progress (image_push, image_remove)"
        " and older_copy (replaced in the library by a newer pull). q: the reference contains;"
        " show: present or missing. Paged. Administrators.",
        {
            "host_id": HOST_ID,
            "q": {"type": "string"},
            "show": {"enum": ["", "present", "missing"]},
            **PAGING,
        },
        lambda caller, args: page(
            args, hosts.image_rows(caller, args.get("host_id"), args), hosts.image_row
        ),
        required=("host_id",),
    ),
    Tool(
        "add_host_image",
        "Push an image to a host",
        "Send an image of the library (image: its id, list_images) to a lab host ahead of a lab"
        " start, as Push on the Images tab. Refused with the reason when the image has no"
        " archive, the host has no daemon or not enough disk. Returns the operation"
        " (wait_operation). Administrators.",
        {"host_id": HOST_ID, "image": {"type": "integer", "description": "Image id."}},
        lambda caller, args: hosts.push_image(caller, args.get("host_id"), args),
        required=("host_id", "image"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "remove_host_image",
        "Remove an image from a host",
        "Remove an image from a lab host; it stays in the library. Refused while a deployed lab"
        " of the host uses it. Returns the operation. Administrators. Destructive.",
        {"host_id": HOST_ID, "image_id": {"type": "integer"}},
        lambda caller, args: hosts.remove_image(caller, args.get("host_id"), args.get("image_id")),
        required=("host_id", "image_id"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "list_host_volumes",
        "List the volumes of a host",
        "List the volumes of a lab host, as its Volumes tab: the volumes of the apps of its"
        " labs, then the orphans (labelled by NetStudio, owned by no lab any more), with their"
        " sizes and the free disk. Administrators.",
        {"host_id": HOST_ID},
        lambda caller, args: hosts.list_volumes(caller, args.get("host_id")),
        required=("host_id",),
    ),
    Tool(
        "remove_host_volume",
        "Remove an orphan volume",
        "Remove an orphan volume (name, list_host_volumes) of a lab host with its data. Returns"
        " the operation. Administrators. Destructive, cannot be undone.",
        {"host_id": HOST_ID, "name": {"type": "string"}},
        lambda caller, args: hosts.remove_volume(caller, args.get("host_id"), args.get("name")),
        required=("host_id", "name"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "list_host_checks",
        "List the checks of a host",
        "List the checks of a lab host, newest first, as its Checks tab: ok, summary and the"
        " facts reported (refresh_host asks for a new one). status: ok or error. Paged."
        " Administrators.",
        {"host_id": HOST_ID, "status": {"enum": ["", "ok", "error"]}, **PAGING},
        lambda caller, args: page(
            args, hosts.check_rows(caller, args.get("host_id"), args), hosts.check_row
        ),
        required=("host_id",),
    ),
    Tool(
        "list_host_unmanaged",
        "List labs started by hand",
        "List the containerlab labs started by hand on a lab host, as its Unmanaged tab: one"
        " row per group (labs whose nodes are all in the topology file of another are grouped"
        " in it), with their nodes, network and the NetStudio lab they were managed as."
        " Administrators.",
        {"host_id": HOST_ID},
        lambda caller, args: hosts.list_unmanaged(caller, args.get("host_id")),
        required=("host_id",),
    ),
    Tool(
        "read_unmanaged_lab",
        "Read a lab started by hand",
        "First step of Manage: ask the daemon to read a lab started by hand (name,"
        " list_host_unmanaged): its topology file, startup configurations, images and"
        " addresses. Returns the operation; wait for it (wait_operation), then"
        " get_unmanaged_proposal with its id. Changes nothing on the host. Roles that create"
        " labs.",
        {"host_id": HOST_ID, "name": {"type": "string"}},
        lambda caller, args: hosts.read_unmanaged(caller, args.get("host_id"), args.get("name")),
        required=("host_id", "name"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "get_unmanaged_proposal",
        "Manage proposal",
        "What Manage would create from a read (operation, read_unmanaged_lab): nodes with their"
        " library image and proposed management address, the subnet, the management network"
        " (mgmt_network: isolated or an external network id to try another), warnings, images"
        " to add to the library first. Refused (pending) while the daemon reads. Roles that"
        " create labs.",
        {
            "host_id": HOST_ID,
            "name": {"type": "string"},
            "operation": {"type": "integer"},
            "mgmt_network": {"type": "string"},
        },
        lambda caller, args: hosts.proposal(caller, args.get("host_id"), args.get("name"), args),
        required=("host_id", "name", "operation"),
    ),
    Tool(
        "manage_unmanaged_lab",
        "Manage a lab started by hand",
        "Create a draft lab you own from a lab started by hand, as the Manage dialog: operation"
        " (the read), name of the new lab, subnet (the one of get_unmanaged_proposal),"
        " addresses (node: address, empty for Automatic; default the proposed ones),"
        " mgmt_network. The lab started by hand keeps running. With restart true it is also"
        " stopped (containers removed, volumes kept) and the new lab starts once it is gone:"
        " confirm_destroy must then be the name of the lab started by hand. Destructive with"
        " restart. Roles that create labs.",
        {
            "host_id": HOST_ID,
            "name": {"type": "string", "description": "The lab started by hand."},
            "operation": {"type": "integer"},
            "lab_name": {"type": "string", "description": "Name of the new lab."},
            "subnet": {"type": "string"},
            "addresses": {"type": "object", "additionalProperties": {"type": "string"}},
            "mgmt_network": {"type": "string"},
            "restart": {"type": "boolean"},
            "confirm_destroy": {"type": "string"},
        },
        lambda caller, args: hosts.manage_unmanaged(
            caller,
            args.get("host_id"),
            args.get("name"),
            {k: v for k, v in args.items() if k not in ("host_id", "name")},
        ),
        required=("host_id", "name", "operation", "lab_name", "subnet"),
        writes=True,
        destructive=True,
    ),
)
