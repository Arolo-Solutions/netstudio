"""Import a ``.clab.yml`` (or a zip of one and its files) as a new draft lab.

The steps of the Import dialog, shared by the dialog (``labs.views.create``) and the public
API: the file is read by ``parse_clab_yaml``, with the files of the zip for
the ``startup-config`` files, which become the first saved version of each node (origin
"Import"). The lab subnet is reserved at once and the fixed addresses moved into it
(``readdress``), unless the lab goes on an external network of the host: the fixed addresses
are then kept (``keep_external``).
"""

from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.db import transaction

from apps.core.allowed import denied_templates
from apps.labs.models import Lab, NodeConfig
from apps.labs.services.clab import (
    Notice,
    import_lab,
    keep_external,
    parse_clab_yaml,
    readdress,
    replace_lab,
)
from apps.labs.services.external import matching_network
from apps.labs.services.topology import PayloadError, TopologyError, TopologyInvalid

#: A running lab takes an import that changes only its port forwards and configurations:
#: the save refuses anything else (``TopologyReadOnly``).
RUNNING_STATES = (Lab.State.RUNNING, Lab.State.DEGRADED)
#: States in which a lab takes a file: draft and stopped, and running for its port forwards and
#: configurations only. The one rule of the Import of the lab menu, the Replace of the Import
#: dialog, the REST API and the MCP tools.
IMPORTABLE = (Lab.State.DRAFT, Lab.State.STOPPED, *RUNNING_STATES)

#: Why a lab without a name cannot be imported.
NO_NAME = "The file has no top-level name. Type a lab name."


@dataclass
class ImportOutcome:
    """What an import did: the new lab, or why there is none.

    ``name_error`` is an error on the typed name (or the missing name); ``errors`` are the
    reasons the file was not imported; ``warnings`` what the file had and the lab does not;
    ``notes`` the one-line summary of the warnings of an imported lab.
    """

    lab: Lab | None = None
    #: The nodes of the replaced lab the file does not have (deleted), for a replace.
    removed: list[str] = field(default_factory=list)
    errors: list[Notice] = field(default_factory=list)
    warnings: list[Notice] = field(default_factory=list)
    name_error: str = ""
    notes: list[str] = field(default_factory=list)


def import_topology(
    text: str,
    files,
    *,
    name: str,
    host,
    owner,
    network=None,
    from_file: bool = False,
    replace: Lab | None = None,
) -> ImportOutcome:
    """Import ``text`` as a new lab named ``name`` (empty: the name of the file) on ``host``.

    ``network`` is the external network chosen for the lab (None: isolated); ``from_file``
    takes the external network the file names when the host declares it. Nothing is written
    when the outcome has no lab.

    ``replace``: a draft or stopped lab whose topology the file replaces: it keeps its name, host,
    subnet, external network, Git link and shares; ``name``, ``host`` and ``network`` are not used.
    """
    if replace is not None:
        return _replace(text, files, replace, owner)
    result = parse_clab_yaml(text, files, host, denied=denied_templates(owner))
    typed = name.strip()
    name = typed or result.name
    outcome = ImportOutcome(warnings=list(result.warnings))
    if not name:
        outcome.name_error = NO_NAME
    if not result.ok:
        outcome.errors = list(result.errors)
        return outcome
    if not name:
        return outcome
    lab = Lab(name=name, host=host, owner=owner)
    try:
        lab.full_clean(exclude=["owner"])
    except ValidationError as exc:
        message = " ".join(exc.messages)
        if typed:
            outcome.name_error = message
        else:
            detail = f"{message} Type another name above."
            outcome.errors = [Notice(f"The name {name} cannot be used", detail)]
            outcome.warnings = []
        return outcome
    if from_file:
        # The external network the file names, when the host declares it.
        network = matching_network(lab.host, result.old_network)
    try:
        with transaction.atomic():
            if network is not None:
                keep_external(result, lab, network)
            else:
                readdress(result, lab)
            saved = import_lab(
                result,
                lab,
                owner,
                startup_configs=result.startup_configs,
                config_origin=NodeConfig.Origin.IMPORT,
            )
    except TopologyInvalid as exc:
        outcome.errors = [
            Notice("The topology cannot be saved", issue.message) for issue in exc.result.blocking
        ]
        return outcome
    except (PayloadError, TopologyError) as exc:
        outcome.errors = [Notice("The topology cannot be saved", str(exc))]
        outcome.warnings = []
        return outcome
    outcome.lab = lab
    outcome.notes = [notice.title for notice in result.warnings] + result.notes
    if count := len(saved.validation.errors):
        outcome.notes.append(
            f"{count} topology {'error' if count == 1 else 'errors'} to fix in the studio"
        )
    return outcome


