"""Saving and checking the containerlab parameters of a node.

Kept beside ``save.py`` and ``validation.py``: ``write_node_options`` copies the fields of a
``NodeSpec`` onto its ``Node``, ``write_node_files`` writes the ``NodeFile`` rows (matched by
id, as volumes), and ``option_issues`` lists the issues of these fields for ``validate()``.
"""

from collections.abc import Callable, Iterable

from django.db.models import CharField, Value
from django.db.models.functions import Cast, Concat

from apps.catalog.models.template_volume import is_valid_mount_path
from apps.labs.models import Node, NodeFile
from apps.labs.models.node_file import MAX_NODE_FILE_BYTES, MAX_NODE_FILES
from apps.labs.services.node_options import (
    MAX_COMMAND,
    MAX_LICENSE_BYTES,
    MAX_PASSWORD,
    MAX_STARTUP_DELAY,
    MAX_TYPE,
    MAX_USERNAME,
    advanced_problems,
    decode_file_content,
    file_name_problem,
    normalize_advanced,
    stages_problems,
)
from apps.labs.services.topology.payload import ElementId, NodeSpec, Topology, is_client_id

#: An issue: (field, code, message, blocking).
OptionIssue = tuple[str, str, str, bool]


def write_node_options(node: Node, spec: NodeSpec) -> None:
    """Copy the advanced fields of ``spec`` onto ``node`` (not saved here)."""
    node.clab_type = spec.type.strip()
    node.credentials_username = spec.credentials_username.strip()
    node.credentials_password = spec.credentials_password if node.credentials_username else ""
    if spec.license_filename is None:
        node.set_license("", "")
    elif spec.license_content is not None:
        node.set_license(spec.license_content, spec.license_filename or "license")
    node.entrypoint = spec.entrypoint.strip()
    node.cmd = spec.cmd.strip()
    node.startup_delay = spec.startup_delay
    node.stages = {stage: value for stage, value in spec.stages.items() if value}
    node.enforce_startup_config = spec.enforce_startup_config
    node.suppress_startup_config = spec.suppress_startup_config
    node.advanced = normalize_advanced(spec.advanced)


def write_node_files(
    topology: Topology, node_pk: dict[ElementId, int], remember: Callable[[ElementId, int], None]
) -> None:
    """Create, update or delete the files of each node of ``topology``, matched by id.

    Stored files first get temporary names and paths, so that two files can swap theirs.
    """
    node_ids = list(node_pk.values())
    stored = {row.pk: row for row in NodeFile.objects.filter(node_id__in=node_ids)}
    text_id = Cast("id", CharField())
    NodeFile.objects.filter(node_id__in=node_ids).update(
        name=Concat(Value("~"), text_id), path=Concat(Value("/~"), text_id)
    )
    kept = set()
    for spec in topology.nodes:
        for file_spec in spec.files:
            row = None if is_client_id(file_spec.id) else stored.get(file_spec.id)
            row = row or NodeFile()
            row.node_id = node_pk[spec.id]
            row.name = file_spec.name
            row.path = file_spec.path
            row.read_only = file_spec.read_only
            row.content = decode_file_content(file_spec.encoding, file_spec.content) or b""
            row.save()
            kept.add(row.pk)
            remember(file_spec.id, row.pk)
    NodeFile.objects.filter(node_id__in=node_ids).exclude(pk__in=kept).delete()


def option_issues(
    node: NodeSpec, node_names: Iterable[str], stored_files: set[int]
) -> list[OptionIssue]:
    """Return the issues of the advanced fields of ``node`` (field, code, message, blocking)."""
    issues: list[OptionIssue] = []
    if len(node.type) > MAX_TYPE:
        issues.append(("type", "too_long", f"Type: at most {MAX_TYPE} characters.", True))
    if len(node.credentials_username) > MAX_USERNAME:
        issues.append(
            ("credentials", "too_long", f"Username: at most {MAX_USERNAME} characters.", True)
        )
    if len(node.credentials_password) > MAX_PASSWORD:
        issues.append(
            ("credentials", "too_long", f"Password: at most {MAX_PASSWORD} characters.", True)
        )
    if node.credentials_password and not node.credentials_username.strip():
        issues.append(
            ("credentials", "password_without_user", "Enter the username of the password.", True)
        )
    if node.license_content is not None:
        if len(node.license_content.encode()) > MAX_LICENSE_BYTES:
            issues.append(("license", "too_large", "The license file is larger than 1 MB.", True))
        elif not node.license_content.strip():
            issues.append(("license", "empty", "The license file is empty.", True))
    for field_name, value in (("entrypoint", node.entrypoint), ("cmd", node.cmd)):
        if len(value) > MAX_COMMAND or "\n" in value:
            issues.append(
                (field_name, "invalid", f"One line of at most {MAX_COMMAND} characters.", True)
            )
    if "startup_delay" not in node.unreadable and not 0 <= node.startup_delay <= MAX_STARTUP_DELAY:
        issues.append(
            (
                "startup_delay",
                "invalid",
                f"Startup delay: 0 to {MAX_STARTUP_DELAY} seconds.",
                node.startup_delay < 0,
            )
        )
    for problem in stages_problems(node.stages, node.name, node_names):
        issues.append(("stages", "invalid_stages", problem, False))
    for problem in advanced_problems(node.advanced):
        issues.append(("advanced", "invalid_advanced", problem, False))
    if node.suppress_startup_config and node.enforce_startup_config:
        issues.append(
            (
                "suppress_startup_config",
                "suppress_and_enforce",
                "A node cannot both suppress and enforce its startup configuration.",
                False,
            )
        )
    issues += _file_issues(node, stored_files)
    return issues


def _file_issues(node: NodeSpec, stored_files: set[int]) -> list[OptionIssue]:
    """Issues of the files of ``node``: on the field ``files.<id>`` of each one."""
    issues: list[OptionIssue] = []
    if len(node.files) > MAX_NODE_FILES:
        issues.append(("files", "too_many", f"At most {MAX_NODE_FILES} files per node.", True))
    names: dict[str, str] = {}
    paths: dict[str, str] = {}
    for spec in node.files:
        row = f"files.{spec.id}"
        label = f"File {spec.name or '(no name)'}"
        if not is_client_id(spec.id) and spec.id not in stored_files:
            issues.append((row, "unknown_file", f"{label}: unknown file.", True))
        if problem := file_name_problem(spec.name):
            issues.append((row, "invalid_file_name", f"{label}: {problem}.", True))
        if len(spec.path) > 255 or not is_valid_mount_path(spec.path):
            issues.append(
                (
                    row,
                    "invalid_file_path",
                    f"{label}: enter an absolute path in the container, such as /launch.py.",
                    True,
                )
            )
        data = decode_file_content(spec.encoding, spec.content)
        if data is None:
            issues.append((row, "invalid_file_content", f"{label}: not valid base64.", True))
        elif len(data) > MAX_NODE_FILE_BYTES:
            issues.append((row, "too_large", f"{label}: larger than 1 MB.", True))
        if spec.name in names:
            issues.append((row, "file_name_used_twice", f"{label}: name used twice.", True))
        if spec.path in paths:
            issues.append(
                (row, "file_path_used_twice", f"{label}: {paths[spec.path]} is on that path.", True)
            )
        names.setdefault(spec.name, spec.path)
        paths.setdefault(spec.path, spec.name)
    return issues
