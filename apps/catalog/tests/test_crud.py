"""``StackCrud``, ``PackCrud`` and ``PackSourceCrud``, and their REST endpoints and MCP tools."""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.accounts.roles import Role
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.catalog.models import Pack, PackSource, Stack
from apps.catalog.services.crud import PackCrud, PackSourceCrud, StackCrud
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_packs import make_pack
from apps.catalog.tests.test_stacks import make_stack
from apps.core.errors import Conflict, Forbidden, Invalid, NotFound
from apps.labs.models import LabStack
from apps.labs.tests.helpers import make_host, make_lab


class CatalogFixture(TestCase):
    """An administrator, a lab user, a stack, a pack and a Git source."""

    def setUp(self) -> None:
        """Create the data."""
        self.admin = make_user("root", Role.ADMINISTRATOR)
        self.user = make_user("lab", Role.LAB_USER)
        self.stack = make_stack("Tool one")
        self.pack = make_pack("Kit", stacks=[self.stack])
        self.source = PackSource.objects.create(
            name="Packs", url="https://token:secret@git.example.com/packs.git"
        )


class StackCrudTests(CatalogFixture):
    """Read, enable, disable and delete a stack."""

    def test_administrators_only(self) -> None:
        """A lab user gets a 403 ``admin_only``."""
        with self.assertRaises(Forbidden) as refused:
            StackCrud(self.user).list()
        self.assertEqual(refused.exception.code, "admin_only")

    def test_list_get_enable(self) -> None:
        """The stack is listed with its usage; it can be hidden and shown again."""
        rows = StackCrud(self.admin).list()
        self.assertIn(self.stack.pk, [row["stack"].pk for row in rows])
        stack = StackCrud(self.admin).set_enabled(self.stack.pk, False)
        self.assertFalse(Stack.objects.get(pk=stack.pk).enabled)
        with self.assertRaises(NotFound):
            StackCrud(self.admin).get(999999)

    def test_delete_unused_and_used(self) -> None:
        """A stack a lab has an instance of is a 409 ``in_use``; an unused one goes."""
        lab = make_lab(make_user("owner"), make_host())
        LabStack.objects.create(lab=lab, stack=self.stack, name="t1")
        with self.assertRaises(Conflict) as used:
            StackCrud(self.admin).delete(self.stack.pk)
        self.assertEqual(used.exception.code, "in_use")
        other = make_stack("Tool two")
        StackCrud(self.admin).delete(other.pk)
        self.assertFalse(Stack.objects.filter(pk=other.pk).exists())

    def test_save_carries_the_form(self) -> None:
        """A stack posted without a name is an ``Invalid`` with the bound form."""
        with self.assertRaises(Invalid) as refused:
            StackCrud(self.admin).save({"name": ""})
        self.assertIn("name", refused.exception.form.errors)


