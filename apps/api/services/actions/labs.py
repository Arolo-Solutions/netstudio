"""Lab actions: list, read, create, import, change, duplicate, delete, export.

Each action checks the scope of the token, then calls ``LabCrud`` (``labs.services.crud``),
which holds the rules and the writes the UI uses too, and serialises the result.
"""

import base64
import binascii

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.actions.common import as_upload, text_arg
from apps.api.services.errors import BadRequest
from apps.hosts.metrics.services import RangeError, lab_series
from apps.labs.models import Lab
from apps.labs.services.access import effective_access
from apps.labs.services.crud import LabCrud
from apps.labs.services.duplicate import copy_name


def list_labs(caller: Caller, query) -> tuple:
    """Return the labs ``caller`` can read, narrowed like the lab list (``scope``, ``q``,
    ``host``, ``state``, ``owner``, ``team``, ``tag``), and a serialiser of one row."""
    labs = LabCrud(caller.user).list(query)

    def row(lab: Lab) -> dict:
        """One lab, with the access of the caller (only the rows of the page are read)."""
        return serialize.lab_summary(lab, effective_access(caller.user, lab))

    return labs, row


def get_lab(caller: Caller, lab_id) -> dict:
    """Return lab ``lab_id`` in detail (read access)."""
    return serialize.lab_detail(LabCrud(caller.user).get(lab_id))


def create(caller: Caller, data: dict) -> dict:
    """Create an empty draft lab: the fields and checks of the new lab dialog.

    ``everyone_access`` (``read``/``write``/``admin``) opens it to everyone; else
    ``shared_with`` (``user:<id>``, ``team:<id>``) at ``share_access``.
    """
    caller.require_write()
    return serialize.lab_detail(LabCrud(caller.user).create(data))


def _upload(data: dict, upload):
    """Return the file of an import: the multipart ``upload``, or ``text``, or ``zip_base64``."""
    if upload is not None:
        return upload
    text, zipped = data.get("text"), data.get("zip_base64")
    if isinstance(text, str) and text:
        return as_upload("lab.clab.yml", text.encode())
    if isinstance(zipped, str) and zipped:
        try:
            return as_upload("lab.zip", base64.b64decode(zipped, validate=True))
        except binascii.Error, ValueError:
            raise BadRequest("zip_base64 is not base64.") from None
    raise BadRequest("Send the topology as text, zip_base64 or a multipart file.")


def _notices(notices) -> list[dict]:
    """The errors or warnings of an import as ``{title, detail}``."""
    return [{"title": n.title, "detail": n.detail} for n in notices]


def _dry_run(data: dict) -> bool:
    """``dry_run`` of a JSON body (a boolean) or of a multipart one (``true`` or ``1``)."""
    value = data.get("dry_run")
    if isinstance(value, str):
        return value.lower() in ("1", "true")
    if value is not None and not isinstance(value, bool):
        raise BadRequest("dry_run must be true or false.")
    return bool(value)


def import_(caller: Caller, data: dict, upload=None) -> dict:
    """Import a ``.clab.yml`` (``text``, or ``zip_base64``, or a multipart ``upload``) as a
    new draft lab, with the checks and size limits of the import dialog.
    ``replace`` (a lab id) imports into that lab instead, under the rule of ``import_into``;
    with ``dry_run`` it answers what the file would change, writing nothing."""
    caller.require_write()
    caller.require_creator()
    upload = _upload(data, upload)
    if _dry_run(data):
        if data.get("replace") in (None, ""):
            raise BadRequest("dry_run needs replace: the id of the lab to import into.")
        return import_into(caller, data["replace"], {**data, "dry_run": True}, upload)
    crud = LabCrud(caller.user)
    outcome = crud.import_(data, upload)
    return {
        "lab": serialize.lab_detail(crud.get(outcome.lab.pk)),
        "warnings": _notices(outcome.warnings),
        "notes": outcome.notes,
    }


def import_into(caller: Caller, lab_id, data: dict, upload=None) -> dict:
    """Import a file into lab ``lab_id`` (``LabCrud.import_into``, the Import of the lab menu):
    write access, a draft or stopped lab, or a running one for its port forwards and
    configurations. ``dry_run``: what the file changes, nothing written."""
    caller.require_write()
    upload = _upload(data, upload)
    crud = LabCrud(caller.user)
    if _dry_run(data):
        preview = crud.import_into(lab_id, upload, dry_run=True)
        return {
            "dry_run": True,
            "ok": not preview.errors,
            "changes": preview.changes,
            "configs": preview.configs,
            "needs_stop": preview.needs_stop,
            "empty": preview.empty,
            "errors": _notices(preview.errors),
            "warnings": _notices(preview.warnings),
        }
    outcome = crud.import_into(lab_id, upload)
    return {
        "lab": serialize.lab_detail(crud.get(outcome.lab.pk)),
        "removed": outcome.removed,
        "warnings": _notices(outcome.warnings),
        "notes": outcome.notes,
    }


def update(caller: Caller, lab_id, data: dict) -> dict:
    """Change the settings of a lab (write access): ``name``, ``description``, ``tags``,
    ``update_images_at_start`` (Settings tab), and ``mgmt_network`` / ``mgmt_outbound``
    (management network, while the lab is stopped). Missing keys keep their value."""
    caller.require_write()
    return serialize.lab_detail(LabCrud(caller.user).update(lab_id, data))


def duplicate(caller: Caller, lab_id, data: dict) -> dict:
    """Duplicate a lab: write access and a role that creates labs. ``name`` defaults to the
    proposed copy name, ``host`` to the host of the lab."""
    caller.require_write()
    crud = LabCrud(caller.user)
    source = crud.get(lab_id)
    name = text_arg(data, "name") or copy_name(source)
    host = data.get("host") or source.host_id
    copy = crud.duplicate(lab_id, {**data, "name": name, "host": host})
    return {
        "lab": serialize.lab_detail(crud.get(copy.pk)),
        "addresses_made_automatic": list(copy.addresses_made_automatic or []),
        "address_warnings": list(copy.address_warnings or []),
    }


def delete(caller: Caller, lab_id, *, forget: bool = False) -> dict:
    """Delete a stopped or draft lab with its configurations and volumes (admin access).

    ``forget``: its host is not online, delete the lab at once without it (what is left on
    the host is listed in the activity), as the Delete dialog offers.
    """
    caller.require_write()
    operation = LabCrud(caller.user).delete(lab_id, forget=forget)
    return {
        "deleted": operation.status == operation.Status.SUCCEEDED,
        "operation": serialize.operation_row(operation),
    }


def metrics(caller: Caller, lab_id, query) -> dict:
    """Return the CPU (% of one core) and memory (bytes) of the nodes of a lab over a range
    (read access), summed and per node, as the charts of the lab page: ``range`` ``1h``
    (default), ``24h``, ``7d``, or ``custom`` with ``from`` and ``to`` (ISO 8601). Times are
    milliseconds since the epoch."""
    lab = LabCrud(caller.user).get(lab_id)
    try:
        return lab_series(lab, query)
    except RangeError as error:
        raise BadRequest(str(error)) from None


def clab_yaml(caller: Caller, lab_id) -> tuple[str, str]:
    """Return the name and the generated ``.clab.yml`` of a lab (read access)."""
    return LabCrud(caller.user).clab_yaml(lab_id)


def export(caller: Caller, lab_id) -> tuple[str, bytes]:
    """Return the name and the Export zip of a lab (read access)."""
    return LabCrud(caller.user).export(lab_id)
