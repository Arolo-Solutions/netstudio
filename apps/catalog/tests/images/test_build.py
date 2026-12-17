"""Image builds from vrnetlab recipes: sources, recipes, the build flow, the
daemon endpoints and the end of a build. Git runs against local bare repositories."""

import io
import shutil
import tarfile
import tempfile
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.catalog.images.services import build as builds
from apps.catalog.images.services import build_finish
from apps.catalog.images.services import upload as uploads
from apps.catalog.images.services.build_sources import export_recipes, scan_source
from apps.catalog.images.services.recipes import (
    KNOWN_RECIPES,
    check_disk_filename,
    check_recipe_path,
    find_recipes,
    matches_disk,
    parse_makefile,
    recipe_for,
)
from apps.catalog.models import (
    BuildSource,
    Image,
    ImageBuild,
    ImageUpload,
    Template,
    TemplateImage,
)
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_registry
from apps.daemonapi.tests.helpers import bearer, write_archive
from apps.gitsync.services.errors import GitError
from apps.gitsync.tests.helpers import BareRepo, GitTestMixin
from apps.hosts.tests.helpers import enroll, make_host, make_user
from apps.operations.models import Job, Operation
from apps.operations.services import claim_job, finish_job
from apps.operations.services.activity import operation_steps
from apps.operations.services.prune import prune_host

#: A vrnetlab repository: two recipes and the shared files at the top.
VRNETLAB = {
    "makefile.include": "docker-image:\n\techo build\n",
    "vrnetlab-base.dockerfile": "FROM debian\n",
    "build-base-image.sh": "#!/bin/sh\n",
    "common/vrnetlab.py": "# common\n",
    "fortinet/fortigate/Makefile": "include ../../makefile.include\n",
    "fortinet/fortigate/docker/Dockerfile": "FROM scratch\n",
    "paloalto/pan/Makefile": "include ../../makefile.include\n",
    "paloalto/pan/docker/launch.py": "print()\n",
    "paloalto/README.md": "not a recipe\n",
    "cisco/notes/Makefile": "no docker folder: not a recipe\n",
}
TARGET = "vrnetlab/fortinet_fortios:7.6.7"
#: The upstream OcNOS recipe Makefile (srl-labs/vrnetlab ipinfusion/ocnos), as the scan finds it.
OCNOS_MAKEFILE = """VENDOR=IPInfusion
NAME=OcNOS
IMAGE_FORMAT=qcow2
IMAGE_GLOB=*.qcow2

# match versions like:
# DEMO_VM-OcNOS-6.0.2.11-MPLS-x86-MR.qcow2
#VERSION=$(shell echo $(IMAGE) | sed -rn 's/DEMO_VM-OcNOS-(.+)-MPLS-.*.qcow/\\1/p')
VERSION=$(shell echo $(IMAGE) | sed -rn 's/OcNOS-SP-PLUS-x86-(.+)-(GA|MR).qcow2/\\1/p')

-include ../../makefile-sanity.include
-include ../../makefile.include
"""

#: The upstream RouterOS recipe Makefile (srl-labs/vrnetlab mikrotik/routeros), its platform
#: lines left out: VERSION chains three sed, which the dialog does not read.
ROUTEROS_MAKEFILE = (
    "VENDOR=Mikrotik\n"
    "NAME=RouterOS\n"
    "IMAGE_FORMAT=vmdk/vdi\n"
    "IMAGE_GLOB=*.vmdk *.vdi\n"
    "\n"
    "# chr-6.39.2.vmdk -> 6.39.2-amd64\n"
    r"VERSION=$(shell echo $(IMAGE) | sed -rn 's/.*chr-(.+)\.(vmdk|vdi)/\1/p'"
    r" | sed -r 's/$$/-amd64/' | sed -r 's/-arm64-amd64$$/-arm64/')"
    "\n"
    r"""VERSION_BASE=$(shell echo "$(VERSION)" | sed -r 's/-(amd64|arm64)$$//')"""
    "\n\n"
    "-include ../../makefile-sanity.include\n"
    "-include ../../makefile.include\n"
)

#: The VENDOR and NAME lines of the Ubuntu recipe Makefile (a folder at the top of vrnetlab):
#: its VERSION line is left out, the user types the codename.
UBUNTU_MAKEFILE = (
    "VENDOR=Canonical\nNAME=Ubuntu\nIMAGE_FORMAT=qcow2\n\n-include ../makefile.include\n"
)


