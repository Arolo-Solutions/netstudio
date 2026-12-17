"""MCP tools of the Git link of a lab: the REST endpoints under ``/labs/<id>/git/link``, one
action each (``apps.api.services.actions.git``), so a tool answers what its endpoint answers.
"""

from apps.api.mcp.base import LAB_ID, Tool
from apps.api.services.actions import git

#: The fields of a link, as the Settings panel takes them.
LINK = {
    "url": {
        "type": "string",
        "description": "SSH (git@host:group/repo.git) or HTTPS URL of the repository.",
    },
    "branch": {"type": "string", "description": "Default main."},
    "folder": {
        "type": "string",
        "description": "Folder of the lab in the repository; default the lab name.",
    },
    "auth": {
        "enum": ["ssh_key", "https_token", "none"],
        "description": "ssh_key (default: NetStudio generates the key pair), https_token, none.",
    },
    "username": {"type": "string", "description": "HTTPS user name (https_token)."},
    "token": {
        "type": "string",
        "description": "HTTPS access token (https_token). Write-only: never returned. Left out"
        " on a change, the stored one is kept while the URL does not change.",
    },
}

GIT_LINK_TOOLS: tuple[Tool, ...] = (
    Tool(
        "get_git_link",
        "Read the Git link",
        "Read the Git repository linked to a lab, as its Settings panel: URL, branch, folder,"
        " authentication, the public SSH key to add as a deploy key, the fingerprints of the"
        " server key (and of a new one waiting, host_key_pending), the connection state. Never"
        " the HTTPS token (has_token says one is stored) nor the private key. Read access.",
        {"lab_id": LAB_ID},
        lambda caller, args: git.get_link(caller, args.get("lab_id")),
        required=("lab_id",),
    ),
    Tool(
        "add_git_link",
        "Link a Git repository",
        "Link a Git repository to a lab, as its Settings panel (same checks): url, and"
        " optionally branch, folder, auth, username and token. With ssh_key NetStudio generates"
        " a key pair: add ssh_public_key of the answer as a deploy key (with write access to"
        " push), then test_git_link. Refused (linked) when the lab has a link: set_git_link."
        " Write access.",
        {"lab_id": LAB_ID, **LINK},
        lambda caller, args: git.add_link(
            caller, args.get("lab_id"), {k: v for k, v in args.items() if k != "lab_id"}
        ),
        required=("lab_id", "url"),
        writes=True,
    ),
    Tool(
        "set_git_link",
        "Change the Git link",
        "Change the Git link of a lab: only the fields given change. A new URL, branch or"
        " folder points the lab at another place: the Git state is dropped (the saved"
        " configurations stay). A new auth drops the stored token or key. Write access.",
        {"lab_id": LAB_ID, **LINK},
        lambda caller, args: git.change_link(
            caller, args.get("lab_id"), {k: v for k, v in args.items() if k != "lab_id"}
        ),
        required=("lab_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "test_git_link",
        "Test the Git link",
        "Test the connection to the linked repository: whether the server answers, the branch"
        " exists and NetStudio can push. Calls the Git server and saves the result on the link."
        " Write access.",
        {"lab_id": LAB_ID},
        lambda caller, args: git.test_link(caller, args.get("lab_id")),
        required=("lab_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "renew_git_key",
        "New SSH key of the Git link",
        "Replace the SSH key pair of a lab linked with ssh_key: the previous deploy key stops"
        " working; add the new ssh_public_key on the repository. Write access. Destructive.",
        {"lab_id": LAB_ID},
        lambda caller, args: git.new_key(caller, args.get("lab_id")),
        required=("lab_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "accept_git_host_key",
        "Accept the new Git server key",
        "When the Git server shows a new SSH key, every Git operation of the lab is refused"
        " until it is accepted. Check the change is expected (server moved or reinstalled),"
        " then pass the fingerprint of host_key_pending read with get_link; a key that changed"
        " again since is refused (fingerprint_mismatch). Write access.",
        {
            "lab_id": LAB_ID,
            "fingerprint": {"type": "string", "description": "SHA256:... of host_key_pending."},
        },
        lambda caller, args: git.accept_host_key(caller, args.get("lab_id"), args),
        required=("lab_id", "fingerprint"),
        writes=True,
    ),
    Tool(
        "remove_git_link",
        "Unlink the Git repository",
        "Remove the Git link of a lab: the saved configurations and the repository stay, the"
        " working copy, the Git state and the SSH key of the lab are dropped. Write access."
        " Destructive.",
        {"lab_id": LAB_ID},
        lambda caller, args: git.remove_link(caller, args.get("lab_id")),
        required=("lab_id",),
        writes=True,
        destructive=True,
    ),
)