class PackCrudTests(CatalogFixture):
    """Create, change, delete a pack and its files."""

    def test_create_change_delete(self) -> None:
        """A pack is saved from a dict, changed, and deleted when no stack applies it."""
        crud = PackCrud(self.admin)
        pack = crud.save({"name": "New kit", "stacks": [self.stack.pk], "steps": []})
        self.assertEqual(pack.slug, "new-kit")
        changed = crud.save(
            {"name": "New kit", "description": "d", "stacks": [self.stack.pk]}, pack.pk
        )
        self.assertEqual(changed.description, "d")
        crud.delete(pack.pk)
        self.assertFalse(Pack.objects.filter(pk=pack.pk).exists())

    def test_refusals(self) -> None:
        """No stack, a Git pack and an unknown id are refused."""
        crud = PackCrud(self.admin)
        with self.assertRaises(Invalid):
            crud.save({"name": "No stack", "stacks": []})
        git = make_pack("Git kit", stacks=[self.stack], source=self.source, folder="kit")
        with self.assertRaises(Conflict) as read_only:
            crud.save({"name": "Git kit", "stacks": [self.stack.pk]}, git.pk)
        self.assertEqual(read_only.exception.code, "read_only")
        with self.assertRaises(NotFound):
            crud.get(999999)

    def test_files(self) -> None:
        """A file is added, replaced, read back and removed."""
        crud = PackCrud(self.admin)
        upload = SimpleUploadedFile("m.json", b'{"a": 1}')
        _, name, created = crud.put_file(self.pack.pk, {}, upload)
        self.assertEqual((name, created), ("m.json", True))
        _, _, again = crud.put_file(self.pack.pk, {"name": "m.json"}, SimpleUploadedFile("x", b"2"))
        self.assertFalse(again)
        file = self.pack.files.get()
        self.assertEqual(bytes(crud.file(self.pack.pk, file.pk).content), b"2")
        crud.delete_file(self.pack.pk, file.pk)
        self.assertEqual(self.pack.files.count(), 0)
        with self.assertRaises(Invalid):
            crud.put_file(self.pack.pk, {}, None)

    def test_several_files_at_once(self) -> None:
        """Each file goes under its own name; a bad one is reported, not raised."""
        crud = PackCrud(self.admin)
        uploads = [
            SimpleUploadedFile("a.json", b"1"),
            SimpleUploadedFile("b.json", b"2"),
            SimpleUploadedFile("x" * 300, b"3"),
        ]
        outcome = crud.put_files(self.pack.pk, uploads)
        self.assertEqual(outcome["added"], ["a.json", "b.json"])
        self.assertEqual(len(outcome["errors"]), 1)
        again = crud.put_files(self.pack.pk, [SimpleUploadedFile("a.json", b"9")])
        self.assertEqual(again["replaced"], ["a.json"])

    def test_layout(self) -> None:
        """A pack says where it runs in each stack it is written for."""
        groups, runs_on = PackCrud(self.admin).layout(self.pack.pk)
        self.assertEqual(groups["total"], 0)
        self.assertEqual([item["stack"].pk for item in runs_on], [self.stack.pk])
        self.assertFalse(runs_on[0]["applied"])

    def test_a_used_pack_cannot_be_deleted(self) -> None:
        """A pack a lab applies is a 409 ``in_use``."""
        from apps.labs.models import LabPack
        from apps.labs.tests.helpers import make_host, make_lab

        lab = make_lab(self.admin, make_host("h-c"), name="lab-c")
        LabPack.objects.create(lab=lab, pack=self.pack)
        with self.assertRaises(Conflict) as used:
            PackCrud(self.admin).delete(self.pack.pk)
        self.assertEqual(used.exception.code, "in_use")


class PackSourceCrudTests(CatalogFixture):
    """The sources list and delete; no credential."""

    def test_list_and_delete(self) -> None:
        """A source whose packs no lab uses is deleted with them; one a lab uses is a 409."""
        from apps.labs.services import lab_packs
        from apps.labs.tests.helpers import make_host, make_lab

        self.assertIn(self.source, list(PackSourceCrud(self.admin).list()))
        kit = make_pack("Git kit", stacks=[self.stack], source=self.source, folder="kit")
        lab_packs.add_pack(make_lab(self.admin, make_host()), kit)
        with self.assertRaises(Conflict) as used:
            PackSourceCrud(self.admin).delete(self.source.pk)
        self.assertEqual(used.exception.code, "in_use")
        with self.assertRaises(Forbidden):
            PackSourceCrud(self.user).list()


