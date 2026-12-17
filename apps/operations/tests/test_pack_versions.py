"""Packs versioned in their own Git: a lab applies the version each of its packs is pinned to
(the pin is on the lab, each instance receives the section of its stack)."""

import io
import json
import zipfile

from apps.catalog.models import Pack, PackSource, PackVersion
from apps.catalog.services import pack_git
from apps.catalog.tests.test_pack_git import GitCase, Repo  # noqa: F401  (GitCase builds the repo)
from apps.labs.models import LabPack, LabStack
from apps.labs.services import lab_packs as ip
from apps.labs.services.configs import export_zip
from apps.operations.services.provision import (
    ProvisionRefused,
    build_payload,
    instance_steps,
    panel,
    provision,
)
from apps.operations.tests.test_provision import ProvisionTestCase

W1 = {"type": "wait", "container": "${node:db}", "name": "one"}
W2 = {"type": "wait", "container": "${node:db}", "name": "two"}


class GitPackCase(ProvisionTestCase, GitCase):
    """The instance of ``ProvisionTestCase`` with a pack from a local repository, two tags."""

    def setUp(self) -> None:
        ProvisionTestCase.setUp(self)
        GitCase.setUp(self)
        self.repo.stacks = [self.stack.slug]
        self.repo.pack("kit", "Git kit", steps=[W1], files={"m.json": '{"v": 1}'})
        self.v1 = self.repo.commit(tag="v1")
        self.repo.pack("kit", "Git kit", steps=[W1, W2], files={"m.json": '{"v": 2}'})
        self.v2 = self.repo.commit(tag="v2")
        self.source_ = self.source()
        self.pack = pack_git.add_pack(self.source_, "kit", "v1")
        pack_git.read_version(self.pack, "v2")
        ip.set_packs(self.lab, [Pack.objects.get(name="Kit").pk, self.pack.pk])

    def steps_names(self) -> list:
        return [s.get("name") for s in instance_steps(self.instance)]

    def link(self, pack=None) -> LabPack:
        return LabPack.objects.get(lab=self.lab, pack=pack or self.pack)

    def version_of(self, pack=None):
        return ip.version_of(self.link(pack))


class VersionOfTests(GitPackCase):
    def test_no_pin_takes_the_newest_version_read(self) -> None:
        self.assertEqual(self.version_of().commit, self.v2)

    def test_the_pin_wins(self) -> None:
        version = ip.pin(self.lab, self.pack, "v1")
        self.assertEqual(version.commit, self.v1)
        self.assertEqual(self.link().pin, {"ref": "v1", "commit": self.v1})
        self.assertEqual(self.version_of().commit, self.v1)

    def test_a_pinned_commit_that_is_not_read_is_named(self) -> None:
        LabPack.objects.filter(lab=self.lab, pack=self.pack).update(ref="v9", commit="f" * 40)
        with self.assertRaisesMessage(ip.PackNotRead, "v9 is not read"):
            self.version_of()

    def test_a_source_pack_never_read_has_no_version(self) -> None:
        other = Pack.objects.create(name="Other", source=self.source_, folder="zz")
        with self.assertRaisesMessage(ip.PackNotRead, "has no version read yet"):
            ip.version_of(LabPack(lab=self.lab, pack=other))

    def test_a_pack_without_source_is_its_legacy_content(self) -> None:
        kit = Pack.objects.get(name="Kit")
        self.assertTrue(self.version_of(kit).is_legacy)

    def test_label(self) -> None:
        version = ip.pin(self.lab, self.pack, "v1")
        text = ip.label(self.pack, version, ip.pinned(self.lab, self.pack))
        self.assertEqual(text, f"Git kit @ v1 ({self.v1[:7]})")
        legacy = self.version_of(Pack.objects.get(name="Kit"))
        self.assertEqual(ip.label(legacy.pack, legacy), "Kit")

    def test_pin_refuses_a_pack_without_source_and_an_unknown_ref(self) -> None:
        with self.assertRaises(ip.PacksRefused):
            ip.pin(self.lab, Pack.objects.get(name="Kit"))
        with self.assertRaisesMessage(Exception, "no branch, tag or commit called nope"):
            ip.pin(self.lab, self.pack, "nope")
        self.assertIsNone(self.link().pin)
        other = Pack.objects.create(name="Other", source=self.source_, folder="zz")
        with self.assertRaisesMessage(ip.PacksRefused, "add it first"):
            ip.pin(self.lab, other)


