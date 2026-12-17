"""The zip of an Import: a topology file and the files it names, as Export writes.

``read_clab_zip`` finds the ``.clab.yml`` (at the root of the zip or in one folder) and reads
it; ``ClabFiles.read_text`` then reads a ``startup-config`` file, relative to the topology
file. Nothing outside the folder of the topology is read (no ``..``, no absolute path). The
limits hold before anything is decompressed: the size of the zip, its number of entries, the
uncompressed sizes its headers give (a zip bomb is refused before it expands), and each read
stops at the limit anyway, whatever the header says.
"""

import io
import posixpath
import stat
import zipfile
from dataclasses import dataclass

#: Largest zip accepted by the Import dialog.
MAX_ZIP_BYTES = 50 * 1024 * 1024
#: Most entries in the zip.
MAX_ZIP_MEMBERS = 2000
#: Most bytes the files of the zip add up to once decompressed (from the headers).
MAX_ZIP_UNCOMPRESSED = 200 * 1024 * 1024
#: Largest topology file (the limit of a ``.clab.yml`` uploaded alone).
MAX_TOPOLOGY_BYTES = 1024 * 1024
#: Largest startup configuration file (``configs.MAX_CONFIG_BYTES``).
MAX_CONFIG_BYTES = 10 * 1024 * 1024
#: Endings of a topology file.
TOPOLOGY_SUFFIXES = (".clab.yml", ".clab.yaml")


class FileRefused(Exception):
    """The zip, or a file of it, cannot be read; the message says why."""


def _megabytes(size: int) -> str:
    """Return ``size`` in whole MB."""
    return f"{size // (1024 * 1024)} MB"


@dataclass
class ClabFiles:
    """The files of an import zip, read on demand from the folder of the topology file."""

    archive: zipfile.ZipFile
    #: Regular files of the zip, by normalized path.
    members: dict[str, zipfile.ZipInfo]
    #: Path of the topology file in the zip.
    topology_path: str
    text: str = ""

    @property
    def folder(self) -> str:
        """Folder of the topology file in the zip ("" at the root)."""
        return posixpath.dirname(self.topology_path)

    def read_bytes(self, path: str, limit: int) -> bytes:
        """Return the file ``path`` of the zip (normalized), at most ``limit`` bytes."""
        info = self.members.get(path)
        if info is None:
            raise FileRefused(f"{path} is not in the zip.")
        if info.flag_bits & 0x1:
            raise FileRefused(f"{path} is encrypted.")
        if info.file_size > limit:
            raise FileRefused(f"{path} is larger than {_megabytes(limit)}.")
        try:
            with self.archive.open(info) as handle:
                data = handle.read(limit + 1)
        except (zipfile.BadZipFile, OSError, EOFError, NotImplementedError) as exc:
            raise FileRefused(f"{path} cannot be read from the zip: {exc}") from exc
        if len(data) > limit:
            raise FileRefused(f"{path} is larger than {_megabytes(limit)}.")
        return data

    def has(self, reference: str) -> bool:
        """True when the zip holds the file ``reference``, next to the topology file."""
        path = posixpath.normpath(posixpath.join(self.folder, reference))
        return path in self.members

    def read_text(self, reference: str) -> str:
        """Return the text file ``reference`` (relative to the topology file), at most 10 MB.

        Raises ``FileRefused`` for a path outside the folder of the topology, a missing file,
        a file too large, or a file that is not UTF-8 text.
        """
        return _text(reference, self.read_file(reference, MAX_CONFIG_BYTES))

    def read_file(self, reference: str, limit: int) -> bytes:
        """Return the file ``reference`` (relative to the topology file), at most ``limit``.

        Raises ``FileRefused`` for a path outside the folder of the topology, a missing file
        or a file too large. A node file of ``binds:`` is read this way.
        """
        reference = reference.strip()
        if not reference or reference.startswith(("/", "~")) or "\\" in reference:
            raise FileRefused(f"{reference} is not a path inside the folder of the topology.")
        path = posixpath.normpath(posixpath.join(self.folder, reference))
        inside = (
            not path.startswith("../") and path != ".."
            if not self.folder
            else path.startswith(f"{self.folder}/")
        )
        if not inside:
            raise FileRefused(f"{reference} is outside the folder of the topology.")
        return self.read_bytes(path, limit)


