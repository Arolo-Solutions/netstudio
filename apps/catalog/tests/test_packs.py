"""Tests of the packs (provisioning 2.2): models, services, pages, seed of ``demo_vpn``."""

import hashlib
import json
from io import StringIO
from pathlib import Path
from unittest import skipUnless

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Pack, PackFile, Stack, StackPack
from apps.catalog.models.pack import validate_file_name
from apps.catalog.services import packs
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_stacks import form_data, make_stack

#: The public repository leaves ``dev/packs/`` out (``publish/publish.sh``).
needs_demo_packs = skipUnless(
    (Path(settings.BASE_DIR) / "dev" / "packs").is_dir(), "dev/packs/ is not in this repository"
)


def make_pack(name: str = "Demo pack", stacks=None, **extra) -> Pack:
    """Create a saved pack written for ``stacks`` (default: every stack that exists now)."""
    pack = packs.save_pack(Pack(name=name, **extra))
    pack.for_stacks.set(Stack.objects.all() if stacks is None else stacks)
    return pack


class PackModelTests(TestCase):
    """Slug, files, size and hash, names."""

    def test_slug_set_from_name_once(self) -> None:
        """The slug comes from the name at creation and stays."""
        pack = make_pack("My Kit 1")
        self.assertEqual(pack.slug, "my-kit-1")
        pack.name = "Renamed"
        pack.save()
        self.assertEqual(Pack.objects.get(pk=pack.pk).slug, "my-kit-1")

    def test_file_size_and_hash(self) -> None:
        """A stored file keeps its size and the SHA-256 of its bytes."""
        pack = make_pack()
        file, created = packs.put_file(pack, "a.json", b'{"x": 1}')
        self.assertTrue(created)
        self.assertEqual(file.size, 8)
        self.assertEqual(file.sha256, hashlib.sha256(b'{"x": 1}').hexdigest())
        self.assertEqual(bytes(PackFile.objects.get(pk=file.pk).content), b'{"x": 1}')

    def test_put_file_replaces_same_name(self) -> None:
        """Putting the same name again replaces the bytes, no second row."""
        pack = make_pack()
        packs.put_file(pack, "a.json", b"one")
        file, created = packs.put_file(pack, "a.json", b"three")
        self.assertFalse(created)
        self.assertEqual(pack.files.count(), 1)
        self.assertEqual(bytes(PackFile.objects.get(pk=file.pk).content), b"three")

    def test_same_name_in_two_packs(self) -> None:
        """The name is unique per pack, not across packs."""
        packs.put_file(make_pack("A"), "x.txt", b"1")
        packs.put_file(make_pack("B"), "x.txt", b"2")
        self.assertEqual(PackFile.objects.filter(name="x.txt").count(), 2)

    def test_bad_names_refused(self) -> None:
        """Absolute paths, .. and odd characters are refused."""
        for name in ["", "/etc/passwd", "../x", "a/../b", "a b", "a//b", "./a", "a\\b"]:
            with self.subTest(name=name), self.assertRaises(ValidationError):
                validate_file_name(name)
        validate_file_name("mibs/CISCO-SMI.my")

    def test_over_10_mb_refused(self) -> None:
        """A file over 10 MB is refused."""
        pack = make_pack()
        with self.assertRaises(ValidationError):
            packs.put_file(pack, "big.bin", b"0" * (10 * 1024 * 1024 + 1))
        self.assertEqual(pack.files.count(), 0)

    def test_files_deleted_with_pack(self) -> None:
        """Deleting a pack deletes its files."""
        pack = make_pack()
        packs.put_file(pack, "a", b"1")
        packs.delete_pack(pack)
        self.assertEqual(PackFile.objects.count(), 0)


class PackStepsTests(TestCase):
    """The steps are a list of objects with a type."""

    def test_steps_must_be_a_list_of_typed_objects(self) -> None:
        """Other shapes are refused with a message naming the step."""
        self.assertEqual(packs.check_steps([]), [])
        wait = {"type": "wait", "container": "c"}
        self.assertEqual(packs.check_steps([wait]), [])
        self.assertTrue(packs.check_steps({"type": "wait"}))
        self.assertIn("steps[1]", packs.check_steps([wait, "x"])[0])
        self.assertIn("steps[0]", packs.check_steps([{}])[0])

    def test_save_refuses_bad_steps(self) -> None:
        """``save_pack`` raises on bad steps."""
        with self.assertRaises(ValidationError):
            packs.save_pack(Pack(name="Bad", steps=["x"]))


