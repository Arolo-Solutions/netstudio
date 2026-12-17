"""The CRUD of the saved configurations of a lab, once, for the UI, the REST API and the MCP
tools: list, read one version, upload one, extract now.

``ConfigCrud(user)`` reads with read access on the lab and writes with write access. Its data
is a plain dict; its refusals are ``DomainError`` (``Invalid`` carries the bound form).
"""

from collections.abc import Mapping

from django.http import QueryDict

from apps.core.args import text_arg
from apps.core.errors import BadRequest, Conflict, Invalid, NotFound, invalid_form
from apps.labs.forms import ConfigEditForm, ConfigUploadForm
from apps.labs.models import Node, NodeConfig
from apps.labs.services.access import Access, lab_for, node_of
from apps.labs.services.configs import (
    AddResult,
    ConfigRefused,
    add_version,
    configs_zip,
    delete_version,
    diff_lines,
    reset_startup,
    set_pinned,
    set_startup,
)
from apps.labs.services.console_text import save_ascii_copy
from apps.labs.services.lifecycle_crud import run
from apps.operations.models import Operation
from apps.operations.services import extract_configs
from apps.operations.services.labs import MAX_COMMENT


class ConfigCrud:
    """What ``user`` may read, upload and extract on the configurations of labs."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def versions(self, lab_id) -> tuple:
        """Return the lab and, for each router or firewall, its saved versions newest first
        (read access): ``[(node, versions)]``."""
        lab = lab_for(self.user, lab_id)
        rows = []
        for node in lab.nodes.select_related("template").order_by("name"):
            if not node.template.keeps_configs:
                continue
            versions = node.configs.select_related("node", "created_by").order_by("-version")
            rows.append((node, list(versions)))
        return lab, rows

    def get(self, lab_id, node_ref, version="latest") -> NodeConfig:
        """Return one saved version of a node (``latest`` by default), read access."""
        lab = lab_for(self.user, lab_id)
        node = node_of(lab, node_ref)
        versions = NodeConfig.objects.select_related("node", "created_by").filter(node=node)
        if version in (None, "", "latest"):
            config = versions.order_by("-version").first()
        else:
            try:
                number = int(version)
            except TypeError, ValueError:
                raise BadRequest("version must be a version number or latest.") from None
            config = versions.filter(version=number).first()
        if config is None:
            raise NotFound(f"No saved configuration {version} for {node.name}.")
        return config

    def diff(self, lab_id, node_ref, old=None, new="latest") -> tuple[NodeConfig, NodeConfig, list]:
        """Return two saved versions of a node and the unified diff from ``old`` to ``new``
        (read access), as the Compare panel: ``new`` defaults to the latest version, ``old`` to
        the version before ``new``."""
        newer = self.get(lab_id, node_ref, new)
        if old in (None, ""):
            older = (
                NodeConfig.objects.select_related("node", "created_by")
                .filter(node=newer.node, version__lt=newer.version)
                .order_by("-version")
                .first()
            )
            if older is None:
                raise NotFound(f"{newer.node.name} has no version before v{newer.version}.")
        else:
            older = self.get(lab_id, node_ref, old)
        return older, newer, diff_lines(older, newer)

    def zip(self, lab_id) -> tuple[str, bytes]:
        """Return the name of a lab and the zip of the latest version of each node (read
        access), as the Download all button of the Configurations tab."""
        lab = lab_for(self.user, lab_id)
        return lab.name, configs_zip(lab)

    def upload(self, lab_id, node_ref, data: Mapping, upload) -> AddResult:
        """Save ``upload`` (a file) as the next version of a node, with the checks of
        the upload dialog; the same file as the latest version saves nothing (``created``
        false). ``comment`` goes on the version."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        node = node_of(lab, node_ref)
        form_data = QueryDict(mutable=True)
        form_data["comment"] = text_arg(data, "comment")
        form = ConfigUploadForm(form_data, {"file": upload})
        if not form.is_valid():
            raise invalid_form(form, "The configuration was not saved.")
        try:
            return add_version(
                node,
                form.cleaned_data["file"].read(),
                NodeConfig.Origin.UPLOAD,
                self.user,
                form.cleaned_data["comment"],
            )
        except ConfigRefused as error:
            form.add_error("file", str(error))
            raise Invalid(
                str(error), details={"fields": {"file": [str(error)]}}, form=form
            ) from None

    def edit(self, lab_id, node_ref, data: Mapping) -> AddResult:
        """Save the edited text ``content`` as the next version of a node; the same text as the
        latest version saves nothing (``created`` false). ``comment`` goes on the version."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        node = node_of(lab, node_ref)
        form = ConfigEditForm(
            {"content": data.get("content", ""), "comment": text_arg(data, "comment")}
        )
        if not form.is_valid():
            raise invalid_form(form, "The configuration was not saved.")
        try:
            return add_version(
                node,
                form.cleaned_data["content"].encode(),
                NodeConfig.Origin.EDIT,
                self.user,
                form.cleaned_data["comment"],
            )
        except ConfigRefused as error:
            form.add_error("content", str(error))
            raise Invalid(
                str(error), details={"fields": {"content": [str(error)]}}, form=form
            ) from None

    def extract(self, lab_id, data: Mapping) -> tuple[Operation, Node | None]:
        """Extract configurations now, without stopping: every node that extracts, or
        ``node`` only; ``comment`` goes on the versions. Returns the operation and the node."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        node = node_of(lab, data["node"]) if data.get("node") not in (None, "") else None
        comment = text_arg(data, "comment", limit=MAX_COMMENT)
        operation = run(lambda: extract_configs(lab, self.user, node=node, comment=comment))
        return operation, node

    # Changes of one saved version or of the startup choice.

    def _config(self, lab, config_id) -> NodeConfig:
        """Return the saved version ``config_id`` of a node of ``lab`` (404 otherwise)."""
        try:
            pk = int(config_id)
        except TypeError, ValueError:
            raise NotFound("No saved configuration matches the given id.") from None
        config = (
            NodeConfig.objects.select_related("node", "node__lab", "node__template")
            .filter(pk=pk, node__lab=lab)
            .first()
        )
        if config is None:
            raise NotFound("No saved configuration matches the given id.")
        return config

    def pin(self, lab_id, config_id, pinned: bool | None = None) -> NodeConfig:
        """Pin a version (the retention never deletes it) or unpin it; ``pinned`` None flips it."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        config = self._config(lab, config_id)
        set_pinned(config, (not config.pinned) if pinned is None else bool(pinned))
        return config

    def delete(self, lab_id, config_id) -> tuple[NodeConfig, bool]:
        """Delete a version and its file. Returns it and whether its node booted with it (the node
        then boots with its latest saved version)."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        config = self._config(lab, config_id)
        return config, delete_version(config)

    def ascii_copy(self, lab_id, config_id) -> AddResult:
        """Save the ASCII transliteration of a version as the next version of its node (a
        multi-file version, or one that is ASCII already, is a 409 ``refused``)."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        config = self._config(lab, config_id)
        try:
            return save_ascii_copy(config, self.user)
        except ConfigRefused as error:
            raise Conflict(str(error), code="refused") from None

    def set_startup(self, lab_id, node_ref, value) -> tuple[Node, NodeConfig | None]:
        """Choose what a node boots with at the next start: ``latest``, ``template`` or the id of
        one of its saved versions. Returns the node and the version chosen, if any."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        node = node_of(lab, node_ref)
        value = "" if value is None else str(value)
        version = None
        if value in (Node.StartupChoice.LATEST, Node.StartupChoice.TEMPLATE):
            choice = value
        else:
            choice = Node.StartupChoice.VERSION
            # A pk past the PostgreSQL integer range would raise DataError: refuse it the same.
            valid = value.isdigit() and int(value) < 2**31
            version = node.configs.filter(pk=int(value)).first() if valid else None
        try:
            set_startup(node, choice, version)
        except ConfigRefused as error:
            raise Conflict(str(error), code="refused") from None
        return node, version

    def reset_startup(self, lab_id) -> int:
        """Make every node boot with its template default; saved versions are kept. Returns the
        number of nodes."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        return reset_startup(lab)
