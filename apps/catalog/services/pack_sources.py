"""Pack sources: the Git repositories packs are read from (packs in Git, phase 5)."""

import re
import shutil
from dataclasses import dataclass, field

from django.db import transaction

from apps.catalog.models import Pack, PackSource
from apps.catalog.services import pack_git, packs
from apps.catalog.services.pack_git import cache_dir
from apps.gitsync.services.keys import new_key_pair


class SourceInUse(Exception):
    """Packs are read from the source: remove them first."""


def generate_ssh_key(source: PackSource) -> str:
    """Give ``source`` a new SSH key pair (replacing any previous one); return the public key."""
    private, public = new_key_pair(f"netstudio-pack-source-{source.pk}")
    source.set_secret(private)
    source.ssh_public_key = public
    source.save(update_fields=["secret_encrypted", "ssh_public_key", "updated_at"])
    return public


def delete_source(source: PackSource) -> None:
    """Delete ``source``, its packs and its cache repository; ``SourceInUse`` while a lab applies
    one of its packs (a pack follows its repository: it is not removed on its own)."""
    with transaction.atomic():
        used = [p.name for p in source.packs.order_by("name") if packs.usage(p).in_use]
        if used:
            raise SourceInUse(
                f"{source.name}: {', '.join(used)} {'is' if len(used) == 1 else 'are'} used by a "
                "lab: remove them from the labs first."
            )
        for pack in source.packs.all():
            packs.delete_pack(pack)
        path = cache_dir(source)
        source.delete()
    shutil.rmtree(path, ignore_errors=True)


@dataclass
class SyncResult:
    """What reading a source did to its packs (``sync_packs``)."""

    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        """The few words of the toast: what changed, or that nothing did."""
        parts = []
        if self.added:
            parts.append(f"added {', '.join(self.added)}")
        if self.removed:
            parts.append(f"removed {', '.join(self.removed)} (gone from the repository)")
        if self.kept:
            parts.append(f"kept {', '.join(self.kept)}, gone from the repository but used by a lab")
        return "; ".join(parts) if parts else "no pack added or removed"


def sync_packs(source: PackSource) -> SyncResult:
    """Make the packs of ``source`` follow its default branch: every folder
    with a ``pack.json`` becomes a pack, and a pack whose folder is gone is deleted unless a lab
    applies it (it then keeps the versions it read). A folder that cannot be added (a name
    another pack has, a ``pack.json`` refused) is an error of the result, not of the read.
    ``GitError`` when the repository cannot be read."""
    found = pack_git.discover(source)
    result = SyncResult()
    have = {pack.folder: pack for pack in source.packs.all()}
    for folder in found:
        if folder in have:
            continue
        try:
            result.added.append(pack_git.add_pack(source, folder).name)
        except pack_git.GitError as exc:
            result.errors.append(f"{folder or '/'}: {exc}")
    for folder, pack in sorted(have.items()):
        if folder in found:
            continue
        if packs.usage(pack).in_use:
            result.kept.append(pack.name)
        else:
            packs.delete_pack(pack)
            result.removed.append(pack.name)
    return result


def folders_to_add(source: PackSource, found: list[str]) -> list[str]:
    """The folders of ``found`` that are not a pack of ``source`` yet."""
    taken = set(source.packs.values_list("folder", flat=True))
    return [folder for folder in found if folder not in taken]


@dataclass
class FolderRow:
    """One line of a source page: a folder of the repository and the pack added from it.

    ``pack`` is None while the folder is not added; ``found`` is False for a pack whose folder
    is no longer on the default branch (it keeps the versions it read).
    """

    folder: str
    pack: Pack | None = None
    found: bool = True


def folder_rows(found: list[str], packs: list[Pack]) -> list[FolderRow]:
    """Every folder of ``found`` with the pack added from it, then the packs whose folder is
    gone, all sorted by folder (the root, ``""``, first)."""
    by_folder = {pack.folder: pack for pack in packs}
    rows = [FolderRow(folder, by_folder.get(folder)) for folder in found]
    seen = set(found)
    rows += [FolderRow(p.folder, p, found=False) for p in packs if p.folder not in seen]
    return sorted(rows, key=lambda row: row.folder)


@dataclass
class SourceGroup:
    """The packs of one source on the Packs page; ``source`` is None for the packs kept in
    NetStudio (no source yet)."""

    source: PackSource | None
    rows: list[dict] = field(default_factory=list)

    @property
    def web(self) -> str | None:
        """The web page of the repository of the source, None when its URL gives none (a
        ``file://`` URL, an unknown form)."""
        repo = repo_web(self.source.url) if self.source is not None else None
        return repo.web if repo is not None else None