class StackPacksTests(TestCase):
    """Order of the packs of a stack, and delete protection."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A stack and three packs."""
        cls.stack = make_stack()
        cls.a, cls.b, cls.c = make_pack("A"), make_pack("B"), make_pack("C")

    def test_order_is_kept(self) -> None:
        """The packs come back in the order they were set."""
        packs.set_stack_packs(self.stack, [self.c.pk, self.a.pk])
        self.assertEqual(packs.stack_packs(self.stack), [self.c, self.a])
        packs.set_stack_packs(self.stack, [self.a.pk, self.b.pk, self.c.pk])
        self.assertEqual(packs.stack_packs(self.stack), [self.a, self.b, self.c])

    def test_unused_removed_unknown_and_duplicates_ignored(self) -> None:
        """A pack left out is unlinked; an unknown or repeated id is skipped."""
        packs.set_stack_packs(self.stack, [self.a.pk, self.b.pk])
        packs.set_stack_packs(self.stack, [self.b.pk, 9999, self.b.pk])
        self.assertEqual(packs.stack_packs(self.stack), [self.b])
        self.assertEqual(StackPack.objects.filter(stack=self.stack).count(), 1)

    def test_pack_in_use_cannot_be_deleted(self) -> None:
        """Delete is refused while a lab applies the pack, allowed after; a stack link left from
        before the "no default pack" decision blocks nothing and goes with the pack."""
        from apps.accounts.roles import Role
        from apps.labs.models import LabPack
        from apps.labs.tests.helpers import make_host, make_lab, make_user

        packs.set_stack_packs(self.stack, [self.a.pk])
        lab = make_lab(make_user("lab-owner", Role.ADMINISTRATOR), make_host("h-s"), name="lab-s")
        LabPack.objects.create(lab=lab, pack=self.a)
        with self.assertRaises(packs.PackInUse):
            packs.delete_pack(self.a)
        self.assertTrue(Pack.objects.filter(pk=self.a.pk).exists())
        LabPack.objects.filter(lab=lab).delete()
        packs.delete_pack(self.a)
        self.assertFalse(Pack.objects.filter(pk=self.a.pk).exists())

    def test_stack_delete_unlinks_packs_only(self) -> None:
        """Deleting a stack keeps its packs."""
        packs.set_stack_packs(self.stack, [self.a.pk])
        self.stack.delete()
        self.assertTrue(Pack.objects.filter(pk=self.a.pk).exists())

    def test_pack_rows_filter_on_use(self) -> None:
        """``pack_rows(used=...)``: the packs a lab applies, or the others."""
        from apps.accounts.roles import Role
        from apps.labs.models import LabPack
        from apps.labs.tests.helpers import make_host, make_lab, make_user

        lab = make_lab(make_user("w", Role.ADMINISTRATOR), make_host("h-w"), name="lab-w")
        LabPack.objects.create(lab=lab, pack=self.a)
        self.assertEqual([r["pack"] for r in packs.pack_rows(used="used")], [self.a])
        self.assertNotIn(self.a, [r["pack"] for r in packs.pack_rows(used="unused")])

    def test_usage_lists_labs_not_old_stack_links(self) -> None:
        """Usage names the labs that apply the pack; a stack link left from before counts not."""
        from apps.accounts.roles import Role
        from apps.labs.models import LabPack
        from apps.labs.tests.helpers import make_host, make_lab, make_user

        packs.set_stack_packs(self.stack, [self.a.pk])
        self.assertEqual((packs.usage(self.a).stacks, packs.usage(self.a).in_use), ([], False))
        lab = make_lab(make_user("u", Role.ADMINISTRATOR), make_host("h-u"), name="lab-u")
        LabPack.objects.create(lab=lab, pack=self.a)
        self.assertEqual(packs.usage(self.a).labs, ["lab-u"])


