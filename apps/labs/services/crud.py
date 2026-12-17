"""The CRUD of a lab, once, for the UI, the REST API and the MCP tools.

``LabCrud(user)`` is the one place that decides who may do what on a lab, checks the values
with the forms of the UI dialogs and calls the services that write. An entry point (a view, an
API action) only reads its request into a ``data`` dict, calls a method and shows the result:

- ``data`` is a plain dict, typed as JSON is (strings, booleans, lists). A key left out keeps
  its value (update) or takes its default (create); the UI turns its form post into the same
  dict (``labs.views.common.posted``).
- A refusal is a ``DomainError`` (``apps.core.errors``): ``NotFound`` and ``Forbidden`` from the
  access rules, ``Invalid`` for values a form refuses (the bound form is on ``error.form``, so
  the UI shows its errors again), ``Conflict`` for a state that does not allow it. No method
  knows what a request, a token or a template is.
- The scope of an API token (``read`` or ``write``) is a rule of the API, not of a lab: the
  API checks it before it calls here.
"""

from collections.abc import Mapping

from django.conf import settings
from django.db import transaction

from apps.core.args import bool_arg, list_arg, text_arg
from apps.core.edition import call
from apps.core.errors import BadRequest, Conflict, Invalid, invalid_form
from apps.hosts.models import Host
from apps.labs.forms import (
    ClabFileForm,
    LabCreateForm,
    LabDuplicateForm,
    LabImportForm,
    LabNetworkForm,
    LabSettingsForm,
)
from apps.labs.forms.lab import AUTO, FROM_FILE
from apps.labs.forms.share import EVERYONE, SELECTED
from apps.labs.models import Lab
from apps.labs.services.access import Access, lab_for, require_creator
from apps.labs.services.clab import render_clab_yaml, startup_file_paths
from apps.labs.services.configs import export_zip
from apps.labs.services.duplicate import duplicate_lab
from apps.labs.services.external import ISOLATED
from apps.labs.services.importing import (
    IMPORTABLE,
    ImportOutcome,
    ImportPreview,
    import_topology,
    preview_import,
)
from apps.labs.services.labs import (
    LabFilters,
    RenameRefused,
    create_lab,
    filter_labs,
    update_lab,
    update_network,
)
from apps.labs.services.moving import moving_to
from apps.labs.services.topology import TopologyError, TopologyInvalid
from apps.operations.models import Operation
from apps.operations.services import LabActionRefused, delete_lab

#: Keys of ``update`` that change the Settings tab, and those that change the network.
SETTINGS_KEYS = frozenset({"name", "description", "tags", "update_images_at_start"})
NETWORK_KEYS = frozenset({"mgmt_network", "mgmt_outbound"})


class ImportRefused(Invalid):
    """An import that made no lab: ``outcome`` says why (errors, warnings, name error)."""

    def __init__(self, message: str, *, outcome: ImportOutcome | None = None, **kwargs) -> None:
        """Keep the import ``outcome`` besides the usual fields."""
        super().__init__(message, **kwargs)
        self.outcome = outcome


def host_value(value) -> str:
    """Return the host id of a host given by id or by name (the forms take an id)."""
    if value is None or value == "":
        return ""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        if value.isdigit():
            return value
        host = Host.objects.filter(name=value).first()
        return str(host.pk) if host is not None else value
    raise BadRequest("host must be a host id or name.")


def network_value(value) -> str:
    """Return the ``mgmt_network`` choice of the forms: ``isolated`` or an external network id."""
    if value is None or value == "":
        return ISOLATED
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        return value
    raise BadRequest("mgmt_network must be isolated or an external network id.")


def tags_value(value) -> str:
    """Return tags given as a list or as ``a, b`` text, as the forms take them."""
    if value is None:
        return ""
    if isinstance(value, list) and all(isinstance(tag, str) for tag in value):
        return ", ".join(value)
    if isinstance(value, str):
        return value
    raise BadRequest("tags must be a list of strings.")