def vendor_zip(members: dict[str, bytes] | None = None) -> bytes:
    """A vendor zip holding ``fortios.qcow2`` (or ``members``)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in (members or {"fortios.qcow2": b"q" * 200}).items():
            archive.writestr(name, data)
    return buffer.getvalue()


IMAGE_ID = "sha256:" + "ab" * 32


class RecipeTableTests(TestCase):
    """The table of known recipes and the discovery in a tree."""

    def test_find_recipes(self) -> None:
        """Only <vendor>/<platform> folders with a Makefile and a docker/ folder."""
        self.assertEqual(find_recipes(list(VRNETLAB)), ["fortinet/fortigate", "paloalto/pan"])

    def test_find_a_recipe_at_the_top(self) -> None:
        """A folder at the top with a Makefile and a docker/ folder is a recipe too (ubuntu);
        common/ (no Makefile) and a docker/ folder at the top are not."""
        files = [
            *VRNETLAB,
            "ubuntu/Makefile",
            "ubuntu/docker/Dockerfile",
            "docker/Dockerfile",
            "common/docker/x",
            "Makefile",
        ]
        self.assertEqual(find_recipes(files), ["fortinet/fortigate", "paloalto/pan", "ubuntu"])

    def test_recipe_path_check(self) -> None:
        """<vendor>/<platform> or one folder; never a folder outside or deeper."""
        self.assertEqual(check_recipe_path("ubuntu"), "ubuntu")
        self.assertEqual(check_recipe_path("/cisco/n9kv/"), "cisco/n9kv")
        for bad in ("", "..", "../etc", "a/b/c", "a b", "./x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                check_recipe_path(bad)

    def test_ubuntu_recipe(self) -> None:
        """The recipe at the top makes vrnetlab/canonical_ubuntu:<codename> of a disk renamed
        <codename>-ubuntu-cloud.qcow2, whatever the cloud image is called; kind generic_vm, no
        KVM at build."""
        hints = parse_makefile(UBUNTU_MAKEFILE)
        self.assertEqual(hints.repository, "vrnetlab/canonical_ubuntu")
        recipe = recipe_for("ubuntu")
        self.assertTrue(recipe.known)
        self.assertEqual(
            (recipe.kind, recipe.vendor, recipe.label, recipe.category),
            ("generic_vm", "Canonical", "Ubuntu VM", "router"),
        )
        self.assertEqual(recipe.built_reference("jammy"), "vrnetlab/canonical_ubuntu:jammy")
        self.assertEqual(
            builds.default_target(recipe, "jammy", hints.repository),
            "vrnetlab/canonical_ubuntu:jammy",
        )
        self.assertEqual(
            recipe.disk_filename("jammy", "jammy-server-cloudimg-amd64.img"),
            "jammy-ubuntu-cloud.qcow2",
        )
        self.assertEqual(
            recipe.disk_filename("noble", "noble-ubuntu-cloud.qcow2"), "noble-ubuntu-cloud.qcow2"
        )
        for name in ("jammy-server-cloudimg-amd64.img", "jammy-ubuntu-cloud.qcow2"):
            self.assertTrue(matches_disk(recipe, name), name)
        self.assertFalse(recipe.kvm_at_build)

    def test_makefile_hints(self) -> None:
        """VENDOR and NAME give the repository make tags; the usual sed line gives the version
        of a vendor file name; anything else proposes nothing (the Makefile is never run)."""
        hints = parse_makefile(OCNOS_MAKEFILE)
        self.assertEqual(hints.repository, "vrnetlab/ipinfusion_ocnos")
        self.assertEqual(hints.version("OcNOS-SP-PLUS-x86-7.0.0-262-GA.qcow2"), "7.0.0-262")
        self.assertEqual(hints.version("OcNOS-SP-PLUS-x86-6.5.2-101-MR.qcow2"), "6.5.2-101")
        self.assertEqual(hints.version("DEMO_VM-OcNOS-6.0.2.11-MPLS-x86-MR.qcow2"), "")
        self.assertEqual(hints.version(""), "")
        other = parse_makefile(
            "VENDOR=Fortinet\nNAME=$(VR_NAME)\n"
            "VERSION=$(shell echo $(IMAGE) | sed 's|^fortios-v||' | sed -e 's/\\.qcow2//')\n"
        )
        self.assertEqual(other.repository, "")
        self.assertEqual(other.version("fortios-v7.6.7.qcow2"), "")
        self.assertEqual(
            parse_makefile("VENDOR=Cisco\nNAME=NXOS Titanium\n").repository,
            "vrnetlab/cisco_nxostitanium",
        )

    def test_routeros_recipe(self) -> None:
        """The repository is vrnetlab/mikrotik_routeros; the chained sed proposes no version
        (the user types it); the vmdk of the MikroTik zip keeps its name."""
        hints = parse_makefile(ROUTEROS_MAKEFILE)
        self.assertEqual(hints.repository, "vrnetlab/mikrotik_routeros")
        self.assertEqual(hints.version_pattern, "")
        self.assertEqual(hints.version("chr-7.16.2.vmdk"), "")
        recipe = recipe_for("mikrotik/routeros")
        self.assertTrue(recipe.known)
        self.assertEqual((recipe.kind, recipe.vendor), ("mikrotik_ros", "MikroTik"))
        self.assertEqual(recipe.built_reference("7.16.2"), "vrnetlab/mikrotik_routeros:7.16.2")
        self.assertEqual(
            builds.default_target(recipe, "7.16.2", hints.repository),
            "vrnetlab/mikrotik_routeros:7.16.2",
        )
        self.assertEqual(recipe.disk_filename("7.16.2", "chr-7.16.2.vmdk.zip"), "{name}")
        self.assertEqual(recipe.disk_filename("7.16.2", "chr-7.16.2.vmdk"), "chr-7.16.2.vmdk")
        self.assertTrue(matches_disk(recipe, "chr-7.16.2.vmdk"))
        self.assertFalse(matches_disk(recipe, "chr-7.16.2.qcow2"))
        self.assertFalse(recipe.kvm_at_build)

    def test_known_and_generic(self) -> None:
        """Known recipes name the disk image and the image; others get a generic entry."""
        fortigate = recipe_for("fortinet/fortigate")
        self.assertEqual(fortigate.kind, "fortinet_fortigate")
        self.assertEqual(fortigate.disk_filename("7.6.7", "x.qcow2"), "fortios-v7.6.7.qcow2")
        # Upstream vrnetlab: FortiGate makes fortinet_fortios, Nexus 9000v reads the version
        # from a disk named n9kv-<version>.qcow2.
        self.assertEqual(fortigate.built_reference("7.6.7"), "vrnetlab/fortinet_fortios:7.6.7")
        self.assertEqual(
            recipe_for("cisco/n9kv").disk_filename("10.5.2.F", "nexus9300v64.10.5.2.F.qcow2"),
            "n9kv-10.5.2.F.qcow2",
        )
        self.assertEqual(recipe_for("cisco/n9kv").disk_filename("1", "n9kv.zip"), "n9kv-1.qcow2")
        generic = recipe_for("arista/veos")
        self.assertFalse(generic.known)
        self.assertEqual(generic.built_reference("4.33"), "")
        for path in ("fortinet/fortigate", "paloalto/pan", "cisco/n9kv", "cisco/c8000v"):
            self.assertIn(path, KNOWN_RECIPES)
        self.assertTrue(recipe_for("cisco/c8000v").kvm_at_build)
        # The CSR 1000v folder of upstream vrnetlab and the one of a fork.
        for path in ("cisco/csr1000v", "cisco/csr"):
            self.assertEqual(
                recipe_for(path).built_reference("17.3"), "vrnetlab/cisco_csr1000v:17.3"
            )

    def test_disk_filename_check(self) -> None:
        """A plain file name, ``{name}`` allowed; no folder."""
        self.assertEqual(check_disk_filename("fortios-v7.6.7.qcow2"), "fortios-v7.6.7.qcow2")
        self.assertEqual(check_disk_filename("{name}"), "{name}")
        for bad in ("../x.qcow2", "a/b.qcow2", "", "-x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                check_disk_filename(bad)


class BuildTestMixin(GitTestMixin):
    """A store, a bare vrnetlab repository scanned as a source, an admin and an online host."""

    def setUp(self) -> None:
        """A repository and a store per test, the source scanned."""
        self.repo = BareRepo(branch="arolo/patched")
        self.addCleanup(self.repo.cleanup)
        self.commit = self.repo.commit(VRNETLAB, "recipes")
        self.store = Path(tempfile.mkdtemp(prefix="ns-test-store-"))
        self.addCleanup(shutil.rmtree, self.store, True)
        store_settings = override_settings(
            IMAGE_STORE=self.store, NETSTUDIO_PUBLIC_URL="https://ns.example.com"
        )
        store_settings.enable()
        self.addCleanup(store_settings.disable)
        self.admin = make_user("admin")
        self.host = make_host("builder")
        enroll(self.host, kvm=True)
        self.source = BuildSource.objects.create(
            name="vrnetlab", url=self.repo.url, ref="arolo/patched", auth=BuildSource.Auth.NONE
        )
        scan_source(self.source)

    def vendor_file(self, name: str = "FGT_VM64_KVM-v7.6.7.zip", data: bytes | None = None):
        """Upload ``data`` (a FortiGate zip by default) as a vendor file and verify it."""
        data = vendor_zip() if data is None else data
        upload, _created = uploads.start_upload(
            name, len(data), self.admin, ImageUpload.Purpose.VENDOR_FILE
        )
        with self.captureOnCommitCallbacks():
            uploads.write_chunk(upload.pk, 0, len(data), io.BytesIO(data))
        uploads.run_verify(upload.pk)
        upload.refresh_from_db()
        return upload

    def start(self, **fields) -> ImageBuild:
        """Start a FortiGate build and run the export of its recipe."""
        values = {
            "source": self.source,
            "recipe_path": "fortinet/fortigate",
            "vendor_upload": fields.pop("vendor_upload", None) or self.vendor_file(),
            "version": "7.6.7",
            "disk_filename": "fortios-v7.6.7.qcow2",
            "target_reference": TARGET,
            "host": self.host,
            "user": self.admin,
        }
        values.update(fields)
        with (
            mock.patch("apps.catalog.images.tasks.prepare_build.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            build = builds.start_build(**values)
        delay.assert_called_once_with(build.pk)
        builds.run_prepare(build.pk)
        build.refresh_from_db()
        return build


class SourceTests(BuildTestMixin, TestCase):
    """Scan and export of a build source."""

    def test_scan(self) -> None:
        """The recipes of the ref, its commit and the scan time are kept."""
        self.assertEqual(self.source.commit, self.commit)
        self.assertEqual(self.source.recipes, ["fortinet/fortigate", "paloalto/pan"])
        self.assertIsNotNone(self.source.scanned_at)
        self.assertEqual(self.source.last_error, "")

    def test_export_after_the_branch_moved_and_the_cache_was_lost(self) -> None:
        """The scanned commit stays exportable; a lost cache fetches it again by its sha."""
        self.repo.commit({"fortinet/fortigate/Makefile": "changed\n"}, "later")
        out = self.store / "recipe.tar"
        export_recipes(self.source, self.commit, out)
        with tarfile.open(out) as tar:
            names = tar.getnames()
            makefile = tar.extractfile("fortinet/fortigate/Makefile").read()
        self.assertIn("makefile.include", names)
        self.assertEqual(makefile, b"include ../../makefile.include\n")
        shutil.rmtree(Path(self._workdir) / "build-sources")
        export_recipes(self.source, self.commit, out)
        self.assertTrue(tarfile.is_tarfile(out))

    def test_scan_error_is_saved(self) -> None:
        """A repository that cannot be read keeps the error on the source."""
        source = BuildSource.objects.create(
            name="gone", url="file:///nonexistent/repo.git", auth=BuildSource.Auth.NONE
        )
        with self.assertRaises(GitError):
            scan_source(source)
        source.refresh_from_db()
        self.assertTrue(source.last_error)
        self.assertEqual(source.recipes, [])


class VendorFileTests(BuildTestMixin, TestCase):
    """Vendor files go through the resumable upload, verified by their hash only."""

    def test_vendor_file_hashed_and_kept(self) -> None:
        """The file is hashed and stays in .uploads/; no image, no upload operation."""
        upload = self.vendor_file(data=b"abc")
        self.assertEqual(upload.status, ImageUpload.Status.DONE)
        self.assertEqual(
            upload.sha256, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        )
        self.assertTrue(uploads.temp_file(upload).is_file())
        self.assertFalse(Image.objects.exists())
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.IMAGE_UPLOAD).exists())

    def test_vendor_file_names(self) -> None:
        """qcow2, vmdk or zip; not a tar archive's purpose."""
        with self.assertRaisesMessage(uploads.UploadError, "vendor disk image"):
            uploads.start_upload("image.exe", 10, self.admin, ImageUpload.Purpose.VENDOR_FILE)
        with self.assertRaisesMessage(uploads.UploadError, "purpose"):
            uploads.start_upload("x.tar", 10, self.admin, ImageUpload.Purpose.BUILD_OUTPUT)

    def test_unused_vendor_files_are_purged(self) -> None:
        """24 h after its verification, a vendor file no build keeps goes."""
        unused = self.vendor_file(name="a.qcow2")
        kept_build = self.start()
        ImageBuild.objects.filter(pk=kept_build.pk).update(
            keep_vendor_file=True, status=ImageBuild.Status.FAILED
        )
        later = timezone.now() + timedelta(hours=25)
        with self.captureOnCommitCallbacks(execute=True):
            uploads.purge_abandoned_uploads(now=later)
        self.assertFalse(ImageUpload.objects.filter(pk=unused.pk).exists())
        self.assertTrue(ImageUpload.objects.filter(pk=kept_build.vendor_upload_id).exists())