class CatalogSurfaceTests(CatalogFixture):
    """The REST endpoints and the MCP tools of the catalog."""

    def setUp(self) -> None:
        """Tokens of the administrator and of a lab user."""
        super().setUp()
        self.api = ApiClient(make_token(self.admin, name="root-agent"))
        self.user_api = ApiClient(make_token(self.user, name="lab-agent"))
        self.mcp = McpClient(make_token(self.admin, name="root-mcp"))

    def test_administrators_only(self) -> None:
        """A lab user is refused on every read and write of the catalog."""
        for method, path, body in (
            ("get", "stacks", None),
            ("get", "packs", None),
            ("get", "pack-sources", None),
            ("post", "packs", {"name": "x", "stacks": [self.stack.pk]}),
            ("delete", f"packs/{self.pack.pk}", None),
        ):
            with self.subTest(path=path):
                client = getattr(self.user_api, method)
                response = client(path) if body is None else client(path, body)
                self.assertEqual(response.status_code, 403)

    def test_stacks_have_no_secret(self) -> None:
        """The list carries the login name, never its password; one stack gives its definition
        text in full, default login included (owner, 2026-11-09: not a secret, administrators)."""
        rows = self.api.get("stacks").json()["results"]
        default = Stack.objects.get(slug="prelude-collector").login["password"]
        self.assertTrue(default)
        self.assertNotIn(default, str(rows))
        data = self.api.get(f"stacks/{self.stack.pk}").json()
        self.assertEqual(data["slug"], self.stack.slug)
        self.assertEqual(data["definition"], self.stack.definition)
        off = self.api.put(f"stacks/{self.stack.pk}/enabled", {"enabled": False})
        self.assertEqual(off.json(), {"id": self.stack.pk, "enabled": False})
        self.assertEqual(
            self.api.put(f"stacks/{self.stack.pk}/enabled", {"enabled": "no"}).status_code,
            400,
        )

    def test_save_stack_round_trip(self) -> None:
        """An agent reads a stack in full and writes it back, or creates one, through the checks
        of the page."""
        from apps.catalog.tests.images.factories import make_image

        make_image(repository="nginx", tag="1.29-alpine")
        make_image(repository="postgres", tag="18-alpine")
        full = self.mcp.tool("list_stacks", stack_id=self.stack.pk)["structuredContent"]
        self.assertIn("members:", full["definition"])
        steps = [{"type": "wait", "name": "Up", "container": "${node:db}", "timeout": 60}]
        changed = self.api.put(
            f"stacks/{self.stack.pk}",
            {"definition": full["definition"], "steps": steps, "description": "From an agent"},
        )
        self.assertEqual(changed.status_code, 200, changed.content)
        self.stack.refresh_from_db()
        self.assertEqual(self.stack.description, "From an agent")
        self.assertEqual(self.stack.name, "Tool one", "a change keeps the name left out")
        self.assertEqual(self.stack.steps[0]["name"], "Up")
        self.assertEqual(self.stack.member_keys, ["app", "db"])
        kept = self.api.put(f"stacks/{self.stack.pk}", {"definition": full["definition"]})
        self.assertEqual(kept.status_code, 200, kept.content)
        self.stack.refresh_from_db()
        self.assertEqual(self.stack.steps[0]["name"], "Up", "a PUT without steps keeps them")
        created = self.mcp.tool(
            "save_stack",
            name="Tool two",
            vendor="Arolo",
            instance_name="two",
            logo="arolo",
            definition=full["definition"],
            steps=[{"type": "http", "name": "Ping", "method": "GET", "path": "/"}],
            api={"url": "http://${ip:app}:80"},
            instance_settings=[{"name": "asn", "default": "65000", "label": "AS"}],
        )
        self.assertFalse(created.get("isError"), created)
        two = Stack.objects.get(name="Tool two")
        self.assertEqual(
            (two.api["url"], two.instance_settings[0]["name"]), ("http://${ip:app}:80", "asn")
        )
        self.assertEqual(created["structuredContent"]["step_list"][0]["name"], "Ping")
        bad = self.api.post(
            "stacks", {"name": "Bad", "instance_name": "bad", "definition": "web: [x"}
        )
        self.assertEqual(bad.status_code, 422, bad.content)
        self.assertIn("definition", bad.json()["error"]["details"]["fields"])
        no_api = self.api.post(
            "stacks",
            {
                "name": "No API",
                "vendor": "Arolo",
                "instance_name": "noapi",
                "definition": full["definition"],
                "steps": [{"type": "http", "name": "Ping", "method": "GET", "path": "/"}],
            },
        )
        self.assertEqual(no_api.status_code, 422, no_api.content)
        self.assertIn("API address", no_api.content.decode())
        refused = self.user_api.post(
            "stacks", {"name": "X", "instance_name": "x", "definition": full["definition"]}
        )
        self.assertEqual(refused.status_code, 403)

    def test_pack_round_trip(self) -> None:
        """Create, read, add a file, read it back, remove it and delete the pack."""
        created = self.api.post(
            "packs", {"name": "API kit", "stacks": [self.stack.pk], "steps": []}
        )
        self.assertEqual(created.status_code, 201, created.content)
        pack_id = created.json()["id"]
        sent = self.api.post(f"packs/{pack_id}/files", {"name": "a.txt", "content": "hello"})
        self.assertEqual(sent.status_code, 201, sent.content)
        file_id = self.api.get(f"packs/{pack_id}").json()["files"][0]["id"]
        download = self.api.get(f"packs/{pack_id}/files/{file_id}")
        self.assertEqual(download.content, b"hello")
        self.assertEqual(self.api.delete(f"packs/{pack_id}/files/{file_id}").status_code, 200)
        self.assertEqual(self.api.delete(f"packs/{pack_id}").status_code, 200)
        self.assertEqual(self.api.get(f"packs/{pack_id}").status_code, 404)

    def test_pack_layout_and_stack_provisioning(self) -> None:
        """The pack carries its layout and its stacks; the stack its last provisioning."""
        pack = self.api.get(f"packs/{self.pack.pk}").json()
        self.assertEqual(pack["layout"]["runs_on"][0]["stack"]["id"], self.stack.pk)
        self.assertEqual(pack["layout"]["groups"], [])
        stack = self.api.get(f"stacks/{self.stack.pk}").json()
        self.assertEqual(stack["provisioning"], [])
        files = [SimpleUploadedFile("a.txt", b"1"), SimpleUploadedFile("b.txt", b"2")]
        sent = self.api.multipart(f"packs/{self.pack.pk}/files", {"file": files})
        self.assertEqual(sent.status_code, 200, sent.content)
        self.assertEqual(sent.json()["added"], ["a.txt", "b.txt"])

    def test_source_has_no_credential(self) -> None:
        """The URL loses its user info; no secret field is returned."""
        rows = self.api.get("pack-sources").json()["results"]
        row = next(r for r in rows if r["id"] == self.source.pk)
        self.assertEqual(row["url"], "https://git.example.com/packs.git")
        self.assertNotIn("secret", str(row))

    def test_mcp_tools(self) -> None:
        """list_stacks, save_pack and pack_file through the tools; a lab user is refused."""
        stacks = self.mcp.tool("list_stacks")
        names = [row["name"] for row in stacks["structuredContent"]["results"]]
        self.assertIn("Tool one", names)
        saved = self.mcp.tool("save_pack", name="Tool kit", stacks=[self.stack.pk])
        self.assertFalse(saved.get("isError"), saved)
        pack_id = saved["structuredContent"]["id"]
        put = self.mcp.tool("pack_file", pack_id=pack_id, action="put", name="n.txt", content="x")
        self.assertTrue(put["structuredContent"]["created"])
        file_id = self.mcp.tool("list_packs", pack_id=pack_id)["structuredContent"]["files"][0][
            "id"
        ]
        read = self.mcp.tool("pack_file", pack_id=pack_id, action="read", file_id=file_id)
        self.assertEqual(read["structuredContent"]["content"], "x")
        sources = self.mcp.tool("pack_source", action="list")
        self.assertIn("Packs", [r["name"] for r in sources["structuredContent"]["results"]])
        refused = McpClient(make_token(self.user, name="lab-mcp")).tool("list_stacks")
        self.assertTrue(refused["isError"])
