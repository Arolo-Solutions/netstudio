"""Views of the Builds tab and the build dialog: both HTMX paths."""

from unittest import mock

from django.core.cache import cache
from django.template.defaultfilters import filesizeformat
from django.test import TestCase

from apps.accounts.roles import Role
from apps.catalog.images.services import upload as uploads
from apps.catalog.images.services.build_sources import DEFAULT_URL
from apps.catalog.models import BuildSource, Image, ImageBuild, ImageUpload
from apps.catalog.tests.images.factories import make_image, make_user
from apps.catalog.tests.images.test_build import (
    OCNOS_MAKEFILE,
    ROUTEROS_MAKEFILE,
    TARGET,
    UBUNTU_MAKEFILE,
    BuildTestMixin,
    vendor_zip,
)
from apps.gitsync.tests.helpers import git

HTMX = {"HX-Request": "true"}


class BuildViewTests(BuildTestMixin, TestCase):
    """Dialog, fields, start, the tab and the library row."""

    def setUp(self) -> None:
        """Sign in as the administrator of the mixin."""
        super().setUp()
        self.client.force_login(self.admin)

    def test_dialog_both_paths(self) -> None:
        """The dialog through htmx, the page otherwise; the recipes of the source listed."""
        response = self.client.get("/images/builds/new", headers=HTMX)
        self.assertContains(response, 'id="build-modal"')
        self.assertContains(response, "Fortinet FortiGate (fortinet/fortigate)")
        self.assertContains(response, "builder")
        page = self.client.get("/images/builds/new")
        self.assertContains(page, "<h1>Build an image</h1>")
        self.assertContains(page, "js/upload.js")

    def test_commit_warning_and_advanced(self) -> None:
        """First build of a source: a warning; same commit as the last build: one line. The
        Makefile file name and the push sit under Advanced, open once it was opened."""
        response = self.client.get("/images/builds/new", headers=HTMX)
        self.assertContains(response, "First build of this source")
        self.assertContains(response, 'name="advanced" value=""')
        self.assertNotContains(response, "<details open")
        self.start()
        ImageBuild.objects.update(status=ImageBuild.Status.SUCCEEDED)
        response = self.client.get("/images/builds/new", headers=HTMX)
        self.assertContains(response, "same as the last build")
        self.assertNotContains(response, "First build of this source")
        fields = self.client.post(
            "/images/builds/fields", {"source": self.source.pk, "advanced": "on"}, headers=HTMX
        )
        self.assertContains(fields, "<details open")

    def test_upload_status_inherits_nothing_from_the_form(self) -> None:
        """The status box of the vendor file polls itself: with the target of the build form it
        would replace the fields, then the dialog."""
        for headers in (HTMX, {}):
            response = self.client.get("/images/builds/new", headers=headers)
            self.assertContains(response, '<div data-upload-status hidden hx-disinherit="*">')

    def test_fields_follow_the_makefile(self) -> None:
        """A recipe outside the table: the version comes from the vendor file name and the
        image from VENDOR and NAME of its Makefile; a typed version stays."""
        from apps.catalog.images.services.build_sources import scan_source

        self.repo.commit(
            {
                "ipinfusion/ocnos/Makefile": OCNOS_MAKEFILE,
                "ipinfusion/ocnos/docker/Dockerfile": "FROM scratch\n",
            },
            "ocnos",
        )
        scan_source(self.source)
        vendor = self.vendor_file("OcNOS-SP-PLUS-x86-7.0.0-262-GA.qcow2", b"q" * 200)
        data = {
            "source": self.source.pk,
            "recipe": "ipinfusion/ocnos",
            "uploaded_vendor": vendor.pk,
            "version": "",
            "host": self.host.pk,
        }
        response = self.client.post("/images/builds/fields", data, headers=HTMX)
        self.assertContains(response, 'name="version" value="7.0.0-262"')
        self.assertContains(response, 'value="vrnetlab/ipinfusion_ocnos:7.0.0-262"')
        self.assertContains(response, 'name="auto_version" value="7.0.0-262"')
        data.update({"version": "7.0.0-custom", "auto_version": "7.0.0-262"})
        response = self.client.post("/images/builds/fields", data, headers=HTMX)
        self.assertContains(response, 'value="7.0.0-custom"')
        self.assertContains(response, 'value="vrnetlab/ipinfusion_ocnos:7.0.0-custom"')

    def test_routeros_fields(self) -> None:
        """RouterOS: no version proposed (its Makefile chains sed), so no image name either;
        the typed version gives vrnetlab/mikrotik_routeros and the vmdk keeps its name."""
        from apps.catalog.images.services.build_sources import scan_source

        self.repo.commit(
            {
                "mikrotik/routeros/Makefile": ROUTEROS_MAKEFILE,
                "mikrotik/routeros/docker/Dockerfile": "FROM scratch\n",
            },
            "routeros",
        )
        scan_source(self.source)
        vendor = self.vendor_file(
            "chr-7.16.2.vmdk.zip", vendor_zip({"chr-7.16.2.vmdk": b"v" * 200})
        )
        data = {
            "source": self.source.pk,
            "recipe": "mikrotik/routeros",
            "uploaded_vendor": vendor.pk,
            "version": "",
            "host": self.host.pk,
        }
        response = self.client.post("/images/builds/fields", data, headers=HTMX)
        self.assertContains(response, 'name="version" value=""')
        self.assertContains(response, 'name="auto_version" value=""')
        self.assertNotContains(response, "vrnetlab/mikrotik_routeros:")
        data["version"] = "7.16.2"
        response = self.client.post("/images/builds/fields", data, headers=HTMX)
        self.assertContains(response, 'value="vrnetlab/mikrotik_routeros:7.16.2"')
        self.assertContains(response, 'value="{name}"')

    def test_ubuntu_fields(self) -> None:
        """Ubuntu, a recipe at the top: listed by its label, a cloud image .img accepted, the
        typed codename gives vrnetlab/canonical_ubuntu and the disk name its Makefile reads."""
        from apps.catalog.images.services.build_sources import scan_source

        self.repo.commit(
            {"ubuntu/Makefile": UBUNTU_MAKEFILE, "ubuntu/docker/Dockerfile": "FROM scratch\n"},
            "ubuntu",
        )
        scan_source(self.source)
        response = self.client.get("/images/builds/new", headers=HTMX)
        self.assertContains(response, "Ubuntu VM (ubuntu)")
        vendor = self.vendor_file("jammy-server-cloudimg-amd64.img", b"q" * 200)
        data = {
            "source": self.source.pk,
            "recipe": "ubuntu",
            "uploaded_vendor": vendor.pk,
            "version": "jammy",
            "host": self.host.pk,
        }
        response = self.client.post("/images/builds/fields", data, headers=HTMX)
        self.assertContains(response, 'value="vrnetlab/canonical_ubuntu:jammy"')
        self.assertContains(response, 'value="jammy-ubuntu-cloud.qcow2"')
        self.assertNotContains(response, "disk image or the vendor zip")

    def test_fields_follow_the_recipe_and_the_version(self) -> None:
        """Proposed names follow; a typed target stays; the host checks use the file size."""
        vendor = self.vendor_file()
        data = {
            "source": self.source.pk,
            "recipe": "fortinet/fortigate",
            "uploaded_vendor": vendor.pk,
            "version": "7.6.7",
            "host": self.host.pk,
        }
        response = self.client.post("/images/builds/fields", data, headers=HTMX)
        self.assertContains(response, 'value="fortios-v7.6.7.qcow2"')
        self.assertContains(response, f'value="{TARGET}"')
        self.assertContains(response, f"{filesizeformat(vendor.size_bytes * 3)} needed")
        self.assertContains(response, f'<option value="{vendor.pk}" selected>')
        data.update(
            {
                "recipe": "paloalto/pan",
                "disk_filename": "fortios-v7.6.7.qcow2",
                "auto_disk": "fortios-v7.6.7.qcow2",
                "target_reference": "mine/fgt:1",
                "auto_target": TARGET,
            }
        )
        response = self.client.post("/images/builds/fields", data, headers=HTMX)
        self.assertContains(response, 'value="PA-VM-KVM-7.6.7.qcow2"')
        self.assertContains(response, 'value="mine/fgt:1"')
        self.assertRedirects(
            self.client.post("/images/builds/fields", data),
            "/images/builds/new",
            fetch_redirect_response=False,
        )

    def test_start_and_errors(self) -> None:
        """An invalid dialog is a 422 on its fields; a valid one queues the build."""
        response = self.client.post(
            "/images/builds/new",
            {"source": self.source.pk, "recipe": "fortinet/fortigate", "host": self.host.pk},
            headers=HTMX,
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Upload the vendor file", status_code=422)
        vendor = self.vendor_file()
        data = {
            "source": self.source.pk,
            "recipe": "fortinet/fortigate",
            "vendor_upload": vendor.pk,
            "version": "7.6.7",
            "host": self.host.pk,
            "keep_vendor_file": "on",
        }
        with mock.patch("apps.catalog.images.tasks.prepare_build.delay"):
            response = self.client.post("/images/builds/new", data, headers=HTMX)
        self.assertEqual(response.status_code, 200, response.content[:400])
        self.assertIn("close-modal", response.headers["HX-Trigger-After-Settle"])
        build = ImageBuild.objects.get()
        self.assertEqual(build.target_reference, TARGET)
        self.assertEqual(build.disk_filename, "fortios-v7.6.7.qcow2")
        self.assertTrue(build.keep_vendor_file)
        self.assertContains(response, 'id="builds-pane"')
        self.assertContains(response, "fortinet/fortigate")

    def test_builds_tab(self) -> None:
        """The tab lists the sources, their recipes and the builds, polling while one runs."""
        with mock.patch("apps.catalog.images.tasks.prepare_build.delay"):
            self.start()
        response = self.client.get("/images/?tab=builds")
        self.assertContains(response, "vrnetlab")
        self.assertContains(response, "paloalto/pan")
        self.assertContains(response, TARGET)
        self.assertContains(response, 'hx-trigger="every 3s"')
        self.assertContains(response, "Fetch recipe")
        self.assertContains(response, "recipe exported at")
        fragment = self.client.get("/images/?tab=builds", headers=HTMX)
        self.assertNotContains(fragment, "<html")
        self.assertContains(fragment, 'id="builds-pane"')

    def test_vendor_files_listed_and_deleted(self) -> None:
        """The tab lists the vendor files with the builds that keep them; one a running build
        uses cannot be deleted, then it can: the file goes, the build keeps its name."""
        build = self.start(keep_vendor_file=True)
        upload = build.vendor_upload
        path = uploads.temp_file(upload)
        url = f"/images/vendor-files/{upload.pk}/delete"
        tab = self.client.get("/images/?tab=builds")
        self.assertContains(tab, f'id="vendor-file-{upload.pk}"')
        self.assertContains(tab, "Build running")
        self.assertNotContains(tab, f'hx-post="{url}"')
        refused = self.client.post(url, headers=HTMX)
        self.assertIn("running build", str(refused.headers))
        self.assertTrue(ImageUpload.objects.filter(pk=upload.pk).exists())
        ImageBuild.objects.update(status=ImageBuild.Status.SUCCEEDED)
        tab = self.client.get("/images/?tab=builds")
        self.assertContains(tab, f'hx-post="{url}"')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, headers=HTMX)
        self.assertContains(response, 'id="builds-pane"')
        self.assertFalse(ImageUpload.objects.filter(pk=upload.pk).exists())
        self.assertFalse(path.exists())
        build.refresh_from_db()
        self.assertEqual(build.vendor_filename, upload.filename)
        self.assertContains(response, "No vendor files")

    def test_library_row(self) -> None:
        """A built image shows "Built", its recipe, commit and vendor file hash."""
        build = self.start()
        image = make_image(*TARGET.split(":"), source=Image.Source.BUILD)
        ImageBuild.objects.filter(pk=build.pk).update(image=image)
        response = self.client.get("/images/?tab=library")
        self.assertContains(response, 'badge--soft">Built')
        self.assertContains(response, f"fortinet/fortigate @ {build.short_commit}")
        self.assertContains(response, build.short_sha256)
        filtered = self.client.get("/images/?tab=library&source=build")
        self.assertContains(filtered, TARGET.split(":")[0])

    def test_role_required(self) -> None:
        """A user who is not an administrator gets 403."""
        self.client.force_login(make_user("viewer", Role.LAB_USER))
        self.assertEqual(self.client.get("/images/builds/new").status_code, 403)