class ProvisioningUsesThePinTests(GitPackCase):
    def test_steps_and_files_come_from_the_pinned_version(self) -> None:
        ip.pin(self.lab, self.pack, "v1")
        self.assertEqual(self.steps_names().count("two"), 0)
        payload, _ = build_payload(self.instance)
        self.assertEqual([s.get("name") for s in payload["steps"]].count("one"), 1)
        self.assertEqual(json.loads(self._file(payload, "m.json")), {"v": 1})
        ip.pin(self.lab, self.pack, "v2")
        payload, _ = build_payload(self.instance)
        self.assertEqual([s.get("name") for s in payload["steps"]].count("two"), 1)
        self.assertEqual(json.loads(self._file(payload, "m.json")), {"v": 2})

    def test_an_instance_runs_only_the_section_of_its_stack(self) -> None:
        other = {"type": "wait", "container": "m", "name": "maestro only"}
        base = self.repo.work / "kit"
        meta = {
            "name": "Git kit",
            "description": "d",
            "stacks": {self.stack.slug: {"steps": [W1]}, "prelude-maestro": {"steps": [other]}},
        }
        (base / "pack.json").write_text(json.dumps(meta))
        self.repo.commit(tag="v3")
        ip.pin(self.lab, self.pack, "v3")
        payload, _ = build_payload(self.instance)
        names = [s.get("name") for s in payload["steps"]]
        self.assertEqual(names.count("one"), 1)
        self.assertNotIn("maestro only", names)
        self.assertIn("m.json", payload["files"], "the files are shared by the sections")

    def _file(self, payload, name) -> str:
        import base64

        return base64.b64decode(payload["files"][name]).decode()

    def test_the_panel_names_the_pack_and_its_version(self) -> None:
        ip.pin(self.lab, self.pack, "v1")
        shown = panel(LabStack.objects.get(pk=self.instance.pk), True)["packs"]
        self.assertIn(f"Git kit @ v1 ({self.v1[:7]})", shown)
        self.assertIn("Kit", shown)

    def test_provision_pins_a_pack_without_pin_at_its_default_branch(self) -> None:
        operation = provision(self.instance, self.owner)
        self.assertEqual(self.link().pin, {"ref": "main", "commit": self.v2})
        self.assertTrue(operation.pk)

    def test_provision_is_refused_with_the_reason_when_the_repository_is_gone(self) -> None:
        PackSource.objects.filter(pk=self.source_.pk).update(url=f"file://{self.root}/gone.git")
        with self.assertRaisesMessage(ProvisionRefused, "cannot be read from its repository"):
            provision(self.instance, self.owner)

    def test_an_unread_pack_refuses_the_payload_not_the_panel(self) -> None:
        PackVersion.objects.filter(pack=self.pack).delete()
        self.assertEqual(self.steps_names().count("one"), 0)
        with self.assertRaisesMessage(ProvisionRefused, "has no version read yet"):
            build_payload(self.instance)


class ExportTests(GitPackCase):
    def names(self) -> set[str]:
        with zipfile.ZipFile(io.BytesIO(export_zip(self.lab))) as archive:
            return set(archive.namelist())

    def test_export_holds_the_pinned_version_of_each_pack(self) -> None:
        ip.pin(self.lab, self.pack, "v1")
        with zipfile.ZipFile(io.BytesIO(export_zip(self.lab))) as archive:
            names = set(archive.namelist())
            self.assertIn("packs/git-kit/pack.json", names)
            self.assertEqual(archive.read("packs/git-kit/files/m.json"), b'{"v": 1}')
            meta = json.loads(archive.read("packs/git-kit/pack.json"))
        self.assertEqual(meta["stacks"], {self.stack.slug: {"steps": [W1]}})
        self.assertIn("packs/kit/pack.json", names, "the legacy pack too")

    def test_a_pack_is_exported_once_for_the_lab(self) -> None:
        ip.pin(self.lab, self.pack, "v2")
        second = LabStack(lab=self.lab, stack=self.stack, name="tool2")
        second.take_snapshot(self.stack)
        second.save()
        names = self.names()
        self.assertIn("packs/git-kit/pack.json", names)
        self.assertFalse([name for name in names if name.startswith("packs/git-kit@")])


