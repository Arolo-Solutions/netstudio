"""Packs and the Git of the lab (packs in Git, phase 6).

Packs have their own repositories (``catalog.PackSource``): the Git of the lab holds no pack.
What stays here is what the lab does with packs: the ones it applies, the export, and
the proof that a commit writes nothing under ``packs/``.
"""

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.services import packs as catalog_packs
from apps.catalog.tests.test_packs import make_pack
from apps.gitsync.services.commit import commit
from apps.gitsync.tests.helpers import BareRepo, GitTestMixin, git, link, make_git_lab
from apps.labs.models import LabPack, LabShare, LabStack, NodeConfig
from apps.labs.services import lab_packs
from apps.labs.services.configs import add_version
from apps.labs.tests.helpers import HTMX, make_user
from apps.labs.tests.test_stacks import make_stack
from apps.labs.tests.topology_data import make_templates

STEPS = [{"type": "wait", "container": "${node:tool}", "timeout": 60}]


class PacksGitCase(GitTestMixin, TestCase):
    """A lab whose stack applies a pack, linked to an empty bare repository."""

    folder = "evpn-fabric"

    def setUp(self) -> None:
        """Lab, stack instance, pack with files, bare repository, remote."""
        make_templates()
        self.repo = BareRepo()
        self.addCleanup(self.repo.cleanup)
        self.lab = make_git_lab()
        self.owner = self.lab.owner
        self.owner.email = "ana@example.com"
        self.owner.save()
        self.stack = make_stack()
        instance = LabStack(lab=self.lab, stack=self.stack, name="tool1")
        instance.take_snapshot(self.stack)
        instance.save()
        self.pack = make_pack("Kit", description="d", steps=STEPS)
        catalog_packs.put_file(self.pack, "m.json", b'{"m": 1}')
        LabPack.objects.create(lab=self.lab, pack=self.pack)
        self.remote = link(self.lab, self.repo.url, folder=self.folder)

    def in_repo(self, name: str, ref: str = "main") -> str:
        """A file of the bare repository."""
        return git(
            "show", f"{ref}:{self.folder + '/' if self.folder else ''}{name}", cwd=self.repo.bare
        )


class NoPacksInGitTests(PacksGitCase):
    """The Git of the lab holds configurations only."""

    def test_a_commit_writes_nothing_under_packs(self) -> None:
        """Even with a pack applied, the commit holds the configuration and the YAML only."""
        node = self.lab.nodes.get(name="spine1")
        config = add_version(node, b"hostname spine1\n", NodeConfig.Origin.UPLOAD).config
        result = commit(self.remote, self.owner, [(node, config)], "spine1", True)
        self.assertTrue(result.push.pushed)
        names = git("ls-tree", "-r", "--name-only", "main", cwd=self.repo.bare).splitlines()
        self.assertIn(f"{self.folder}/configs/spine1.cfg", names)
        self.assertFalse([n for n in names if "/packs/" in f"/{n}" or n.startswith("packs/")])

    def test_pathspecs_do_not_name_packs(self) -> None:
        """At the root, only ``configs``, ``files`` and the YAML; in a folder, the folder."""
        self.remote.folder = ""
        self.assertEqual(self.remote.pathspecs, ["configs", "files", f"{self.lab.name}.clab.yml"])
        self.assertEqual(self.remote.sparse_dirs, ["configs", "files"])

    def test_the_read_back_page_and_url_are_gone(self) -> None:
        from django.urls import NoReverseMatch

        with self.assertRaises(NoReverseMatch):
            reverse("gitsync:packs-pull", args=[self.lab.pk])

    def test_the_packs_tab_has_no_git_part_and_works_without_a_link(self) -> None:
        """Same page with or without a linked repository, and it points to the Packs page."""
        self.client.force_login(self.owner)
        url = reverse("labs:detail", args=[self.lab.pk]) + "?tab=packs"
        linked = self.client.get(url)
        self.remote.delete()
        free = self.client.get(url)
        for page in (linked, free):
            self.assertContains(page, 'id="pack-instances"')
            self.assertContains(page, 'id="lab-packs"')
            self.assertNotContains(page, 'data-action="packs-commit"')
            self.assertNotContains(page, 'data-action="packs-pull"')
            self.assertNotContains(page, 'id="packs-table"')

    def test_the_commit_dialog_has_no_packs_section(self) -> None:
        self.client.force_login(self.owner)
        page = self.client.get(reverse("gitsync:commit", args=[self.lab.pk]), **HTMX)
        self.assertNotContains(page, "git-commit-packs")
        self.assertNotContains(page, "packs/&lt;name&gt;")