def _replace(text: str, files, lab: Lab, owner) -> ImportOutcome:
    """Replace the topology of ``lab`` with the file (``import_topology`` with ``replace``)."""
    with transaction.atomic():
        lab = (
            Lab.objects.select_for_update(of=("self",))
            .select_related("host", "mgmt_external")
            .get(pk=lab.pk)
        )
        outcome = ImportOutcome()
        if not lab.is_editable and lab.state not in RUNNING_STATES:
            outcome.errors = [
                Notice(
                    f"{lab.name} is {lab.get_state_display().lower()}",
                    "Only a draft, stopped or running lab can be replaced: wait for the"
                    " operation in progress to end.",
                )
            ]
            return outcome
        result = parse_clab_yaml(
            text, files, lab.host, replacing=lab, denied=denied_templates(owner)
        )
        outcome.warnings = list(result.warnings)
        if not result.ok:
            outcome.errors = list(result.errors)
            return outcome
        try:
            with transaction.atomic():
                if lab.mgmt_external is not None:
                    keep_external(result, lab, lab.mgmt_external)
                else:
                    readdress(result, lab)
                saved, removed = replace_lab(
                    result,
                    lab,
                    owner,
                    startup_configs=result.startup_configs,
                    config_origin=NodeConfig.Origin.IMPORT,
                )
        except TopologyInvalid as exc:
            outcome.errors = [
                Notice("The topology cannot be saved", issue.message)
                for issue in exc.result.blocking
            ]
            return outcome
        except (PayloadError, TopologyError) as exc:
            outcome.errors = [Notice("The topology cannot be saved", str(exc))]
            outcome.warnings = []
            return outcome
    outcome.lab = lab
    outcome.removed = removed
    outcome.notes = [notice.title for notice in result.warnings] + result.notes
    if removed:
        outcome.notes.append(f"Removed (not in the file): {', '.join(removed)}")
    if count := len(saved.validation.errors):
        outcome.notes.append(
            f"{count} topology {'error' if count == 1 else 'errors'} to fix in the studio"
        )
    return outcome


@dataclass
class ImportPreview:
    """What importing a file into an existing lab would change (Import of the lab menu).

    ``changes`` are the lines of the lab activity (``Node added: r3``, ``Port forward added:
    ...``); ``configs`` the nodes whose ``startup-config`` becomes a new version. ``needs_stop``:
    the lab runs and a change is not a port forward or a configuration, so it must be stopped
    first. Nothing is written.
    """

    errors: list[Notice] = field(default_factory=list)
    warnings: list[Notice] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    configs: list[str] = field(default_factory=list)
    needs_stop: bool = False

    @property
    def empty(self) -> bool:
        """True when the file changes nothing in the lab."""
        return not (self.changes or self.configs)


def preview_import(text: str, files, lab: Lab, user=None) -> ImportPreview:
    """Return what the import of the file into ``lab`` by ``user`` would change
    (``ImportPreview``)."""
    # Imported here: the topology package imports this module through the views.
    import hashlib

    from apps.labs.models import PortForward
    from apps.labs.services.import_replace import map_onto
    from apps.labs.services.topology.changes import topology_changes
    from apps.labs.services.topology.payload import lab_payload, parse_payload

    preview = ImportPreview()
    result = parse_clab_yaml(text, files, lab.host, replacing=lab, denied=denied_templates(user))
    preview.warnings = list(result.warnings)
    if not result.ok:
        preview.errors = list(result.errors)
        return preview
    if lab.mgmt_external is not None:
        keep_external(result, lab, lab.mgmt_external)
    else:
        readdress(result, lab)
    map_onto(result.payload, lab, result.startup_configs or {})
    deployed = not lab.is_editable
    removing = frozenset(
        lab.port_forwards.filter(status=PortForward.Status.PENDING_REMOVE).values_list(
            "pk", flat=True
        )
    )
    try:
        after = parse_payload(result.payload)
    except PayloadError as exc:
        preview.errors = [Notice("The topology cannot be saved", str(exc))]
        return preview
    lines = topology_changes(parse_payload(lab_payload(lab)), after, deployed, removing)
    # The file has no layout: where the nodes are drawn is not a change of the import.
    preview.changes = [line for line in lines if line != "Nodes moved"]
    preview.needs_stop = deployed and any(
        not line.startswith("Port forward") for line in preview.changes
    )
    nodes = {node.name: node for node in lab.nodes.all()}
    for name, config in sorted((result.startup_configs or {}).items()):
        node = nodes.get(name)
        latest = node and NodeConfig.objects.filter(node=node).order_by("-version").first()
        digest = hashlib.sha256(config.encode()).hexdigest()
        if latest is None or latest.sha256 != digest:
            preview.configs.append(name)
    return preview