def group_by_source(rows: list[dict], sources: list[PackSource]) -> list[SourceGroup]:
    """Group the pack rows (``packs.pack_rows``) under their source, in the order of
    ``sources``; a source without a pack keeps its group. The packs with no source come last,
    in a group only when there are some."""
    groups = {source.pk: SourceGroup(source) for source in sources}
    kept = SourceGroup(None)
    for row in rows:
        source_id = row["pack"].source_id
        target = groups.get(source_id) if source_id else kept
        if target is not None:
            target.rows.append(row)
    result = list(groups.values())
    if kept.rows:
        result.append(kept)
    return result


_HTTPS_URL = re.compile(r"^https?://([^/@\s:]+)(?::\d+)?/(.+)\Z")
_SSH_URL = re.compile(r"^ssh://(?:[^@/\s]+@)?([^/:\s]+)(?::\d+)?/(.+)\Z")
_SCP_URL = re.compile(r"^(?:[A-Za-z0-9._-]+@)?([A-Za-z0-9.-]+):([^/].*)\Z")


@dataclass(frozen=True)
class RepoWeb:
    """The web page of a Git repository, read from its clone URL."""

    host: str
    path: str

    @property
    def web(self) -> str:
        """``https://<host>/<group>/<repo>``."""
        return f"https://{self.host}/{self.path}"

    @property
    def github(self) -> bool:
        """The repository is on GitHub (deploy keys only, other settings paths)."""
        return self.host == "github.com"

    def tree(self, ref: str, folder: str = "") -> str:
        """The web page of ``folder`` at ``ref`` (GitHub ``/tree/``, GitLab ``/-/tree/``)."""
        base = f"{self.web}/tree/{ref}" if self.github else f"{self.web}/-/tree/{ref}"
        return f"{base}/{folder}" if folder else base


def repo_web(url: str) -> RepoWeb | None:
    """The host and path of a clone URL (HTTPS, ``ssh://`` or ``user@host:path``), without the
    trailing ``/`` and ``.git``; None when the URL is not one of those forms."""
    url = url.strip()
    for pattern in (_HTTPS_URL, _SSH_URL, _SCP_URL):
        if match := pattern.match(url):
            host, path = match.groups()
            path = path.rstrip("/").removesuffix(".git")
            return RepoWeb(host, path) if path else None
    return None


@dataclass(frozen=True)
class AuthHint:
    """What the source form says under "Authentication": where the credential is made.

    ``link`` is the settings page of the repository (None when the URL gives none), ``kind``
    picks the sentence of ``pack/partials/source_auth_hint.html``.
    """

    kind: str
    link: str | None = None
    github: bool = False


def auth_hint(url: str, auth: str) -> AuthHint:
    """The hint for the URL and authentication typed in the source form.

    HTTPS token: a GitLab deploy token with ``read_repository`` (GitHub has none). SSH key: a
    read-only deploy key, on GitLab or GitHub.
    """
    repo = repo_web(url)
    if auth == PackSource.Auth.NONE:
        return AuthHint("none")
    if auth == PackSource.Auth.HTTPS_TOKEN:
        if repo is None or repo.github:
            return AuthHint("token")
        return AuthHint("token", f"{repo.web}/-/settings/repository#js-deploy-tokens")
    if auth == PackSource.Auth.SSH_KEY:
        if repo is None:
            return AuthHint("ssh")
        if repo.github:
            return AuthHint("ssh", f"{repo.web}/settings/keys/new", github=True)
        return AuthHint("ssh", f"{repo.web}/-/settings/repository#js-deploy-keys-settings")
    return AuthHint("read")


def folder_lines(rows: list[FolderRow]) -> list[dict]:
    """The folders of a source for its table: the folder row, and for a pack added,
    its sections (steps per stack, at its newest version read) and the labs that apply it."""
    from apps.catalog.services import packs
    from apps.labs.models import Lab

    names, tones = packs.stack_tones()
    added = [row.pack.pk for row in rows if row.pack]
    labs: dict[int, list] = {}
    for lab in Lab.objects.filter(pack_links__pack__in=added).order_by("name").distinct():
        for link in lab.pack_links.filter(pack__in=added):
            labs.setdefault(link.pack_id, []).append(lab)
    lines = []
    for row in rows:
        version = packs.current_version(row.pack) if row.pack else None
        lines.append(
            {
                "row": row,
                "pack": row.pack,
                "version": version,
                "sections": packs.section_summary(version, names, tones),
                "labs": labs.get(row.pack.pk, []) if row.pack else [],
            }
        )
    return lines