class ExportPacksTests(PacksGitCase):
    """The Export of the lab (``export.zip``) carries the packs like the Git does."""

    def archive(self):
        """The export of the lab as a zip."""
        import zipfile
        from io import BytesIO

        from apps.labs.services.configs import export_zip

        return zipfile.ZipFile(BytesIO(export_zip(self.lab)))

    def test_packs_in_the_export(self) -> None:
        """packs/<slug>/pack.json and files/ hold exactly what a commit would write."""
        zipped = self.archive()
        names = set(zipped.namelist())
        base = f"packs/{self.pack.slug}"
        self.assertIn(f"{base}/pack.json", names)
        self.assertIn(f"{base}/files/m.json", names)
        version = catalog_packs.legacy_version(self.pack)
        for relative, data in catalog_packs.version_layout(self.pack, version).items():
            self.assertEqual(zipped.read(f"{base}/{relative}"), data)
        self.assertIn("evpn-fabric.clab.yml", names)

    def test_only_the_packs_the_lab_uses(self) -> None:
        """A pack the lab does not apply is not exported; none: no packs/ entry."""
        make_pack("Unused")
        names = self.archive().namelist()
        self.assertFalse([n for n in names if n.startswith("packs/unused")])
        lab_packs.set_packs(self.lab, [])
        self.assertFalse([n for n in self.archive().namelist() if n.startswith("packs/")])

    def test_the_export_view_serves_it(self) -> None:
        """/labs/<id>/export.zip sends the packs too, to a user with read access."""
        import zipfile
        from io import BytesIO

        self.client.force_login(self.owner)
        response = self.client.get(reverse("labs:export", args=[self.lab.pk]))
        self.assertEqual(response.status_code, 200)
        names = zipfile.ZipFile(BytesIO(response.content)).namelist()
        self.assertIn(f"packs/{self.pack.slug}/pack.json", names)

    def test_no_secret_in_a_pack_export(self) -> None:
        """The pack files are those of the pack: no account password, no kept token."""
        from apps.labs.models import LabStack
        from apps.operations.services.provision import KEY_PASSWORD

        instance = LabStack.objects.get(lab=self.lab)
        instance.set_provision_state({KEY_PASSWORD: "p" * 24, "token": "T" * 30})
        instance.save()
        zipped = self.archive()
        blob = b"".join(zipped.read(n) for n in zipped.namelist() if n.startswith("packs/"))
        self.assertNotIn(b"T" * 30, blob)
        self.assertNotIn(("p" * 24).encode(), blob)


class LabPacksTabTests(PacksGitCase):
    """The packs of the lab: chosen once in the Packs tab, each instance receives the
    section of its stack."""

    def setUp(self) -> None:
        """A second pack, the instance, signed in as the owner."""
        super().setUp()
        self.second = make_pack("Second", steps=[])
        self.instance = LabStack.objects.get(lab=self.lab)
        self.client.force_login(self.owner)

    def url(self) -> str:
        """The URL of the action."""
        return reverse("labs:packs", args=[self.lab.pk])

    def post(self, **data):
        """Post an action of the Packs tab."""
        return self.client.post(self.url(), data, **HTMX)

    def chosen(self) -> list[int]:
        """The ids of the packs of the lab, in order."""
        return list(LabPack.objects.filter(lab=self.lab).values_list("pack_id", flat=True))

    def tab(self):
        """The Packs tab."""
        return self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=packs")

    def test_add_move_remove_without_git(self) -> None:
        """Add after the others, move up and down, remove; no Git link involved."""
        self.remote.delete()
        self.post(action="add", pack=self.second.pk)
        self.assertEqual(self.chosen(), [self.pack.pk, self.second.pk])
        self.post(action="up", pack=self.second.pk)
        self.assertEqual(self.chosen(), [self.second.pk, self.pack.pk])
        self.post(action="down", pack=self.second.pk)
        self.assertEqual(self.chosen(), [self.pack.pk, self.second.pk])
        self.post(action="remove", pack=self.pack.pk)
        self.assertEqual(self.chosen(), [self.second.pk])

    def test_the_tab_lists_the_packs_and_what_each_instance_receives(self) -> None:
        page = self.tab()
        self.assertContains(page, 'id="lab-packs"')
        self.assertContains(page, f'id="lab-pack-{self.pack.pk}"')
        self.assertContains(page, 'id="pack-instances"')
        self.assertContains(page, "step 1", msg_prefix="the step of the pack follows the stack's")
        self.assertContains(page, 'data-action="pack-add"')

    def test_every_instance_receives_the_packs_of_the_lab(self) -> None:
        """Two instances of the same stack each receive the section."""
        other = LabStack(lab=self.lab, stack=self.stack, name="tool2")
        other.take_snapshot(self.stack)
        other.save()
        self.post(action="add", pack=self.second.pk)
        for instance in (self.instance, other):
            packs = [pack for pack, _ in lab_packs.applied(instance)]
            self.assertEqual(packs, [self.pack, self.second], instance.name)

    def test_provisioning_uses_the_packs_of_the_lab(self) -> None:
        """The steps and files the job gets are those of the packs of the lab."""
        import base64

        from apps.operations.services.provision import build_payload

        catalog_packs.put_file(self.second, "extra.json", b"{}")
        self.stack.steps = [{"type": "wait", "container": "c"}]
        self.stack.api = {"url": "http://x"}
        self.stack.save()
        self.post(action="remove", pack=self.pack.pk)
        self.post(action="add", pack=self.second.pk)
        payload, _ = build_payload(LabStack.objects.get(pk=self.instance.pk))
        self.assertEqual(list(payload["files"]), ["extra.json"])
        self.assertEqual(base64.b64decode(payload["files"]["extra.json"]), b"{}")
        self.assertEqual(len(payload["steps"]), 1, "the pack removed is no longer applied")

    def test_refused_when_the_steps_do_not_fit_an_instance(self) -> None:
        """A pack whose steps name a member the stack lacks is refused, nothing saved."""
        bad = make_pack("Bad", steps=[{"type": "wait", "container": "${node:ghost}"}])
        response = self.post(action="add", pack=bad.pk)
        self.assertIn("ghost", response["HX-Trigger"])
        self.assertIn("tool1", response["HX-Trigger"])
        self.assertEqual(self.chosen(), [self.pack.pk])

    def test_write_access_is_needed(self) -> None:
        """A reader changes nothing; an unknown pack or action is refused."""
        reader = make_user("rita", Role.VIEWER)
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        self.client.force_login(reader)
        self.assertEqual(self.post(action="add", pack=self.second.pk).status_code, 403)
        self.client.force_login(self.owner)
        self.assertIn("Pick a pack", self.post(action="add", pack=99999)["HX-Trigger"])
        self.assertIn("Unknown action", self.post(action="nope", pack=self.second.pk)["HX-Trigger"])
        self.assertEqual(self.chosen(), [self.pack.pk])
