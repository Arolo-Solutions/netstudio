"""Saved node configurations (``NodeConfig``).

Versions are numbered per node from 1. A version holds text (``content``) or, for a binary or
multi-file configuration, a tar archive (``file``). ``add_version`` is the one way to create a
version: upload here, extraction and Git pull later reuse it.

Changing what a node boots with (``set_startup``, ``reset_startup``, deleting the chosen version)
increments ``Lab.topology_version``: the studio sends the startup choice with the topology, so a
studio opened before the change gets a conflict instead of writing the old choice back.
"""

import difflib
import hashlib
import io
import logging
import posixpath
import tarfile
import zipfile
from dataclasses import dataclass

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, F
from django.utils import timezone

from apps.core import events
from apps.labs.models import Lab, Node, NodeConfig
from apps.labs.services.clab import render_clab_yaml, startup_file_paths
from apps.labs.services.node_options import lab_file_contents
from apps.labs.services.stack_files import MANIFEST_NAME, manifest_text

logger = logging.getLogger(__name__)

#: Versions kept per node by the nightly retention, pinned ones aside.
KEEP_VERSIONS = 20
#: Largest configuration file accepted by an upload.
MAX_CONFIG_BYTES = 10 * 1024 * 1024
#: Most members read from a configuration tar archive (a tar of empty files is a bomb too).
MAX_TAR_MEMBERS = 10_000
#: Longest text shown or compared for one version (view, diff).
MAX_SHOWN_CHARS = 512 * 1024


class ConfigRefused(Exception):
    """A configuration change NetStudio refuses, with the reason for the user."""


@dataclass(frozen=True)
class AddResult:
    """What ``add_version`` did: the new version, or the latest one when nothing changed."""

    config: NodeConfig
    created: bool


def _lock_lab(lab_id: int) -> None:
    """Lock the lab row (inside a transaction): serialises versions and startup changes."""
    Lab.objects.select_for_update().filter(pk=lab_id).first()


def _bump_topology(lab_id: int) -> None:
    """Increment the topology version of the locked lab (see the module docstring)."""
    Lab.objects.filter(pk=lab_id).update(
        topology_version=F("topology_version") + 1, updated_at=timezone.now()
    )


def _delete_file_later(config: NodeConfig) -> None:
    """Remove the tar of ``config`` from the storage once the transaction commits."""
    if config.file:
        name, storage = config.file.name, config.file.storage
        transaction.on_commit(lambda: storage.delete(name))


def parse_config(data: bytes) -> tuple[str, bytes | None]:
    """Return ``(text, None)`` for a text file, ``("", data)`` for a tar archive.

    Raises ``ConfigRefused`` for an empty file, a file too large or a binary that is not a tar,
    and for a tar whose files add up to more than ``MAX_CONFIG_BYTES`` once decompressed (a
    small ``.tar.gz`` can expand to gigabytes in the view, the diff and the zip).
    """
    if not data:
        raise ConfigRefused("The file is empty.")
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigRefused(f"The file is larger than {MAX_CONFIG_BYTES // (1024 * 1024)} MB.")
    if b"\x00" not in data:
        try:
            return data.decode("utf-8"), None
        except UnicodeDecodeError:
            pass
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            _members(archive)
    except (tarfile.TarError, EOFError) as exc:
        raise ConfigRefused(
            "Not a text configuration nor a tar archive (multi-file configurations)."
        ) from exc
    return "", data


def config_bytes(config: NodeConfig) -> bytes:
    """Return the stored bytes of ``config``: its text, or its tar archive."""
    if config.file:
        with config.file.open("rb") as file:
            return file.read()
    return config.content.encode()


def _members(archive: tarfile.TarFile) -> list[tarfile.TarInfo]:
    """Return the members of ``archive``, read one by one up to the limits.

    Raises ``ConfigRefused`` past ``MAX_TAR_MEMBERS`` members or when the regular files add up
    to more than ``MAX_CONFIG_BYTES`` (their sizes are in the headers: nothing is read yet).
    """
    members, total = [], 0
    for member in archive:
        members.append(member)
        if member.isfile():
            total += member.size
        if total > MAX_CONFIG_BYTES:
            raise ConfigRefused(
                f"The archive holds more than {MAX_CONFIG_BYTES // (1024 * 1024)} MB once"
                " decompressed."
            )
        if len(members) > MAX_TAR_MEMBERS:
            raise ConfigRefused(f"The archive holds more than {MAX_TAR_MEMBERS} files.")
    return members