class BuildSourceViewTests(BuildTestMixin, TestCase):
    """Add, edit, scan and delete a build source."""

    def setUp(self) -> None:
        """Sign in as the administrator of the mixin."""
        super().setUp()
        self.client.force_login(self.admin)

    def test_new_form_proposes_upstream_vrnetlab(self) -> None:
        """The empty form holds the public upstream repository, its default branch and no
        credentials."""
        response = self.client.get("/images/build-sources/new", headers=HTMX)
        self.assertEqual(DEFAULT_URL, "https://github.com/srl-labs/vrnetlab.git")
        self.assertContains(response, DEFAULT_URL)
        self.assertContains(response, 'value="master"')
        self.assertRegex(
            response.content.decode(), r'<input type="radio" name="auth" value="none"[^>]* checked'
        )

    def test_add_scans(self) -> None:
        """Adding a source scans it; the pane comes back out of band."""
        response = self.client.post(
            "/images/build-sources/new",
            {
                "name": "upstream",
                "url": self.repo.url,
                "ref": "arolo/patched",
                "auth": "none",
                "confirm_scan": "on",
            },
            headers=HTMX,
        )
        self.assertEqual(response.status_code, 200)
        source = BuildSource.objects.get(name="upstream")
        self.assertEqual(source.recipes, ["fortinet/fortigate", "paloalto/pan"])
        self.assertIn("2 recipes", response.headers["HX-Trigger"])

    def test_https_needs_a_token_and_keeps_it(self) -> None:
        """An HTTPS token is required, then kept on edit while the URL stays."""
        data = {
            "name": "fork",
            "url": "https://git.example.com/lab/vrnetlab.git",
            "ref": "main",
            "auth": "https_token",
            "username": "deploy",
        }
        response = self.client.post("/images/build-sources/new", data, headers=HTMX)
        self.assertEqual(response.status_code, 422)
        with mock.patch("apps.catalog.images.views.builds.build_sources.scan_source") as scan:
            scan.return_value = []
            self.client.post(
                "/images/build-sources/new", {**data, "token": "glpat-secret"}, headers=HTMX
            )
            source = BuildSource.objects.get(name="fork")
            self.assertEqual(source.get_secret(), "glpat-secret")
            self.assertNotIn("glpat-secret", source.secret_encrypted)
            edit = self.client.get(f"/images/build-sources/{source.pk}/edit", headers=HTMX)
            self.assertNotContains(edit, "glpat-secret")
            self.client.post(
                f"/images/build-sources/{source.pk}/edit", {**data, "ref": "v2"}, headers=HTMX
            )
        source.refresh_from_db()
        self.assertEqual((source.ref, source.get_secret()), ("v2", "glpat-secret"))

    def test_refs_list_the_branches_and_tags(self) -> None:
        """Owner request 2026-11-03: the edit page loads the branches and tags of the source as
        a list that fills the field; the field still takes any name."""
        git(
            "push", "--quiet", "origin", "HEAD:refs/heads/fix/n9kv-second-boot", cwd=self.repo.clone
        )
        for tag in ("v1.2", "v1.10"):
            git("tag", "-a", tag, "-m", "release", cwd=self.repo.clone)
            git("push", "--quiet", "origin", tag, cwd=self.repo.clone)
        cache.clear()
        edit = self.client.get(f"/images/build-sources/{self.source.pk}/edit")
        refs_url = f"/images/build-sources/{self.source.pk}/refs"
        self.assertContains(edit, f'hx-get="{refs_url}"')
        response = self.client.get(refs_url, headers=HTMX)
        self.assertContains(response, '<optgroup label="Branches">')
        self.assertContains(response, '<option value="arolo/patched">arolo/patched</option>')
        self.assertContains(response, '<option value="fix/n9kv-second-boot">')
        # Newest version first: v1.10 before v1.2.
        self.assertContains(
            response,
            '<optgroup label="Tags"><option value="v1.10">v1.10</option><option value="v1.2">',
        )
        self.assertNotContains(response, "^{}")
        self.assertContains(response, "Choose: 2 branches, 2 tags")
        # Kept a few minutes; ?fresh=1 asks the repository again.
        git("push", "--quiet", "origin", "HEAD:refs/heads/later", cwd=self.repo.clone)
        self.assertNotContains(self.client.get(refs_url), "later")
        self.assertContains(self.client.get(refs_url + "?fresh=1"), '<option value="later">')

    def test_refs_error_and_new_form(self) -> None:
        """A repository that cannot be read says why; a new source has no list yet."""
        source = BuildSource.objects.create(
            name="gone", url="file:///nonexistent/repo.git", auth=BuildSource.Auth.NONE
        )
        response = self.client.get(f"/images/build-sources/{source.pk}/refs", headers=HTMX)
        self.assertContains(response, "Cannot list the branches and tags")
        self.assertContains(response, "Try again")
        new = self.client.get("/images/build-sources/new")
        self.assertContains(new, "Once the source is saved, its branches and tags are offered")
        self.assertNotContains(new, "/refs")

    def test_ssh_source_gets_a_key(self) -> None:
        """An SSH source gets a key pair and is not scanned before the key is on the repo."""
        response = self.client.post(
            "/images/build-sources/new",
            {
                "name": "ssh",
                "url": "git@git.example.com:lab/vrnetlab.git",
                "ref": "main",
                "auth": "ssh_key",
            },
            headers=HTMX,
        )
        self.assertEqual(response.status_code, 200)
        source = BuildSource.objects.get(name="ssh")
        self.assertTrue(source.ssh_public_key.startswith("ssh-ed25519 "))
        self.assertIsNone(source.scanned_at)

    def test_scan_and_delete(self) -> None:
        """Scan again; delete refuses while a build runs, then deletes."""
        response = self.client.post(f"/images/build-sources/{self.source.pk}/scan", headers=HTMX)
        self.assertIn("2 recipes", response.headers["HX-Trigger"])
        with mock.patch("apps.catalog.images.tasks.prepare_build.delay"):
            build = self.start()
        response = self.client.post(f"/images/build-sources/{self.source.pk}/delete", headers=HTMX)
        self.assertIn("build running", response.headers["HX-Trigger"])
        ImageBuild.objects.filter(pk=build.pk).update(status=ImageBuild.Status.FAILED)
        response = self.client.post(f"/images/build-sources/{self.source.pk}/delete")
        self.assertRedirects(response, "/images/?tab=builds", fetch_redirect_response=False)
        self.assertFalse(BuildSource.objects.exists())
        build.refresh_from_db()
        self.assertEqual(build.source_url, self.repo.url)