class PacksTabTests(GitPackCase):
    """The Packs tab: choose the version of a pack of the lab, update, refresh the list."""

    HTMX = {"HTTP_HX_REQUEST": "true"}

    def setUp(self) -> None:
        super().setUp()
        self.client.force_login(self.owner)
        pack_git.list_refs(self.source_)

    def post(self, **data):
        from django.urls import reverse

        return self.client.post(
            reverse("labs:packs", args=[self.lab.pk]),
            {"pack": self.pack.pk, **data},
            **self.HTMX,
        )

    def tab(self):
        from django.urls import reverse

        return self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=packs")

    def pin_of(self):
        return self.link().pin

    def test_the_tab_lists_tags_and_branches_and_the_unread_state(self) -> None:
        PackVersion.objects.filter(pack=self.pack).delete()
        page = self.tab()
        self.assertContains(page, 'data-action="pack-version"')
        self.assertContains(page, "no version read")
        from django.urls import reverse

        dialog = self.client.get(
            reverse("labs:pack-version", args=[self.lab.pk]), {"pack": self.pack.pk}, **self.HTMX
        )
        self.assertContains(dialog, 'data-action="pack-pin"')
        self.assertContains(dialog, 'name="ref" value="v1"')
        self.assertContains(dialog, 'name="ref" value="main"')

    def test_choose_a_tag_then_a_commit(self) -> None:
        response = self.post(action="pin", ref="v1")
        self.assertEqual(response.status_code, 200)
        self.assertIn("lab1 applies Git kit @ v1", response.headers["HX-Trigger"])
        self.assertEqual(self.pin_of(), {"ref": "v1", "commit": self.v1})
        # The version column of the matrix (the block per instance that named it is gone).
        self.assertContains(self.tab(), f"v1 · {self.v1[:7]}")
        self.post(action="pin", ref="", ref_typed=self.v2)
        self.assertEqual(self.pin_of()["commit"], self.v2)

    def test_an_unknown_version_is_refused_with_the_reason_and_nothing_changes(self) -> None:
        response = self.post(action="pin", ref="nope")
        trigger = response.headers["HX-Trigger"]
        self.assertIn("no branch, tag or commit called nope", trigger)
        self.assertIn("error", trigger)
        self.assertIsNone(self.pin_of())

    def test_a_branch_that_moved_is_flagged_and_update_follows_it(self) -> None:
        self.post(action="pin", ref="main")
        self.repo.pack("kit", "Git kit", steps=[W1, W2, W2], files={"m.json": "3"})
        third = self.repo.commit()
        self.assertNotContains(self.tab(), "data-moved")
        self.post(action="refs")
        self.assertContains(self.tab(), "main has moved")
        self.post(action="update")
        self.assertEqual(self.pin_of(), {"ref": "main", "commit": third})
        self.assertNotContains(self.tab(), "data-moved")

    def test_a_section_for_a_stack_the_lab_lacks_is_said_unused(self) -> None:
        other = {"type": "wait", "container": "m", "name": "maestro only"}
        meta = {
            "name": "Git kit",
            "stacks": {self.stack.slug: {"steps": [W1]}, "prelude-maestro": {"steps": [other]}},
        }
        (self.repo.work / "kit" / "pack.json").write_text(json.dumps(meta))
        self.repo.commit(tag="v3")
        ip.pin(self.lab, self.pack, "v3")
        self.assertContains(self.tab(), "No Prelude Maestro in this lab: its section is not used")

    def test_in_the_dialog_a_typed_commit_wins_and_refresh_keeps_it_open(self) -> None:
        """Review r1 of the screens: the typed commit wins over the radio checked, Refresh the
        list shows the dialog again, a GET without htmx goes to the lab."""
        from django.urls import reverse

        url = reverse("labs:pack-version", args=[self.lab.pk])
        self.client.post(
            url,
            {"action": "pin", "pack": self.pack.pk, "ref": "v1", "ref_typed": self.v2},
            **self.HTMX,
        )
        self.assertEqual(self.pin_of()["commit"], self.v2)
        again = self.client.post(url, {"action": "refs", "pack": self.pack.pk}, **self.HTMX)
        self.assertContains(again, 'id="m-pack-version"')
        self.assertEqual(self.client.get(url, {"pack": self.pack.pk}).status_code, 302)
        # Pinned to a commit: the dialog shows it as a checked choice, the commit field is empty,
        # and a tag chosen then moves the pack.
        dialog = self.client.get(url, {"pack": self.pack.pk}, **self.HTMX)
        self.assertContains(dialog, f'name="ref" value="{self.v2}" checked')
        self.assertNotContains(
            dialog, 'name="ref_typed" placeholder="a1b2c3d" autocomplete="off" value='
        )
        self.client.post(
            url, {"action": "pin", "pack": self.pack.pk, "ref": "v1", "ref_typed": ""}, **self.HTMX
        )
        self.assertEqual(self.pin_of()["commit"], self.v1)
        plain = self.client.post(url, {"action": "refs", "pack": self.pack.pk})
        self.assertEqual(plain.status_code, 302, "without htmx, Refresh goes back to the lab")

    def test_a_user_without_write_access_sees_no_form(self) -> None:
        from apps.labs.tests.helpers import make_user

        reader = make_user("rita")
        self.client.force_login(reader)
        response = self.post(action="pin", ref="v1")
        self.assertIn(response.status_code, (403, 404))
        self.assertIsNone(self.pin_of())
