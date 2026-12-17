"""vrnetlab recipes: the table of known recipes and their discovery at a commit.

A vrnetlab repository (upstream ``srl-labs/vrnetlab``, or a fork of it)
holds one recipe per platform: a ``<vendor>/<platform>`` folder (a few, such as ``ubuntu``, sit
at the top) with a ``Makefile`` and a ``docker/`` folder, plus shared files at the top
(``makefile.include``, ``vrnetlab-base.dockerfile``, ``common/``...). ``make docker-image`` in
the recipe folder builds an image from the vendor disk image placed next to the ``Makefile``
under the name the ``Makefile`` expects.

NetStudio keeps what it knows of each recipe in ``KNOWN_RECIPES``: the containerlab kind of the
image, which file of a vendor zip is the disk image, the name the ``Makefile`` expects, the make
target, the name of the image ``make`` produces, and whether ``make`` boots the VM (then the
build host needs ``/dev/kvm``). A recipe the table does not know can still be built: the
administrator types the file name the ``Makefile`` expects, and the daemon finds the image
``make`` produced on its own (the new tag after the build).
"""

import fnmatch
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

#: Placeholders of ``disk_name`` and ``image_name``: the version typed in the build dialog and
#: the name of the uploaded file (or of the disk image inside a zip).
VERSION = "{version}"
NAME = "{name}"
#: File name endings accepted as vendor files (qcow2, vmdk or the vendor zip).
VENDOR_EXTENSIONS = (".qcow2", ".vmdk", ".img", ".zip", ".tgz", ".tar.gz", ".iso")
#: Make target of every vrnetlab recipe (``makefile.include``).
DEFAULT_TARGET = "docker-image"

_RECIPE_PATH = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?\Z")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*\Z")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*\Z")


@dataclass(frozen=True)
class Recipe:
    """What NetStudio knows of a recipe folder."""

    path: str
    label: str
    kind: str = ""
    #: Glob of the disk image: the file itself, or the member of a vendor zip to extract.
    disk_pattern: str = "*.qcow2"
    #: Name the Makefile expects (``{version}``, ``{name}``: keep the file name).
    disk_name: str = NAME
    make_target: str = DEFAULT_TARGET
    #: Reference ``make`` produces (``{version}``); empty: found by the daemon after make.
    image_name: str = ""
    #: True when ``make`` boots the VM (install step): the build host needs ``/dev/kvm``.
    kvm_at_build: bool = False
    #: Example vendor file and version, shown in the dialog.
    example_file: str = ""
    example_version: str = ""
    #: Template defaults when "update the template" creates the template of the kind.
    category: str = "router"
    vendor: str = ""

    @property
    def known(self) -> bool:
        """True when the recipe is in ``KNOWN_RECIPES``."""
        return self.path in KNOWN_RECIPES

    def disk_filename(self, version: str, uploaded_name: str) -> str:
        """The name the Makefile expects, for ``version`` and the uploaded file name.

        A zip keeps the name of the disk image inside it, which only the daemon knows: the
        placeholder ``{name}`` stays then, and the daemon replaces it.
        """
        name = uploaded_name if not is_zip(uploaded_name) else NAME
        return self.disk_name.replace(VERSION, version).replace(NAME, name)

    def built_reference(self, version: str) -> str:
        """The reference ``make`` produces for ``version`` ("" when unknown)."""
        return self.image_name.replace(VERSION, version) if self.image_name else ""

    def image_glob(self) -> str:
        """Glob of the references the daemon may take as the image make produced, when it is
        not ``built_reference``: the vrnetlab images (``REGISTRY=vrnetlab`` of
        makefile.include), so a tag another job adds meanwhile (a lab image) is never taken.
        Not narrower: a fork may name some images otherwise (``vrnetlab/vr-fortios``), and
        upstream FortiGate makes ``vrnetlab/fortinet_fortios``."""
        return "vrnetlab/*:*"