def _tar_files(data: bytes) -> list[tuple[str, bytes]]:
    """Return the regular files of a tar archive as ``(safe relative path, bytes)``.

    Absolute paths and ``..`` are dropped, so a path never leaves the node folder. Raises
    ``ConfigRefused`` for an archive past the limits of ``_members`` (one stored before they
    were checked at upload).
    """
    files = []
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in _members(archive):
            path = posixpath.normpath(member.name.lstrip("/"))
            if not member.isfile() or path.startswith("..") or path in ("", "."):
                continue
            extracted = archive.extractfile(member)
            files.append((path, extracted.read() if extracted else b""))
    return sorted(files)


def config_text(config: NodeConfig) -> str:
    """Return ``config`` as text, to view or compare: a tar shows each file under its path.

    Long texts are cut at ``MAX_SHOWN_CHARS`` (the download keeps everything).
    """
    if not config.file:
        text = config.content
    else:
        parts = []
        try:
            files = _tar_files(config_bytes(config))
        except ConfigRefused as exc:
            return f"[not shown: {exc} Download the version to see it.]\n"
        for path, data in files:
            if b"\x00" in data:
                parts.append(f"### {path} (binary, {len(data)} bytes)\n")
                continue
            parts.append(f"### {path}\n{data.decode('utf-8', errors='replace')}")
            if not parts[-1].endswith("\n"):
                parts[-1] += "\n"
        text = "".join(parts)
    if len(text) > MAX_SHOWN_CHARS:
        return text[:MAX_SHOWN_CHARS] + "\n[cut: download the version to see all of it]\n"
    return text


def download_name(config: NodeConfig) -> str:
    """Return the file name of a downloaded version: ``spine1-v3.cfg`` or ``fw1-v2.tar``."""
    extension = "tar" if config.file else "cfg"
    return f"{config.node.name}-v{config.version}.{extension}"


def add_version(
    node: Node,
    data: bytes,
    origin: str,
    user=None,
    comment: str = "",
    git_commit: str = "",
) -> AddResult:
    """Save ``data`` as the next version of ``node``, unless it equals the latest version.

    Same sha256 as the latest version: nothing is written (no duplicate versions).
    Raises ``ConfigRefused`` for a node without configurations (apps) or a refused file. A
    router or firewall whose kind does not extract (``cisco_xrd``) keeps versions like any
    other: an upload, an Import, Manage or Git gives them.
    """
    if not node.template.keeps_configs:
        raise ConfigRefused(f"{node.name} has no saved configurations (apps have none).")
    text, archive = parse_config(data)
    digest = hashlib.sha256(data).hexdigest()
    config = None
    try:
        with transaction.atomic():
            _lock_lab(node.lab_id)
            latest = NodeConfig.objects.filter(node=node).order_by("-version").first()
            if latest is not None and latest.sha256 == digest:
                return AddResult(latest, False)
            config = NodeConfig(
                node=node,
                version=(latest.version + 1) if latest else 1,
                content=text,
                sha256=digest,
                origin=origin,
                comment=comment.strip()[:500],
                created_by=user if user is not None and user.is_authenticated else None,
                git_commit=git_commit,
            )
            if archive is not None:
                name = f"lab{node.lab_id}-{node.name}-v{config.version}.tar"
                config.file.save(name, ContentFile(archive), save=False)
            config.save()
    except Exception:
        if config is not None and config.file:
            config.file.storage.delete(config.file.name)
        raise
    logger.info("Node %s: configuration v%s saved (%s)", node.pk, config.version, origin)
    return AddResult(config, True)


def _tell(config: NodeConfig, what: str) -> None:
    """Record an event about a saved configuration."""
    target = f"Node {config.node.name}, lab {config.node.lab.name}"
    changes = [(f"Configuration v{config.version}", "", what)]
    events.record("lab.config_changed", target, changes=changes)


def set_pinned(config: NodeConfig, pinned: bool) -> None:
    """Pin ``config`` (the nightly retention keeps it) or unpin it."""
    if config.pinned == pinned:
        return
    NodeConfig.objects.filter(pk=config.pk).update(pinned=pinned, updated_at=timezone.now())
    config.pinned = pinned
    _tell(config, "pinned" if pinned else "unpinned")


def delete_version(config: NodeConfig) -> bool:
    """Delete ``config`` and its file. Return True when its node booted with it.

    A node whose chosen version is deleted goes back to its latest saved version.
    """
    with transaction.atomic():
        _lock_lab(config.node.lab_id)
        chosen = Node.objects.filter(
            pk=config.node_id, startup_choice=Node.StartupChoice.VERSION, startup_version=config
        ).update(
            startup_choice=Node.StartupChoice.LATEST,
            startup_version=None,
            updated_at=timezone.now(),
        )
        if chosen:
            _bump_topology(config.node.lab_id)
        _delete_file_later(config)
        config.delete()
        _tell(config, "deleted")
    logger.info("Node %s: configuration v%s deleted", config.node_id, config.version)
    return bool(chosen)