class StartTests(BuildTestMixin, TestCase):
    """Checks of the build dialog and the export of the recipe."""

    def test_prepare_queues_the_job(self) -> None:
        """The recipe archive is written and job image.build added with its payload."""
        build = self.start()
        self.assertEqual(build.status, ImageBuild.Status.BUILDING)
        self.assertTrue(builds.recipe_archive(build).is_file())
        job = build.operation.jobs.get()
        self.assertEqual(job.type, Job.Type.IMAGE_BUILD)
        payload = job.payload
        self.assertEqual(payload["build_id"], build.pk)
        self.assertEqual(payload["recipe"]["commit"], self.commit)
        self.assertEqual(payload["recipe"]["path"], "fortinet/fortigate")
        self.assertEqual(
            payload["recipe"]["url"],
            f"https://ns.example.com/daemon/v1/builds/{build.pk}/recipe",
        )
        self.assertEqual(payload["vendor_file"]["disk_name"], "fortios-v7.6.7.qcow2")
        self.assertEqual(payload["vendor_file"]["sha256"], build.vendor_sha256)
        self.assertEqual(payload["min_free_bytes"], build.vendor_size_bytes * 3)
        self.assertEqual(payload["image_glob"], "vrnetlab/*:*")
        self.assertEqual(payload["vendor_file"]["max_disk_bytes"], 20 * 1024**3)
        self.assertEqual(payload["built_reference"], TARGET)
        self.assertNotIn("token", str(payload).lower())
        self.assertTrue(build.operation.awaits_more_jobs)
        self.assertEqual(build.operation.image_reference, TARGET)

    def test_refusals(self) -> None:
        """Unknown recipe, vendor file not ready, a host check that fails."""
        with self.assertRaisesMessage(builds.BuildRefused, "no recipe"):
            self.start(recipe_path="cisco/n9kv")
        receiving, _ = uploads.start_upload(
            "x.qcow2", 10, self.admin, ImageUpload.Purpose.VENDOR_FILE
        )
        with self.assertRaisesMessage(builds.BuildRefused, "not uploaded yet"):
            self.start(vendor_upload=receiving)
        self.host.facts = {**self.host.facts, "docker_ok": False, "docker_error": "down"}
        self.host.save()
        with self.assertRaisesMessage(builds.BuildRefused, "Docker down"):
            self.start()
        self.host.facts = {**self.host.facts, "docker_ok": True, "disk_free_bytes": 100}
        self.host.save()
        with self.assertRaisesMessage(builds.BuildRefused, "Free disk"):
            self.start()

    def test_ubuntu_build_payload(self) -> None:
        """A recipe at the top: the job names the folder as it is, the disk under the name its
        Makefile reads the codename from, and the image make produces."""
        self.repo.commit(
            {"ubuntu/Makefile": UBUNTU_MAKEFILE, "ubuntu/docker/Dockerfile": "FROM scratch\n"},
            "ubuntu",
        )
        scan_source(self.source)
        self.assertIn("ubuntu", self.source.recipes)
        build = self.start(
            recipe_path="ubuntu",
            vendor_upload=self.vendor_file("jammy-server-cloudimg-amd64.img", b"q" * 200),
            version="jammy",
            disk_filename="jammy-ubuntu-cloud.qcow2",
            target_reference="vrnetlab/canonical_ubuntu:jammy",
        )
        self.assertEqual(build.status, ImageBuild.Status.BUILDING)
        self.assertEqual(build.kind, "generic_vm")
        payload = build.operation.jobs.get().payload
        self.assertEqual(payload["recipe"]["path"], "ubuntu")
        self.assertEqual(payload["vendor_file"]["disk_name"], "jammy-ubuntu-cloud.qcow2")
        self.assertEqual(payload["vendor_file"]["disk_pattern"], "")
        self.assertEqual(payload["built_reference"], "vrnetlab/canonical_ubuntu:jammy")
        with tarfile.open(builds.recipe_archive(build)) as tar:
            self.assertIn("ubuntu/Makefile", tar.getnames())

    def test_kvm_check(self) -> None:
        """A recipe that boots the VM in make needs /dev/kvm; the others only note it."""
        self.host.facts = {**self.host.facts, "kvm": False}
        recipe = recipe_for("cisco/c8000v")
        checks = {c.label: c for c in builds.host_checks(self.host, 10, recipe)}
        self.assertEqual(checks["/dev/kvm"].state, "fail")
        checks = {c.label: c for c in builds.host_checks(self.host, 10, recipe_for("paloalto/pan"))}
        self.assertEqual(checks["/dev/kvm"].state, "ok")
        self.assertIn("missing, not needed", checks["/dev/kvm"].text)
        self.assertEqual(checks["Free disk"].state, "ok")

    def test_failed_export_fails_the_build(self) -> None:
        """A source deleted before the export fails the build and its operation."""
        upload = self.vendor_file()
        with mock.patch("apps.catalog.images.tasks.prepare_build.delay"):
            build = builds.start_build(
                source=self.source,
                recipe_path="fortinet/fortigate",
                vendor_upload=upload,
                version="7.6.7",
                disk_filename="fortios-v7.6.7.qcow2",
                target_reference=TARGET,
                host=self.host,
                user=self.admin,
            )
        BuildSource.objects.filter(pk=self.source.pk).delete()
        with self.captureOnCommitCallbacks(execute=True):
            builds.run_prepare(build.pk)
        build.refresh_from_db()
        self.assertEqual(build.status, ImageBuild.Status.FAILED)
        self.assertIn("source was deleted", build.status_message)
        self.assertEqual(build.operation.status, Operation.Status.FAILED)
        self.assertFalse(ImageUpload.objects.filter(pk=upload.pk).exists())