class PackPagesTests(TestCase):
    """Catalog Packs section and pack pages: administrators only."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a lab user and a pack with a file."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.user = make_user("lab", Role.LAB_USER)
        cls.pack = make_pack("Kit", description="A kit", steps=[{"type": "wait", "container": "c"}])
        cls.file, _ = packs.put_file(cls.pack, "mibs/X.my", b"MIB")

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def test_lab_user_refused(self) -> None:
        """Lab users get a 403 on every pack page and action."""
        self.client.force_login(self.user)
        pk, file_pk = self.pack.pk, self.file.pk
        for method, name, args in [
            ("get", "packs:new", []),
            ("post", "packs:new", []),
            ("get", "packs:detail", [pk]),
            ("post", "packs:detail", [pk]),
            ("get", "packs:delete", [pk]),
            ("post", "packs:delete", [pk]),
            ("post", "packs:file-upload", [pk]),
            ("post", "packs:file-delete", [pk, file_pk]),
            ("get", "packs:file-download", [pk, file_pk]),
        ]:
            with self.subTest(name=name, method=method):
                response = getattr(self.client, method)(reverse(name, args=args))
                self.assertEqual(response.status_code, 403)
        self.assertTrue(PackFile.objects.filter(pk=file_pk).exists())

    def test_anonymous_redirected(self) -> None:
        """No session: redirect to the login."""
        self.client.logout()
        response = self.client.get(reverse("packs:detail", args=[self.pack.pk]))
        self.assertEqual(response.status_code, 302)

    def test_packs_page(self) -> None:
        """The Packs page lists the pack with its description and a link; the Templates
        page no longer has a Packs section; the menu links to the page."""
        response = self.client.get(reverse("packs:list"))
        self.assertContains(response, 'id="pack-list"')
        self.assertContains(response, reverse("packs:detail", args=[self.pack.pk]))
        self.assertContains(response, "A kit")
        self.assertContains(response, "<span>Packs</span>")
        self.assertNotContains(self.client.get(reverse("templates:list")), 'id="pack-list"')

    def test_lab_user_refused_list(self) -> None:
        """Lab users get a 403 on the Packs page."""
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("packs:list")).status_code, 403)

    def test_create(self) -> None:
        """A valid form creates the pack with its steps and the user."""
        response = self.client.post(
            reverse("packs:new"),
            {
                "name": "New pack",
                "description": "d",
                "for_stacks": [Stack.objects.first().pk],
                "steps": '[{"type": "wait", "container": "c"}]',
            },
        )
        pack = Pack.objects.get(name="New pack")
        self.assertRedirects(response, reverse("packs:detail", args=[pack.pk]))
        self.assertEqual(pack.steps, [{"type": "wait", "container": "c"}])
        self.assertEqual(pack.updated_by, self.admin)

    def test_create_errors(self) -> None:
        """Bad JSON, a bad shape, a duplicate or empty name: 422, nothing saved."""
        url = reverse("packs:new")
        for data in [
            {"name": "X", "steps": "{not json"},
            {"name": "X", "steps": '{"type": "wait"}'},
            {"name": "X", "steps": '["wait"]'},
            {"name": "", "steps": ""},
            {"name": "Kit", "steps": ""},
            {"name": "NoStack", "steps": "", "for_stacks": []},
        ]:
            data = {"for_stacks": [Stack.objects.first().pk], **data}
            with self.subTest(data=data):
                self.assertEqual(self.client.post(url, data).status_code, 422)
        self.assertEqual(Pack.objects.count(), 1)

    def test_edit(self) -> None:
        """The page shows the steps; a post saves the changes."""
        url = reverse("packs:detail", args=[self.pack.pk])
        self.assertContains(self.client.get(url), "&quot;type&quot;: &quot;wait&quot;")
        stacks = [s.pk for s in self.pack.for_stacks.all()]
        self.client.post(
            url, {"name": "Kit", "description": "new", "steps": "", "for_stacks": stacks}
        )
        pack = Pack.objects.get(pk=self.pack.pk)
        self.assertEqual((pack.description, pack.steps), ("new", []))

    def test_upload_replace_delete_download(self) -> None:
        """Upload under the file name or a chosen name, replace, download, delete."""
        upload_url = reverse("packs:file-upload", args=[self.pack.pk])
        self.client.post(upload_url, {"file": SimpleUploadedFile("t.json", b"{}")})
        self.assertEqual(bytes(self.pack.files.get(name="t.json").content), b"{}")
        self.client.post(
            upload_url, {"name": "dir/t.json", "file": SimpleUploadedFile("o", b"[1]")}
        )
        self.assertTrue(self.pack.files.filter(name="dir/t.json").exists())
        self.client.post(upload_url, {"name": "t.json", "file": SimpleUploadedFile("o", b"[]")})
        replaced = self.pack.files.get(name="t.json")
        self.assertEqual(bytes(replaced.content), b"[]")
        self.assertEqual(self.pack.files.filter(name="t.json").count(), 1)
        download = self.client.get(reverse("packs:file-download", args=[self.pack.pk, replaced.pk]))
        self.assertEqual(download.content, b"[]")
        self.assertIn('filename="t.json"', download["Content-Disposition"])
        self.client.post(reverse("packs:file-delete", args=[self.pack.pk, replaced.pk]))
        self.assertFalse(self.pack.files.filter(name="t.json").exists())

    def test_upload_bad_name_or_missing_file(self) -> None:
        """A bad name or no file stores nothing."""
        url = reverse("packs:file-upload", args=[self.pack.pk])
        self.client.post(url, {"name": "../x", "file": SimpleUploadedFile("a", b"1")})
        self.client.post(url, {"name": "ok"})
        self.assertEqual(self.pack.files.count(), 1)

    def test_file_of_another_pack_not_reachable(self) -> None:
        """A file id under another pack is a 404."""
        other = make_pack("Other")
        for name, method in [
            ("packs:file-delete", "post"),
            ("packs:file-download", "get"),
        ]:
            response = getattr(self.client, method)(reverse(name, args=[other.pk, self.file.pk]))
            self.assertEqual(response.status_code, 404)
        self.assertTrue(PackFile.objects.filter(pk=self.file.pk).exists())

    def test_delete_page_and_modal(self) -> None:
        """The delete dialog (htmx) and page render; an unused pack is deleted."""
        url = reverse("packs:delete", args=[self.pack.pk])
        self.assertContains(self.client.get(url, HTTP_HX_REQUEST="true"), "pack-delete-modal")
        self.assertContains(self.client.get(url), "Delete Kit?")
        self.client.post(url)
        self.assertFalse(Pack.objects.filter(pk=self.pack.pk).exists())

    def test_delete_refused_while_a_lab_uses_it(self) -> None:
        """The pack stays, with a message; the page shows no delete button."""
        from apps.labs.models import LabPack
        from apps.labs.tests.helpers import make_host, make_lab

        lab = make_lab(self.admin, make_host("h-p"), name="lab-p")
        LabPack.objects.create(lab=lab, pack=self.pack)
        response = self.client.post(reverse("packs:delete", args=[self.pack.pk]), follow=True)
        self.assertTrue(Pack.objects.filter(pk=self.pack.pk).exists())
        self.assertContains(response, "used by 1 lab")
        self.assertNotContains(response, 'hx-get="' + reverse("packs:delete", args=[self.pack.pk]))


class PackDeleteHtmxTests(TestCase):
    """Delete a pack: in place from the Packs page, the Packs page loaded from the pack page."""

    HX = {"HTTP_HX_REQUEST": "true"}

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and two packs."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.pack = make_pack("Kit")
        cls.other = make_pack("Other kit")

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def test_list_dialog_posts_through_htmx(self) -> None:
        url = reverse("packs:delete", args=[self.pack.pk])
        dialog = self.client.get(url, **self.HX)
        self.assertContains(dialog, f'hx-post="{url}"')
        self.assertNotContains(dialog, 'name="from"')

    def test_delete_from_the_list_swaps_the_table(self) -> None:
        url = reverse("packs:delete", args=[self.pack.pk])
        response = self.client.post(url, HTTP_HX_CURRENT_URL="http://t/packs/?q=other", **self.HX)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Pack.objects.filter(pk=self.pack.pk).exists())
        self.assertContains(response, 'id="pack-list" hx-swap-oob="true"')
        self.assertContains(response, "Other kit")
        self.assertContains(response, "“other”", msg_prefix="the filters of the page are kept")
        self.assertEqual(
            json.loads(response["HX-Trigger"])["notify"]["message"], "Pack Kit deleted"
        )
        self.assertIn("close-modal", json.loads(response["HX-Trigger-After-Settle"]))

    def test_delete_from_the_pack_page_loads_the_list(self) -> None:
        url = reverse("packs:delete", args=[self.pack.pk])
        dialog = self.client.get(url + "?from=page", **self.HX)
        self.assertContains(dialog, 'name="from" value="page"')
        response = self.client.post(url, {"from": "page"}, **self.HX)
        self.assertEqual(response["HX-Redirect"], reverse("packs:list"))
        self.assertFalse(Pack.objects.filter(pk=self.pack.pk).exists())

    def test_refused_from_the_list_is_an_error_toast(self) -> None:
        from apps.labs.models import LabPack
        from apps.labs.tests.helpers import make_host, make_lab

        LabPack.objects.create(
            lab=make_lab(self.admin, make_host("h-d"), name="l-d"), pack=self.pack
        )
        response = self.client.post(reverse("packs:delete", args=[self.pack.pk]), **self.HX)
        self.assertTrue(Pack.objects.filter(pk=self.pack.pk).exists())
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(notify["status"], "error")
        self.assertIn("used by 1 lab", notify["message"])


class StackFormPacksTests(TestCase):
    """The stack page lists no pack and saving it sets none."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a stack and two packs."""
        from apps.catalog.tests.images.factories import make_image

        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        make_image(repository="nginx", tag="1.29-alpine")
        make_image(repository="postgres", tag="18-alpine")
        cls.stack = make_stack()
        cls.a, cls.b = make_pack("A"), make_pack("B")

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def test_page_lists_no_pack(self) -> None:
        """The stack page lists no pack: a lab chooses its packs."""
        response = self.client.get(reverse("stacks:detail", args=[self.stack.pk]))
        self.assertNotContains(response, f'data-pack-id="{self.a.pk}"')
        self.assertNotContains(response, f'name="pack_{self.a.pk}"')
        self.assertNotContains(response, "Packs written for this stack")

    def test_saving_the_stack_never_sets_packs(self) -> None:
        """Posted positions are ignored: the stack keeps no default pack."""
        data = form_data(name=self.stack.name, instance_name="demo")
        data.update({f"pack_{self.a.pk}": "2", f"pack_{self.b.pk}": "1"})
        response = self.client.post(reverse("stacks:detail", args=[self.stack.pk]), data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(packs.stack_packs(self.stack), [])


@needs_demo_packs
class SeedPacksTests(TestCase):
    """``seed_packs`` loads dev/packs/demo_vpn: 5 models, 4 MIBs and the transforms."""

    def run_seed(self) -> str:
        """Run the command, return its output."""
        out = StringIO()
        call_command("seed_packs", stdout=out)
        return out.getvalue()

    def test_demo_vpn(self) -> None:
        """The pack has 10 files, with the bytes of the repository."""
        self.run_seed()
        pack = Pack.objects.get(name="demo_vpn")
        names = list(pack.files.values_list("name", flat=True))
        self.assertEqual(len([n for n in names if n.startswith("demo_vpn-")]), 5)
        self.assertEqual(len([n for n in names if n.startswith("mibs/")]), 4)
        self.assertIn("transforms.json", names)
        self.assertEqual(len(names), 10)
        self.assertNotIn("setup.sh", names)
        source = Path(settings.BASE_DIR) / "dev" / "packs" / "demo_vpn" / "transforms.json"
        self.assertEqual(bytes(pack.files.get(name="transforms.json").content), source.read_bytes())

    def test_idempotent_and_keeps_edited_steps(self) -> None:
        """Running again adds no file and keeps the steps an administrator wrote."""
        self.run_seed()
        pack = Pack.objects.get(name="demo_vpn")
        self.assertTrue(pack.steps, "the steps of steps.json are set on the first load")
        kept = [{"type": "wait", "container": "c"}]
        Pack.objects.filter(pk=pack.pk).update(steps=kept)
        self.run_seed()
        self.assertEqual(Pack.objects.filter(name="demo_vpn").count(), 1)
        self.assertEqual(PackFile.objects.filter(pack=pack).count(), 10)
        self.assertEqual(Pack.objects.get(pk=pack.pk).steps, kept)


class ShippedProvisioningTests(TestCase):
    """The shipped Collector sequence and the demo_vpn pack steps are valid together."""

    @needs_demo_packs
    def test_shipped_sequences_are_valid(self) -> None:
        """Each shipped stack passes ``validate_steps`` with the members, secrets and files it
        uses, with its pack when it has one (checked on real tools)."""
        from apps.catalog.services.provision_steps import StepsContext, validate_steps

        call_command("seed_packs", stdout=StringIO())
        for slug, pack_name in [
            ("prelude-collector", "demo_vpn"),
            ("prelude-maestro", "maestro_examples"),
            ("prelude-topology-engine", None),
        ]:
            with self.subTest(slug=slug):
                stack = Stack.objects.get(slug=slug)
                pack = Pack.objects.get(name=pack_name) if pack_name else None
                self.assertTrue(stack.steps and stack.api["url"])
                files = {f.name for f in pack.files.all()} if pack else set()
                context = StepsContext(
                    members={m["key"] for m in stack.members},
                    secrets=set(stack.secrets),
                    files=files,
                    settings={s["name"] for s in stack.instance_settings},
                )
                steps = stack.steps + (pack.steps if pack else [])
                self.assertEqual(validate_steps(steps, context), [])
                self.assertTrue(pack is None or pack.steps)

    def test_the_account_token_is_kept_secret_and_not_in_the_log_text(self) -> None:
        """The token step keeps the value as a secret, and runs only until a token is kept."""
        for slug in ("prelude-collector", "prelude-maestro", "prelude-topology-engine"):
            steps = Stack.objects.get(slug=slug).steps
            token = next(s for s in steps if s.get("keep"))
            self.assertTrue(token["keep"][0]["secret"], slug)
            self.assertEqual(token["skip_if_kept"], "token", slug)

    def test_topology_engine_as_is_a_setting(self) -> None:
        """The AS of the BGP peers is the ``bgp_as`` setting (default 65000), not a number
        written in the step."""
        import json

        stack = Stack.objects.get(slug="prelude-topology-engine")
        self.assertEqual(
            stack.instance_settings,
            [{"name": "bgp_as", "label": "AS number of the BGP peers", "default": "65000"}],
        )
        text = json.dumps(stack.steps)
        self.assertIn("${setting:bgp_as}", text)
        self.assertNotIn('\\"user-peer-as\\": \\"65000', text)


class StackPacksBlockTests(TestCase):
    """The stack form lists no pack and the editor data."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a stack, two packs with files and steps."""
        from apps.catalog.tests.images.factories import make_image

        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        make_image(repository="nginx", tag="1.29-alpine")
        make_image(repository="postgres", tag="18-alpine")
        cls.stack = make_stack()
        cls.a = make_pack("Alpha", description="first", steps=[{"type": "wait", "container": "c"}])
        cls.b = make_pack("Beta")
        packs.put_file(cls.a, "m.json", b"{}")
        packs.put_file(cls.a, "mibs/X.my", b"x" * 2048)

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def page(self):
        """The stack page."""
        return self.client.get(reverse("stacks:detail", args=[self.stack.pk]))

    def test_editor_data_lists_packs_and_files(self) -> None:
        """The editor gets every pack with its files, sizes and content types, to offer them in
        lists."""
        data = packs.editor_packs()
        alpha = next(p for p in data if p["name"] == "Alpha")
        self.assertEqual(
            alpha["files"],
            [
                {"name": "m.json", "size": 2, "content_type": "application/json"},
                {"name": "mibs/X.my", "size": 2048, "content_type": "text/plain"},
            ],
        )
        page = self.page()
        self.assertContains(page, 'id="steps-packs"')
        self.assertContains(page, 'data-steps-packs="steps-packs"')
        self.assertNotContains(page, '"name": "Alpha"')
        self.assertNotContains(page, 'id="stack-packs"')

    def test_pack_page_gives_only_its_own_files(self) -> None:
        """On a pack page the lists offer the files of that pack only."""
        page = self.client.get(reverse("packs:detail", args=[self.a.pk]))
        self.assertContains(page, 'id="steps-packs"')
        self.assertContains(page, '"name": "mibs/X.my"')
        self.assertNotContains(page, '"name": "Beta"')