def set_startup(node: Node, choice: str, version: NodeConfig | None = None) -> None:
    """Set what ``node`` boots with at the next start.

    ``version`` is required for ``Node.StartupChoice.VERSION`` and must be a version of
    ``node``; it is ignored otherwise.
    """
    if choice not in Node.StartupChoice.values:
        raise ConfigRefused("Unknown startup configuration.")
    if choice == Node.StartupChoice.VERSION:
        if version is None or version.node_id != node.pk:
            raise ConfigRefused(f"Pick a saved version of {node.name}.")
    else:
        version = None
    with transaction.atomic():
        _lock_lab(node.lab_id)
        Node.objects.filter(pk=node.pk).update(
            startup_choice=choice, startup_version=version, updated_at=timezone.now()
        )
        _bump_topology(node.lab_id)
    node.startup_choice = choice
    node.startup_version = version


def reset_startup(lab: Lab) -> int:
    """Make every node of ``lab`` boot with its template default. Return the count."""
    with transaction.atomic():
        _lock_lab(lab.pk)
        count = lab.nodes.update(
            startup_choice=Node.StartupChoice.TEMPLATE,
            startup_version=None,
            updated_at=timezone.now(),
        )
        _bump_topology(lab.pk)
    logger.info("Lab %s: %s nodes reset to their template default", lab.pk, count)
    return count


def boot_config(node: Node) -> NodeConfig | None:
    """Return the saved version ``node`` boots with at the next start, or None (template)."""
    if node.startup_choice == Node.StartupChoice.VERSION:
        return node.startup_version
    if node.startup_choice == Node.StartupChoice.LATEST:
        return NodeConfig.objects.filter(node=node).order_by("-version").first()
    return None


#: Kinds whose JSON startup-config containerlab substitutes twice: SR Linux reads the file
#: through ``SubstituteEnvsAndTemplate`` to detect its format, then ``GenerateConfig`` passes the
#: result through it again (containerlab 0.81.1 ``nodes/srl/srl.go``; a CLI file is applied
#: after the first pass only).
TWICE_FOR_JSON_KINDS = frozenset({"nokia_srlinux", "srl"})


def escape_startup_text(text: str, passes: int = 1) -> str:
    """Return ``text`` escaped so that containerlab gives back exactly ``text``.

    containerlab passes a ``startup-config`` file through ``envsubst`` then Go
    ``text/template`` (``utils.SubstituteEnvsAndTemplate``): ``${HOME}`` would become
    the daemon's home and ``{{`` would start a template action. Each ``{{`` becomes the action
    ``{{"{{"}}``, which prints ``{{``; then each ``$`` is doubled, since ``envsubst`` turns
    ``$$`` into ``$`` (the action holds no ``$``, so the order does not matter). ``passes`` is
    the number of times containerlab substitutes the file: the escape is applied that often.
    """
    for _ in range(passes):
        text = text.replace("{{", '{{"{{"}}').replace("$", "$$")
    return text


def unescape_startup_text(text: str, passes: int = 1) -> str:
    """Return the text ``escape_startup_text(text, passes)`` was made from (Export, Import)."""
    for _ in range(passes):
        text = text.replace("$$", "$").replace('{{"{{"}}', "{{")
    return text


def startup_passes(kind: str, text: str) -> int:
    """Return how many times containerlab substitutes the startup-config ``text`` of ``kind``.

    Twice for an SR Linux JSON file (``TWICE_FOR_JSON_KINDS``: the first non-blank character is
    ``{``, the test containerlab makes on the substituted text, which is ``text``), else once.
    """
    if kind in TWICE_FOR_JSON_KINDS and text.lstrip(" \t\r\n").startswith("{"):
        return 2
    return 1


def startup_bytes(config: NodeConfig) -> bytes:
    """Return the ``configs/<node>.cfg`` a start writes for the saved version ``config``.

    A text version is escaped (``escape_startup_text``, as many times as the node's kind
    substitutes it) so the node boots with the exact saved text; a tar version is sent as it is.
    """
    if config.file:
        return config_bytes(config)
    passes = startup_passes(config.node.template.kind, config.content)
    return escape_startup_text(config.content, passes).encode()