class DaemonFlowTests(BuildTestMixin, TestCase):
    """The daemon endpoints and the end of a build."""

    def archive(self, reference: str = TARGET) -> bytes:
        """A small docker-archive of ``reference``."""
        path = self.store / "built.tar"
        write_archive(path, reference, IMAGE_ID, ["sha256:" + "01" * 32])
        return path.read_bytes()

    def claimed(self, **fields) -> ImageBuild:
        """A build whose job the daemon claimed."""
        build = self.start(**fields)
        claim_job(self.host, build.operation.jobs.get().pk)
        return build

    def send_archive(self, build: ImageBuild, data: bytes, verify: bool = True):
        """POST then PUT the archive in one chunk, as the daemon does; verify it."""
        url = f"/daemon/v1/builds/{build.pk}/archive"
        response = self.client.post(
            url,
            {"size_bytes": len(data)},
            content_type="application/json",
            headers=bearer(self.host),
        )
        self.assertEqual(response.status_code, 201, response.content)
        state = response.json()
        self.assertEqual(state["received_bytes"], 0)
        with self.captureOnCommitCallbacks() as callbacks:
            response = self.client.put(
                f"{url}?offset=0",
                data,
                content_type="application/octet-stream",
                headers=bearer(self.host),
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["status"], "verifying")
        self.assertEqual(len(callbacks), 1)
        build.refresh_from_db()
        return self.verify(build) if verify else None

    def verify(self, build: ImageBuild):
        """Run the verification of the archive of ``build``; return the finish_build mock."""
        with (
            mock.patch("apps.catalog.images.tasks.finish_build.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            uploads.run_verify(build.output_upload_id)
        return delay

    def end_job(self, build: ImageBuild, status: str = Job.Status.SUCCEEDED, error: str = ""):
        """Post the result of the image.build job."""
        result = {
            "reference": TARGET,
            "built_reference": TARGET,
            "image_id": IMAGE_ID,
            "archive_bytes": 10240,
            "kept_on_host": False,
        }
        with (
            mock.patch("apps.catalog.images.tasks.finish_build.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            finish_job(self.host, build.operation.jobs.get().pk, status, result, error)
        return delay

    def test_files_only_for_the_build_host_while_it_runs(self) -> None:
        """Recipe and vendor file to the host that holds the job; 404 otherwise."""
        build = self.start()
        url = f"/daemon/v1/builds/{build.pk}/recipe"
        self.assertEqual(self.client.get(url, headers=bearer(self.host)).status_code, 404)
        claim_job(self.host, build.operation.jobs.get().pk)
        response = self.client.get(url, headers=bearer(self.host))
        self.assertEqual(response.status_code, 200)
        content = b"".join(response.streaming_content)
        self.assertEqual(content, builds.recipe_archive(build).read_bytes())
        response = self.client.get(
            f"/daemon/v1/builds/{build.pk}/vendor-file",
            headers={**bearer(self.host), "Range": "bytes=100-"},
        )
        self.assertEqual(response.status_code, 206)
        self.assertEqual(len(b"".join(response.streaming_content)), build.vendor_size_bytes - 100)
        other = make_host("other")
        enroll(other)
        self.assertEqual(self.client.get(url, headers=bearer(other)).status_code, 404)
        with override_settings(IMAGE_ACCEL_REDIRECT=True):
            response = self.client.get(url, headers=bearer(self.host))
        self.assertEqual(
            response["X-Accel-Redirect"], f"/_protected/images/.builds/{build.pk}/recipe.tar"
        )

    def test_whole_build(self) -> None:
        """Archive verified then job succeeded: Built image, template, push, files removed."""
        template = make_template("FortiGate", category="firewall", kind="fortinet_fortigate")
        old = template.default_image
        registry = make_registry(url="registry.example.com", auth="basic", username="u", secret="s")
        build = self.claimed(
            update_template=True,
            push_registry=registry,
            push_reference=f"netos/{TARGET}",
        )
        vendor = build.vendor_upload
        delay = self.send_archive(build, self.archive())
        delay.assert_called_once_with(build.pk)
        build.refresh_from_db()
        self.assertEqual(build.status, ImageBuild.Status.FINISHING)
        image = build.image
        self.assertEqual(image.source, Image.Source.BUILD)
        self.assertEqual(image.reference, TARGET)
        self.assertEqual(image.image_id, IMAGE_ID)
        self.assertIsNone(builds.run_finish(build.pk))  # the job has not ended yet
        self.end_job(build).assert_called_once_with(build.pk)
        completed = mock.Mock(returncode=0, stderr="", stdout="")
        with (
            mock.patch.object(build_finish.subprocess, "run", return_value=completed) as run,
            self.captureOnCommitCallbacks(execute=True),
        ):
            builds.run_finish(build.pk)
        command = run.call_args.args[0]
        self.assertEqual(command[1:3], ["copy", "--dest-authfile"])
        self.assertEqual(command[-1], f"docker://registry.example.com/netos/{TARGET}")
        self.assertNotIn("s", command[3:4])
        build.refresh_from_db()
        operation = build.operation
        self.assertEqual(build.status, ImageBuild.Status.SUCCEEDED, build.status_message)
        self.assertIsNotNone(build.pushed_at)
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(operation.image, image)
        template.refresh_from_db()
        self.assertEqual(template.default_image, TARGET)
        self.assertTrue(TemplateImage.objects.filter(template=template, reference=old).exists())
        self.assertFalse(builds.build_dir(build).exists())
        self.assertFalse(ImageUpload.objects.filter(pk=vendor.pk).exists())
        steps = [step.state for step in operation_steps(operation)]
        self.assertEqual(set(steps), {"done"})
        self.assertIn("pushed to registry.example.com/netos/", operation.log)

    def test_job_first_then_archive(self) -> None:
        """The job may end before the archive is verified: the build ends after both."""
        build = self.claimed(keep_vendor_file=True)
        self.send_archive(build, self.archive(), verify=False)
        self.end_job(build).assert_not_called()
        self.verify(build).assert_called_once_with(build.pk)
        with self.captureOnCommitCallbacks(execute=True):
            builds.run_finish(build.pk)
        build.refresh_from_db()
        self.assertEqual(build.status, ImageBuild.Status.SUCCEEDED)
        self.assertTrue(uploads.temp_file(build.vendor_upload).is_file())  # kept

    def test_wrong_reference_in_the_archive(self) -> None:
        """An archive of another reference is refused and fails the build."""
        build = self.claimed()
        self.send_archive(build, self.archive("vrnetlab/other:1"))
        build.refresh_from_db()
        self.assertEqual(build.status, ImageBuild.Status.FAILED)
        self.assertIn("the build makes vrnetlab/fortinet_fortios:7.6.7", build.status_message)
        self.assertEqual(build.operation.status, Operation.Status.FAILED)
        self.assertFalse(Image.objects.exists())

    def test_failed_job_fails_the_build(self) -> None:
        """A failed image.build fails the operation and the build, and removes its files."""
        build = self.claimed()
        with self.captureOnCommitCallbacks(execute=True):
            finish_job(
                self.host, build.operation.jobs.get().pk, Job.Status.FAILED, {}, "make failed"
            )
        build.refresh_from_db()
        self.assertEqual(build.status, ImageBuild.Status.FAILED)
        self.assertEqual(build.operation.status, Operation.Status.FAILED)
        self.assertFalse(builds.recipe_archive(build).exists())
        self.assertIn("failed", [step.state for step in operation_steps(build.operation)])

    def test_push_failure_is_reported(self) -> None:
        """A refused push leaves the image in the library and fails the operation."""
        registry = make_registry(url="registry.example.com")
        build = self.claimed(push_registry=registry, push_reference=TARGET)
        self.send_archive(build, self.archive())
        self.end_job(build)
        failed = mock.Mock(returncode=1, stderr="FATA[0001] denied: requested access", stdout="")
        with mock.patch.object(build_finish.subprocess, "run", return_value=failed) as run:
            builds.run_finish(build.pk)
        self.assertIn("--dest-no-creds", run.call_args.args[0])
        build.refresh_from_db()
        self.assertEqual(build.status, ImageBuild.Status.FAILED)
        self.assertIn("credentials refused", build.status_message)
        self.assertTrue(Image.objects.filter(reference=TARGET, source="build").exists())

    def test_template_created_when_none(self) -> None:
        """Without a template of the kind, one is created from the recipe defaults."""
        build = self.claimed(update_template=True)
        self.send_archive(build, self.archive())
        self.end_job(build)
        builds.run_finish(build.pk)
        template = Template.objects.get(kind="fortinet_fortigate")
        self.assertEqual(template.default_image, TARGET)
        self.assertEqual(template.category, "firewall")

    def test_resume_and_conflict(self) -> None:
        """POST again resumes the same upload; a chunk at another offset is a 409."""
        build = self.claimed()
        url = f"/daemon/v1/builds/{build.pk}/archive"
        first = self.client.post(
            url, {"size_bytes": 50}, content_type="application/json", headers=bearer(self.host)
        )
        again = self.client.post(
            url, {"size_bytes": 50}, content_type="application/json", headers=bearer(self.host)
        )
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(first.json()["id"], again.json()["id"])
        response = self.client.put(
            f"{url}?offset=10",
            b"x" * 10,
            content_type="application/octet-stream",
            headers=bearer(self.host),
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["received_bytes"], 0)


class ReviewFixTests(DaemonFlowTests):
    """Fixes of the review of the branch: lost answers, finish once, sweep, cancel, names."""

    def test_lost_answer_to_the_last_chunk(self) -> None:
        """POST again after the whole archive arrived answers its state, not a new upload."""
        build = self.claimed()
        self.send_archive(build, self.archive(), verify=False)
        upload = build.output_upload
        url = f"/daemon/v1/builds/{build.pk}/archive"
        response = self.client.post(
            url,
            {"size_bytes": upload.size_bytes},
            content_type="application/json",
            headers=bearer(self.host),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["status"], "verifying")
        self.assertEqual(response.json()["id"], upload.pk)
        self.verify(build)
        response = self.client.post(
            url,
            {"size_bytes": upload.size_bytes},
            content_type="application/json",
            headers=bearer(self.host),
        )  # FINISHING: still reachable while the job is held
        self.assertEqual(response.json()["status"], "done")

    def test_finish_runs_once(self) -> None:
        """Two finish calls: one push, one template; the second does nothing."""
        registry = make_registry(url="registry.example.com")
        build = self.claimed(push_registry=registry, push_reference=TARGET, update_template=True)
        self.send_archive(build, self.archive())
        self.end_job(build)
        completed = mock.Mock(returncode=0, stderr="", stdout="")
        with mock.patch.object(build_finish.subprocess, "run", return_value=completed) as run:
            builds.run_finish(build.pk)
            self.assertIsNone(builds.run_finish(build.pk))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(Template.objects.filter(kind="fortinet_fortigate").count(), 1)

    def test_image_id_mismatch_fails(self) -> None:
        """The archive received must hold the image the host built."""
        build = self.claimed()
        self.send_archive(build, self.archive())
        result = {
            "reference": TARGET,
            "built_reference": TARGET,
            "image_id": "sha256:" + "cd" * 32,
            "archive_bytes": 1,
            "kept_on_host": False,
        }
        with mock.patch("apps.catalog.images.tasks.finish_build.delay"):
            finish_job(self.host, build.operation.jobs.get().pk, Job.Status.SUCCEEDED, result)
        builds.run_finish(build.pk)
        build.refresh_from_db()
        self.assertEqual(build.status, ImageBuild.Status.FAILED)
        self.assertIn("the build host built sha256:cdcd", build.status_message)

    def test_sweep(self) -> None:
        """Stuck builds are resumed or failed; a lost verification is queued again."""
        build = self.claimed()
        self.send_archive(build, self.archive(), verify=False)
        self.end_job(build)
        later = timezone.now() + timedelta(hours=2)
        with (
            mock.patch("apps.catalog.images.tasks.verify_upload.delay") as verify,
            mock.patch("apps.catalog.images.tasks.finish_build.delay"),
            mock.patch("apps.catalog.images.tasks.prepare_build.delay"),
        ):
            lines = builds.sweep_builds(now=later)
        verify.assert_called_once_with(build.output_upload_id)
        self.assertTrue(any("verification queued again" in line for line in lines))
        self.verify(build)
        ImageBuild.objects.filter(pk=build.pk).update(status=ImageBuild.Status.PUBLISHING)
        builds.sweep_builds(now=later)
        build.refresh_from_db()
        self.assertEqual(build.status, ImageBuild.Status.FAILED)
        self.assertIn("interrupted", build.status_message)

    def test_sweep_never_prepared(self) -> None:
        """A build that never got its job fails after an hour."""
        with mock.patch("apps.catalog.images.tasks.prepare_build.delay"):
            build = builds.start_build(
                source=self.source,
                recipe_path="fortinet/fortigate",
                vendor_upload=self.vendor_file(),
                version="7.6.7",
                disk_filename="fortios-v7.6.7.qcow2",
                target_reference=TARGET,
                host=self.host,
                user=self.admin,
            )
        with mock.patch("apps.catalog.images.tasks.prepare_build.delay") as again:
            builds.sweep_builds(now=timezone.now() + timedelta(minutes=20))
        again.assert_called_once_with(build.pk)
        builds.sweep_builds(now=timezone.now() + timedelta(hours=2))
        build.refresh_from_db()
        self.assertEqual(build.status, ImageBuild.Status.FAILED)

    def test_cancel(self) -> None:
        """Cancel fails the held job (the daemon's next call gets 409) and the build."""
        build = self.claimed()
        job = build.operation.jobs.get()
        builds.cancel_build(build, self.admin)
        job.refresh_from_db()
        build.refresh_from_db()
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertEqual(build.status, ImageBuild.Status.FAILED)
        self.assertEqual(build.operation.status, Operation.Status.CANCELLED)
        response = self.client.post(
            f"/daemon/v1/jobs/{job.pk}/log",
            {"seq": 1, "lines": ["make: x"]},
            content_type="application/json",
            headers=bearer(self.host),
        )
        self.assertEqual(response.status_code, 409)
        with self.assertRaises(builds.BuildRefused):
            builds.cancel_build(build, self.admin)

    def test_one_build_per_host(self) -> None:
        """A second build on a host with one running is refused."""
        self.claimed()
        with self.assertRaisesMessage(builds.BuildRefused, "already running on builder"):
            self.start()

    def test_no_build_while_a_prune_runs(self) -> None:
        """A build is refused while a prune of the host is queued or running."""
        prune_host(self.host, self.admin, {"build_cache"})
        with self.assertRaisesMessage(builds.BuildRefused, "Free disk space runs on builder"):
            self.start()

    def test_unsafe_names(self) -> None:
        """Shell metacharacters never reach the Makefile: upload, zip member, disk name."""
        with self.assertRaisesMessage(uploads.UploadError, "may only hold"):
            uploads.start_upload("n9kv$(id).qcow2", 10, self.admin, ImageUpload.Purpose.VENDOR_FILE)
        bad_member = self.vendor_file(data=vendor_zip({"for tios;id.qcow2": b"q"}))
        with self.assertRaisesMessage(builds.BuildRefused, "may only hold"):
            self.start(vendor_upload=bad_member, disk_filename="{name}")
        bomb = self.vendor_file(data=vendor_zip({"fortios.qcow2": b"q" * 5000}))
        with (
            override_settings(IMAGE_BUILD_MAX_VENDOR_GB=0),
            self.assertRaisesMessage(builds.BuildRefused, "once extracted"),
        ):
            self.start(vendor_upload=bomb)

    def test_check_target(self) -> None:
        """References are normalised as docker save writes them, or refused at once."""
        self.assertEqual(builds.check_target("docker.io/library/Alpine:3.20"), "alpine:3.20")
        self.assertEqual(builds.check_target("VRNETLAB/Fgt:7.6.7"), "vrnetlab/fgt:7.6.7")
        self.assertEqual(
            builds.check_target("registry.example.com:5000/netos/fgt:1"),
            "registry.example.com:5000/netos/fgt:1",
        )
        for bad in ("vrnetlab/fgt", "vrnetlab/f g:1", "vrnetlab/fgt:-x", "a/-b:1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                builds.check_target(bad)

    def test_chosen_template(self) -> None:
        """The template chosen in the dialog is the one updated."""
        first = make_template("A FortiGate", category="firewall", kind="fortinet_fortigate")
        chosen = make_template("B FortiGate", category="firewall", kind="fortinet_fortigate")
        build = self.claimed(update_template=True, template=chosen)
        self.send_archive(build, self.archive())
        self.end_job(build)
        builds.run_finish(build.pk)
        chosen.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual(chosen.default_image, TARGET)
        self.assertNotEqual(first.default_image, TARGET)