class LabCrud:
    """What ``user`` may do on labs: read, create, import, change, duplicate, delete, export."""

    def __init__(self, user) -> None:
        """Act as ``user``; their role and shares decide (``labs.services.access``)."""
        self.user = user

    # Read.

    def get(self, lab_id, needed: str = Access.READ) -> Lab:
        """Return lab ``lab_id`` when the user has ``needed`` access (404 or 403 otherwise)."""
        return lab_for(self.user, lab_id, needed)

    def list(self, query: Mapping):
        """Return the labs the user can read, narrowed like the lab list (``scope``, ``q``,
        ``host``, ``state``, ``owner``, ``team``, ``tag``)."""
        return filter_labs(self.user, LabFilters.from_query(query))

    def clab_yaml(self, lab_id) -> tuple[str, str]:
        """Return the name and the generated ``.clab.yml`` of a lab (read access)."""
        lab = self.get(lab_id)
        return lab.name, render_clab_yaml(lab, startup_file_paths(lab))

    def export(self, lab_id) -> tuple[str, bytes]:
        """Return the name and the Export zip of a lab (read access)."""
        lab = self.get(lab_id)
        return lab.name, export_zip(lab)

    # Create.

    def create(self, data: Mapping, posted: Mapping | None = None) -> Lab:
        """Create an empty draft lab (Create): the fields and checks of the new lab dialog.

        ``everyone_access`` (``read``/``write``/``admin``) opens it to everyone; else
        ``shared_with`` (``user:<id>``, ``team:<id>``) at ``share_access``. ``mode`` (``everyone``
        or ``selected``) is the dialog's own choice; left out, it follows ``everyone_access``.
        ``host`` left out or ``auto``: the host NetStudio picks (``auto_host``), as the dialog's
        Automatic choice. ``posted``: all the dialog sent, for the fields of an edition.
        """
        require_creator(self.user)
        everyone = text_arg(data, "everyone_access")
        form = LabCreateForm(
            {
                "name": text_arg(data, "name"),
                "host": AUTO if data.get("host") in (None, AUTO) else host_value(data.get("host")),
                "description": text_arg(data, "description"),
                "tags": tags_value(data.get("tags")),
                "mode": text_arg(data, "mode") or (EVERYONE if everyone else SELECTED),
                "everyone_access": everyone,
                "shared_with": list_arg(data, "shared_with") or [],
                "share_access": text_arg(data, "share_access", "read"),
                "mgmt_network": network_value(data.get("mgmt_network")),
            },
            owner=self.user,
        )
        if not form.is_valid():
            raise invalid_form(form, "The lab was not created.")
        with transaction.atomic():
            lab = create_lab(
                form.save(commit=False),
                self.user,
                form.cleaned_data["shared_with"],
                form.cleaned_data["share_access"],
            )
            call(settings.EDITION.lab_created, lab, self.user, posted or {})
        return self.get(lab.pk)

    def import_(self, data: Mapping, upload) -> ImportOutcome:
        """Import a ``.clab.yml`` or a zip (``upload``) as a new draft lab (Import).

        Returns the outcome of the import (``outcome.lab``, ``warnings``, ``notes``). Raises
        ``Invalid`` when the form refuses a value, ``ImportRefused`` when the file makes no lab.
        """
        require_creator(self.user)
        form = LabImportForm(
            {
                "name": text_arg(data, "name"),
                "host": host_value(data.get("host")),
                "mgmt_network": network_value(data.get("mgmt_network") or FROM_FILE),
                # A lab id: a number from the API, text from the dialog.
                "replace": str(data.get("replace") or "").strip(),
            },
            {"file": upload},
            user=self.user,
        )
        if not form.is_valid():
            raise invalid_form(form, "The lab was not imported.")
        if form.cleaned_data.get("replace") is not None:
            lab = form.cleaned_data["replace"]
            text, files = form.cleaned_data["text"], form.cleaned_data.get("files")
            return self._import_into(lab, text, files, form=form)
        outcome = import_topology(
            form.cleaned_data["text"],
            form.cleaned_data.get("files"),
            name=form.cleaned_data["name"],
            host=form.cleaned_data["host"],
            owner=self.user,
            network=form.cleaned_data.get("external_network"),
            from_file=form.cleaned_data.get("mgmt_network") == FROM_FILE,
            replace=form.cleaned_data.get("replace"),
        )
        if outcome.name_error:
            form.add_error("name", outcome.name_error)
        if outcome.lab is None:
            errors = [{"title": n.title, "detail": n.detail} for n in outcome.errors]
            warnings = [{"title": n.title, "detail": n.detail} for n in outcome.warnings]
            message = outcome.name_error or (errors[0]["title"] if errors else "Not imported.")
            details = {"errors": errors, "warnings": warnings}
            if outcome.name_error:
                details["fields"] = {"name": [outcome.name_error]}
            raise ImportRefused(
                f"The lab was not imported: {message}", details=details, form=form, outcome=outcome
            )
        return outcome

    def import_into(
        self, lab_id, upload, *, dry_run: bool = False
    ) -> ImportPreview | ImportOutcome:
        """Import a ``.clab.yml`` or a zip (``upload``) into an existing lab: the Import of the
        lab menu, the Replace of the Import dialog, ``POST /labs/<id>/import`` and the MCP
        ``import_lab`` with ``replace``, under one rule.

        Write access; a draft or stopped lab takes any file, a running or degraded one a file
        that changes only its port forwards and configurations (the save refuses the rest).
        ``dry_run``: write nothing and return the ``ImportPreview`` (what the file changes, its
        errors, ``needs_stop``). Otherwise returns the ``ImportOutcome``; ``ImportRefused`` when
        the file is not imported, ``Invalid`` when the file itself is refused.
        """
        lab = self.get(lab_id, Access.WRITE)
        self._importable(lab)
        form = ClabFileForm({}, {"file": upload})
        if not form.is_valid():
            raise invalid_form(form, "The file was not imported.")
        text, files = form.cleaned_data["text"], form.cleaned_data["files"]
        return self._import_into(lab, text, files, form=form, dry_run=dry_run)

    @staticmethod
    def _importable(lab: Lab) -> None:
        """Refuse a lab whose state takes no file now (an operation in progress)."""
        if lab.state not in IMPORTABLE:
            state = lab.get_state_display().lower()
            raise Conflict(
                f"{lab.name} is {state}: import once the operation in progress ends.",
                code="refused",
            )

    def _import_into(
        self, lab: Lab, text: str, files, *, form, dry_run: bool = False
    ) -> ImportPreview | ImportOutcome:
        """Preview the file against ``lab``, then (unless ``dry_run``) replace its topology."""
        self._importable(lab)
        preview = preview_import(text, files, lab, self.user)
        if dry_run:
            return preview
        outcome = (
            ImportOutcome(errors=preview.errors, warnings=preview.warnings)
            if preview.errors
            else import_topology(text, files, name="", host=None, owner=self.user, replace=lab)
        )
        if outcome.lab is None:
            errors = [{"title": n.title, "detail": n.detail} for n in outcome.errors]
            warnings = [{"title": n.title, "detail": n.detail} for n in outcome.warnings]
            message = errors[0]["title"] if errors else "Not imported."
            raise ImportRefused(
                f"The file was not imported: {message}",
                details={"errors": errors, "warnings": warnings},
                form=form,
                outcome=outcome,
            )
        return outcome

    # Change.

    def update(self, lab_id, data: Mapping) -> Lab:
        """Change the settings of a lab (write access): ``name``, ``description``, ``tags``,
        ``update_images_at_start`` (Settings tab), and ``mgmt_network`` / ``mgmt_outbound``
        (management network, while the lab is stopped). Missing keys keep their value.

        Both forms are checked before anything is written, then saved in one transaction: a
        refused network change leaves the name and the description as they were.
        """
        lab = self.get(lab_id, Access.WRITE)
        target = moving_to(lab)
        if target:
            raise Conflict(f"Lab {lab.name} is moving to {target}: wait for the move to end.")
        general = SETTINGS_KEYS & data.keys()
        network = NETWORK_KEYS & data.keys()
        if not general and not network:
            raise BadRequest(
                "Send at least one of name, description, tags, update_images_at_start,"
                " mgmt_network, mgmt_outbound."
            )
        general_form = network_form = None
        if general:
            general_form = LabSettingsForm(
                {
                    "name": text_arg(data, "name", lab.name),
                    "description": text_arg(data, "description", lab.description),
                    "tags": tags_value(data.get("tags", lab.tags)),
                    "update_images_at_start": bool_arg(
                        data, "update_images_at_start", lab.update_images_at_start
                    ),
                },
                instance=lab,
            )
            if not general_form.is_valid():
                raise invalid_form(general_form, "The settings were not saved.")
        if network:
            # A copy of the row: each form changes its own instance.
            other = self.get(lab_id, Access.WRITE)
            current = str(other.mgmt_external_id) if other.mgmt_external_id else ISOLATED
            network_form = LabNetworkForm(
                {
                    "mgmt_network": network_value(data.get("mgmt_network", current)),
                    "mgmt_outbound": bool_arg(data, "mgmt_outbound", other.mgmt_outbound),
                },
                instance=other,
            )
            if not other.is_editable:
                network_form.is_valid()
                raise self._deployed(network_form)
            if not network_form.is_valid():
                raise invalid_form(network_form, "The management network was not saved.")
        try:
            with transaction.atomic():
                if general_form is not None:
                    update_lab(general_form.save(commit=False))
                if network_form is not None:
                    locked = Lab.objects.select_for_update().only("state").get(pk=lab.pk)
                    if not locked.is_editable:
                        raise RenameRefused(NETWORK_REFUSAL)
                    update_network(network_form.save(commit=False))
        except RenameRefused as error:
            form = network_form if str(error) == NETWORK_REFUSAL else general_form
            form.add_error("name" if form is general_form else None, str(error))
            raise Conflict(str(error), code="lab_deployed", form=form) from None
        return self.get(lab_id)

    @staticmethod
    def _deployed(form) -> Conflict:
        """Return the refusal of a network change on a deployed lab, on ``form``."""
        form.add_error(None, NETWORK_REFUSAL)
        return Conflict(NETWORK_REFUSAL, code="lab_deployed", form=form)

    def duplicate(self, lab_id, data: Mapping) -> Lab:
        """Duplicate a lab: write access and a role that creates labs, on the ``host`` of
        ``data``. The copy carries ``addresses_made_automatic``.

        Write access, not read: the copy carries the encrypted vendor licenses of the nodes,
        which a reader cannot get otherwise."""
        source = self.get(lab_id, Access.WRITE)
        require_creator(self.user)
        form = LabDuplicateForm(
            {
                "name": text_arg(data, "name"),
                "host": host_value(data.get("host")),
            },
            user=self.user,
        )
        if not form.is_valid():
            raise invalid_form(form, "The lab was not duplicated.")
        try:
            copy = duplicate_lab(
                source,
                name=form.cleaned_data["name"],
                host=form.cleaned_data["host"],
                user=self.user,
            )
        except TopologyInvalid as error:
            message = f"The topology cannot be copied on that host: {error}"
            form.add_error(None, message)
            raise Invalid(message, details=error.result.as_dict(), form=form) from None
        except TopologyError as error:
            message = f"The topology cannot be copied: {error}"
            form.add_error(None, message)
            raise Invalid(message, form=form) from None
        return copy

    # Delete.

    def delete(self, lab_id, *, forget: bool = False) -> Operation:
        """Delete a stopped or draft lab with its configurations and volumes (admin access).

        ``forget`` deletes it without its host (an offline one). Returns the operation: its
        status says whether the lab went at once or waits for the host.
        """
        lab = self.get(lab_id, Access.ADMIN)
        try:
            return delete_lab(lab, self.user, forget=forget)
        except LabActionRefused as error:
            raise Conflict(str(error), code="refused") from None


#: Refusal of a management network change while the lab is deployed.
NETWORK_REFUSAL = "Stop the lab to change its management network."