def startup_content(node: Node) -> bytes | None:
    """Return the startup configuration ``node`` boots with, or None.

    The saved version of ``boot_config`` (``startup_bytes``), else the template default when it
    is not empty, sent as it is: a template default may use containerlab variables such as
    ``{{ .ShortName }}`` on purpose.
    """
    config = boot_config(node)
    if config is not None:
        return startup_bytes(config)
    default = node.template.startup_config
    return default.encode() if default.strip() else None


def export_zip(lab: Lab) -> bytes:
    """Return the Export of ``lab``: ``<lab>.clab.yml``, its startup files and
    ``netstudio.json`` (the stack instances, ``stack_files``).

    The files are the ones a start writes next to the topology file (``configs/<node>.cfg``,
    from the stored versions or the template default, escaped as a start sends them, and the
    node files, ``files/<node>/<name>``); the YAML points only at those. The packs of the lab, at
    their pinned version, go under ``packs/<slug>/``. The data of the volumes, the license
    files and the secrets of the instances are not exported.
    """
    paths = startup_file_paths(lab)
    files = {}
    for node in lab.nodes.select_related("template", "startup_version").order_by("name"):
        if node.name not in paths:
            continue
        content = startup_content(node)
        if content is not None:
            files[node.name] = content
    paths = {name: path for name, path in paths.items() if name in files}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{lab.name}.clab.yml", render_clab_yaml(lab, paths, instance_labels=True))
        # The stack instances: their definition and settings, never their secrets.
        if (instances := manifest_text(lab)) is not None:
            archive.writestr(MANIFEST_NAME, instances)
        for name, content in files.items():
            archive.writestr(paths[name], content)
        # Node files, bound by the YAML; never the license files.
        for path, content in lab_file_contents(lab):
            archive.writestr(path, content)
        # The packs of the lab, each at the version it is pinned to, laid out as in their
        # repository (``packs/<slug>/pack.json`` and ``files/``) so the export is self contained.
        from apps.catalog.services.packs import version_layout
        from apps.labs.services.lab_packs import links, version_or_none

        for link in links(lab):
            version = version_or_none(link)
            if version is None:
                continue
            for relative, content in version_layout(link.pack, version).items():
                archive.writestr(f"packs/{link.pack.slug}/{relative}", content)
    return buffer.getvalue()


def diff_lines(old: NodeConfig, new: NodeConfig) -> list[str]:
    """Return the unified diff of two versions, ``old`` to ``new`` (``difflib``)."""
    return list(
        difflib.unified_diff(
            config_text(old).splitlines(),
            config_text(new).splitlines(),
            fromfile=f"v{old.version}",
            tofile=f"v{new.version}",
            lineterm="",
        )
    )


def configs_zip(lab: Lab) -> bytes:
    """Return a zip of the latest saved version of every node of ``lab``.

    Text versions are ``configs/<node>.cfg``; a tar version is extracted into
    ``configs/<node>/``, as in the Git repository. Nodes without a version are left
    out.
    """
    buffer = io.BytesIO()
    nodes = lab.nodes.with_configs().order_by("name")
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for node in nodes:
            config = NodeConfig.objects.filter(node=node).order_by("-version").first()
            if config is None:
                continue
            if not config.file:
                archive.writestr(f"configs/{node.name}.cfg", config.content)
                continue
            data = config_bytes(config)
            try:
                files = _tar_files(data)
            except ConfigRefused:
                # Too large to extract: the archive goes in as it is.
                archive.writestr(f"configs/{node.name}.tar", data)
                continue
            for path, content in files:
                archive.writestr(f"configs/{node.name}/{path}", content)
    return buffer.getvalue()


def prune_versions(keep: int = KEEP_VERSIONS) -> int:
    """Delete the unpinned versions beyond the last ``keep`` of each node.

    The ``keep`` newest versions of a node are kept, pinned or not; older ones are deleted
    unless pinned or chosen as the node's startup version. Returns the number deleted.
    """
    deleted = 0
    crowded = (
        Node.objects.annotate(version_count=Count("configs"))
        .filter(version_count__gt=keep)
        .values_list("pk", "startup_version_id")
    )
    for node_id, startup_version_id in crowded:
        old = (
            NodeConfig.objects.filter(node_id=node_id, pinned=False)
            .exclude(
                pk__in=NodeConfig.objects.filter(node_id=node_id)
                .order_by("-version")
                .values("pk")[:keep]
            )
            .order_by("version")
        )
        if startup_version_id is not None:
            old = old.exclude(pk=startup_version_id)
        with transaction.atomic():
            for config in old.select_for_update():
                _delete_file_later(config)
                config.delete()
                deleted += 1
    logger.info("Configuration retention: %s versions deleted", deleted)
    return deleted
