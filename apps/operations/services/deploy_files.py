"""Node files and license files of a ``lab.deploy``.

Both go in the ``files`` of the job, written by the daemon in the lab folder like the startup
configurations. A license is a secret: the job row keeps it encrypted
(``content_encrypted``) and ``daemon_payload`` decrypts it only in the answer to the daemon, so
it is never stored in clear, logged, or put in the Export zip (``render_clab_yaml`` writes
``license:`` only for a start).

The secrets of the stack instances follow the same rule: a member file that
holds one is sealed, and so is the ``.clab.yml`` of the start (``yaml_encrypted``).
"""

import base64
import copy
import json
from typing import Any

from apps.core import crypto
from apps.labs.models import Lab
from apps.labs.services.node_options import license_files, node_files
from apps.labs.services.stack_render import has_secrets, lab_contexts, resolve, uses_secret

#: Key of a file whose content is encrypted in the stored job payload.
SEALED = "content_encrypted"
#: Key of the ``.clab.yml`` of a ``lab.deploy`` payload that holds stack secrets, encrypted in
#: the stored job: the daemon gets it as ``yaml``.
SEALED_YAML = "yaml_encrypted"
#: Key of the password of a ``terminal.session`` payload, encrypted in the stored job:
#: the daemon gets it as ``password``.
SEALED_PASSWORD = "password_encrypted"
#: Key of a ``tool.provision`` payload sealed whole (account password, secrets, token, router
#: passwords, pack files), encrypted in the stored job: the daemon gets its content merged in.
SEALED_PAYLOAD = "payload_encrypted"


def node_deploy_files(lab: Lab) -> list[dict[str, str]]:
    """Return the node files of ``lab`` as ``lab.deploy`` files (path and base64 content).

    The files of a stack member get their placeholders resolved; one that holds
    a secret is sealed like a license (``content_encrypted``), so the stored job never keeps
    the secret in clear.
    """
    contexts = lab_contexts(lab, secrets=True)
    out = []
    rows = [row for rows in node_files(lab).values() for row in rows]
    for row in sorted(rows, key=lambda item: item.lab_path):
        content = bytes(row.content)
        context = contexts.get(row.node.stack_id)
        sealed = False
        if context is not None:
            text = content.decode("utf-8", errors="surrogateescape")
            sealed = uses_secret(text)
            content = resolve(text, context).encode("utf-8", errors="surrogateescape")
        encoded = base64.b64encode(content).decode("ascii")
        if sealed:
            out.append({"path": row.lab_path, SEALED: crypto.encrypt(encoded)})
        else:
            out.append({"path": row.lab_path, "content": encoded})
    return out


def seal_yaml(payload: dict[str, Any], lab: Lab) -> dict[str, Any]:
    """Seal the ``yaml`` of a ``lab.deploy`` payload when a stack secret is in it.

    The stored job then keeps ``yaml_encrypted``; ``daemon_payload`` opens it for the daemon.
    """
    if not has_secrets(lab):
        return payload
    sealed = dict(payload)
    sealed[SEALED_YAML] = crypto.encrypt(sealed.pop("yaml"))
    return sealed


def license_deploy_files(lab: Lab) -> dict[str, tuple[str, dict[str, str]]]:
    """Return ``{node: (path, sealed file)}`` for the nodes of ``lab`` that have a license.

    The sealed file has ``content_encrypted`` (the base64 content, encrypted) instead of
    ``content``: ``daemon_payload`` opens it when the daemon takes the job.
    """
    nodes = lab.nodes.select_related("template").order_by("name")
    return {
        name: (path, {"path": path, SEALED: crypto.encrypt(base64.b64encode(data).decode())})
        for name, (path, data) in license_files(nodes).items()
    }


def daemon_payload(payload: Any) -> Any:
    """Return the job payload the daemon gets: sealed files opened (``content`` in base64), a
    sealed password opened (``password``)."""
    if isinstance(payload, dict) and SEALED_PAYLOAD in payload:
        rest = {key: value for key, value in payload.items() if key != SEALED_PAYLOAD}
        return {**rest, **json.loads(crypto.decrypt(payload[SEALED_PAYLOAD]))}
    if isinstance(payload, dict) and SEALED_PASSWORD in payload:
        opened = dict(payload)
        opened["password"] = crypto.decrypt(opened.pop(SEALED_PASSWORD))
        return opened
    if isinstance(payload, dict) and SEALED_YAML in payload:
        payload = dict(payload)
        payload["yaml"] = crypto.decrypt(payload.pop(SEALED_YAML))
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        return payload
    if not any(isinstance(item, dict) and SEALED in item for item in payload["files"]):
        return payload
    opened = copy.deepcopy(payload)
    for item in opened["files"]:
        if isinstance(item, dict) and SEALED in item:
            item["content"] = crypto.decrypt(item.pop(SEALED))
    return opened