@dataclass
class HostFiles:
    """The files a ``lab.read_topology`` read next to a topology on its host (Manage).

    ``files`` holds the content of each file the topology names (by the reference written in
    the file), ``errors`` why one could not be read: the daemon checked the paths (in the
    folder of the topology, links included) and the sizes.
    """

    files: dict[str, bytes]
    errors: dict[str, str]

    def has(self, reference: str) -> bool:
        """True when the daemon read, or tried to read, the file ``reference``."""
        return reference in self.files or reference in self.errors

    def read_file(self, reference: str, limit: int) -> bytes:
        """Return the file ``reference`` the daemon read, at most ``limit`` bytes."""
        if reference in self.errors:
            raise FileRefused(self.errors[reference])
        data = self.files.get(reference)
        if data is None:
            raise FileRefused(f"{reference} was not read on the host.")
        if len(data) > limit:
            raise FileRefused(f"{reference} is larger than {_megabytes(limit)}.")
        return data

    def read_text(self, reference: str) -> str:
        """Return the text file ``reference`` the daemon read, at most 10 MB."""
        return _text(reference, self.read_file(reference, MAX_CONFIG_BYTES))


def _text(path: str, data: bytes) -> str:
    """Return ``data`` as text; ``FileRefused`` when empty, binary or not UTF-8."""
    if not data.strip():
        raise FileRefused(f"{path} is empty.")
    if b"\x00" in data:
        raise FileRefused(f"{path} is not a text file.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise FileRefused(f"{path} is not UTF-8 text.") from None


def _is_regular(info: zipfile.ZipInfo) -> bool:
    """True for a file entry (no folder, no symbolic link)."""
    if info.is_dir():
        return False
    mode = info.external_attr >> 16
    return not (mode and stat.S_ISLNK(mode))


def read_clab_zip(data: bytes) -> ClabFiles:
    """Open the import zip ``data`` and read its topology file (see the module).

    The topology is the one ``*.clab.yml`` (or ``.clab.yaml``) at the root of the zip, else
    the one in a single folder. Raises ``FileRefused`` with the reason otherwise.
    """
    if len(data) > MAX_ZIP_BYTES:
        raise FileRefused(f"The zip is larger than {_megabytes(MAX_ZIP_BYTES)}.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
    except (zipfile.BadZipFile, OSError, EOFError) as exc:
        raise FileRefused("The file is not a zip archive.") from exc
    if len(infos) > MAX_ZIP_MEMBERS:
        raise FileRefused(f"The zip holds more than {MAX_ZIP_MEMBERS} entries.")
    if sum(info.file_size for info in infos) > MAX_ZIP_UNCOMPRESSED:
        raise FileRefused(
            f"The zip holds more than {_megabytes(MAX_ZIP_UNCOMPRESSED)} once decompressed."
        )
    members = {}
    for info in infos:
        name = info.filename.replace("\\", "/")
        if not _is_regular(info) or name.startswith("/"):
            continue
        path = posixpath.normpath(name)
        if path.startswith("../") or path == ".." or path.split("/")[0] == "__MACOSX":
            continue
        members[path] = info
    topologies = sorted(
        path
        for path in members
        if path.lower().endswith(TOPOLOGY_SUFFIXES) and path.count("/") <= 1
    )
    at_root = [path for path in topologies if "/" not in path]
    candidates = at_root or topologies
    if not candidates:
        raise FileRefused("The zip has no .clab.yml at its root or in one folder.")
    if len(candidates) > 1:
        raise FileRefused(
            f"The zip holds several topology files ({', '.join(candidates)}): keep one."
        )
    files = ClabFiles(archive=archive, members=members, topology_path=candidates[0])
    raw = files.read_bytes(files.topology_path, MAX_TOPOLOGY_BYTES)
    try:
        files.text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise FileRefused(f"{files.topology_path} is not UTF-8 text.") from None
    return files