#: Recipes of vrnetlab NetStudio knows, as upstream ``srl-labs/vrnetlab`` writes them: the CSR
#: 1000v folder is ``cisco/csr1000v`` upstream and ``cisco/csr`` in a fork, both listed. The
#: names come from the recipe Makefiles (the version is read from the disk image name):
#: FortiGate wants ``fortios-v<version>.qcow2`` while the vendor zip holds ``fortios.qcow2``,
#: and makes ``vrnetlab/fortinet_fortios`` (``VENDOR=fortinet``, ``VR_NAME=fortios``); Nexus
#: 9000v wants ``n9kv-<version>.qcow2``; PAN-OS ``PA-VM-KVM-<version>.qcow2``; Ubuntu
#: ``<codename>-ubuntu-cloud.qcow2`` and makes ``vrnetlab/canonical_ubuntu``
#: (``VENDOR=Canonical``, ``NAME=Ubuntu``); the other recipes take the vendor name as is. A fork
#: that names an image otherwise still builds: the daemon takes the one tag ``make`` added
#: (``image_glob``).
KNOWN_RECIPES: dict[str, Recipe] = {
    recipe.path: recipe
    for recipe in (
        Recipe(
            "fortinet/fortigate",
            "Fortinet FortiGate",
            kind="fortinet_fortigate",
            disk_name="fortios-v{version}.qcow2",
            image_name="vrnetlab/fortinet_fortios:{version}",
            example_file="FGT_VM64_KVM-v7.6.7.F-build3401-FORTINET.out.kvm.zip",
            example_version="7.6.7",
            category="firewall",
            vendor="Fortinet",
        ),
        Recipe(
            "paloalto/pan",
            "Palo Alto PAN-OS",
            kind="paloalto_panos",
            disk_name="PA-VM-KVM-{version}.qcow2",
            image_name="vrnetlab/paloalto_pa-vm:{version}",
            example_file="PA-VM-KVM-11.1.4-h7.qcow2",
            example_version="11.1.4-001",
            category="firewall",
            vendor="Palo Alto",
        ),
        Recipe(
            "cisco/n9kv",
            "Cisco Nexus 9000v",
            kind="cisco_n9kv",
            disk_name="n9kv-{version}.qcow2",
            image_name="vrnetlab/cisco_n9kv:{version}",
            example_file="nexus9300v64.10.5.2.F.qcow2",
            example_version="10.5.2.F",
            vendor="Cisco",
        ),
        Recipe(
            "cisco/c8000v",
            "Cisco Catalyst 8000V",
            kind="cisco_c8000v",
            image_name="vrnetlab/cisco_c8000v:{version}",
            kvm_at_build=True,
            example_file="c8000v-universalk9_8G_serial.17.15.03a.qcow2",
            example_version="17.15.03a",
            vendor="Cisco",
        ),
        Recipe(
            "cisco/csr",
            "Cisco CSR 1000v",
            kind="cisco_csr1000v",
            image_name="vrnetlab/cisco_csr1000v:{version}",
            kvm_at_build=True,
            example_file="csr1000v-universalk9.17.03.08a-serial.qcow2",
            example_version="17.03.08a",
            vendor="Cisco",
        ),
        Recipe(
            "cisco/csr1000v",
            "Cisco CSR 1000v",
            kind="cisco_csr1000v",
            image_name="vrnetlab/cisco_csr1000v:{version}",
            kvm_at_build=True,
            example_file="csr1000v-universalk9.17.03.08a-serial.qcow2",
            example_version="17.03.08a",
            vendor="Cisco",
        ),
        Recipe(
            "ipinfusion/ocnos",
            "IP Infusion OcNOS",
            kind="ipinfusion_ocnos",
            disk_pattern="*OcNOS*.qcow2",
            image_name="vrnetlab/ipinfusion_ocnos:{version}",
            example_file="OcNOS-SP-PLUS-x86-7.0.0-262-GA.qcow2",
            example_version="7.0.0-262",
            vendor="IP Infusion",
        ),
        Recipe(
            "mikrotik/routeros",
            "MikroTik RouterOS",
            kind="mikrotik_ros",
            disk_pattern="*.vmdk",
            # make tags <version>-amd64, and <version> too on an amd64 build host.
            image_name="vrnetlab/mikrotik_routeros:{version}",
            example_file="chr-7.16.2.vmdk.zip",
            example_version="7.16.2",
            vendor="MikroTik",
        ),
        Recipe(
            "ubuntu",
            "Ubuntu VM",
            kind="generic_vm",
            # Ubuntu ships its cloud images as .img (qcow2 inside); one renamed .qcow2 fits too.
            disk_pattern="",
            disk_name="{version}-ubuntu-cloud.qcow2",
            image_name="vrnetlab/canonical_ubuntu:{version}",
            example_file="jammy-server-cloudimg-amd64.img",
            example_version="jammy",
            vendor="Canonical",
        ),
        Recipe(
            "juniper/vjunosrouter",
            "Juniper vJunos-router",
            kind="juniper_vjunosrouter",
            image_name="vrnetlab/juniper_vjunos-router:{version}",
            example_file="vJunos-router-24.2R1-S2.2.qcow2",
            example_version="24.2R1-S2.2",
            vendor="Juniper",
        ),
        Recipe(
            "juniper/vjunosswitch",
            "Juniper vJunos-switch",
            kind="juniper_vjunosswitch",
            image_name="vrnetlab/juniper_vjunos-switch:{version}",
            example_file="vJunos-switch-24.2R1-S2.2.qcow2",
            example_version="24.2R1-S2.2",
            vendor="Juniper",
        ),
    )
}


@dataclass(frozen=True)
class MakefileHints:
    """What the ``Makefile`` of a recipe says, read as text, never run (it holds ``$(shell)``).

    ``repository``: the image ``make`` tags, as ``makefile.include`` spells it
    (``vrnetlab/<vendor>_<name>``, lowercase, no space); "" when ``VENDOR`` or ``NAME`` is not a
    plain value. ``version_pattern``: the extended regular expression of the usual
    ``VERSION=$(shell echo $(IMAGE) | sed -rn 's/<pattern>/\\1/p')`` line; "" otherwise.
    """

    repository: str = ""
    version_pattern: str = ""

    def version(self, filename: str) -> str:
        """The version ``make`` reads from ``filename``, as ``sed -rn 's/<pattern>/\\1/p'``
        prints it; "" when the pattern does not match or the result is not an image tag."""
        if not self.version_pattern or not filename:
            return ""
        try:
            pattern = re.compile(self.version_pattern)
        except re.error:
            return ""
        if not pattern.search(filename):
            return ""
        try:
            version = pattern.sub(r"\1", filename, count=1)
        except re.error, IndexError:
            return ""
        return version if _VERSION.match(version) and len(version) <= 64 else ""


_ASSIGN = re.compile(r"^\s*(VENDOR|NAME|VERSION)\s*[:?]?=\s*(.*?)\s*$")
_SED_VERSION = re.compile(
    r"^\$\(shell\s+echo\s+\$\(IMAGE\)\s*\|\s*sed\s+-(?:rn|nr|En|nE)\s+'s/(.+)/\\1/p'\s*\)$"
)


def parse_makefile(text: str) -> MakefileHints:
    """Read ``VENDOR``, ``NAME`` and ``VERSION`` of a recipe ``Makefile`` (last assignment
    wins, commented lines skipped) into ``MakefileHints``."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        match = _ASSIGN.match(line)
        if match:
            values[match.group(1)] = match.group(2)
    vendor, name = values.get("VENDOR", ""), values.get("NAME", "")
    repository = ""
    if vendor and name and "$" not in vendor + name:
        repository = "vrnetlab/" + re.sub(r"\s", "", f"{vendor}_{name}").lower()
    sed = _SED_VERSION.match(values.get("VERSION", ""))
    return MakefileHints(repository, sed.group(1) if sed else "")


def recipe_for(path: str) -> Recipe:
    """The recipe of folder ``path``: the known one, or a generic one (no kind, no image name)."""
    known = KNOWN_RECIPES.get(path)
    if known is not None:
        return known
    vendor = path.split("/", 1)[0]
    return Recipe(path, path, vendor=vendor.capitalize(), disk_pattern="")


def is_zip(name: str) -> bool:
    """True when ``name`` is a zip archive (the disk image is a member of it)."""
    return name.lower().endswith(".zip")


def find_recipes(files: list[str]) -> list[str]:
    """Return the recipe folders among the paths of a repository tree, sorted.

    A recipe is a ``<vendor>/<platform>`` folder, or a folder at the top (``ubuntu``), with a
    ``Makefile`` and at least one file under ``docker/``.
    """
    paths = set(files)
    recipes = set()
    for name in files:
        parts = PurePosixPath(name).parts
        if len(parts) >= 3 and parts[1] == "docker":
            folder = parts[0]
        elif len(parts) >= 4 and parts[2] == "docker":
            folder = f"{parts[0]}/{parts[1]}"
        else:
            continue
        if f"{folder}/Makefile" in paths and _RECIPE_PATH.match(folder):
            recipes.add(folder)
    return sorted(recipes)


def check_recipe_path(path: str) -> str:
    """Return ``path`` when it is a ``<vendor>/<platform>`` folder name or a folder at the top,
    else ``ValueError``."""
    path = path.strip().strip("/")
    if not _RECIPE_PATH.match(path) or any(part in (".", "..") for part in path.split("/")):
        raise ValueError(
            "A recipe is a <vendor>/<platform> folder of the repository, or a folder at its top."
        )
    return path


def check_safe_name(name: str, what: str = "The file name") -> str:
    """Return ``name`` when it is made of letters, digits, '.', '_', '+' and '-' only.

    The vrnetlab Makefiles loop over the disk images with unquoted shell words: any other
    character (a space, ``$``, a quote...) would reach a root shell on the build host.
    """
    if not name or len(name) > 255 or not _SAFE_NAME.match(name):
        raise ValueError(
            f"{what} {name!r} may only hold letters, digits, '.', '_', '+' and '-' "
            "(the vrnetlab Makefiles pass it to the shell): rename it."
        )
    return name


def final_disk_name(disk_name: str, disk_image: str) -> str:
    """The name the disk image gets in the recipe folder, checked (``check_safe_name``)."""
    return check_safe_name(disk_name.replace(NAME, disk_image), "The disk image name")


def check_disk_filename(name: str) -> str:
    """Return ``name`` when it is a plain file name (``{name}`` allowed), else ``ValueError``."""
    name = name.strip()
    plain = name.replace(NAME, "disk")
    if not plain or len(name) > 255 or not _SAFE_NAME.match(plain):
        raise ValueError("Enter a file name: letters, digits, '.', '_', '+' and '-', no folder.")
    return name


def check_version(version: str) -> str:
    """Return ``version`` when it can be an image tag, else ``ValueError``."""
    version = version.strip()
    if not version or len(version) > 64 or not _VERSION.match(version):
        raise ValueError("Enter the version: letters, digits, '.', '_', '+' and '-'.")
    return version


def matches_disk(recipe: Recipe, filename: str) -> bool:
    """True when ``filename`` can be the disk image of ``recipe`` (a zip always can)."""
    if is_zip(filename) or not recipe.disk_pattern:
        return True
    return fnmatch.fnmatch(filename.lower(), recipe.disk_pattern.lower())
