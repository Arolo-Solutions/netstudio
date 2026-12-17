"""MCP tools that do what a REST endpoint already does, with the same access rules: the lab
settings, its ``.clab.yml``, its activity, the filters of the lab list."""

from apps.api.tests.fixtures import ApiFixture
from apps.labs.models import Lab
from apps.labs.tests.helpers import make_lab


class LabToolTests(ApiFixture):
    """``update_lab``, ``get_clab_yaml``, ``list_lab_operations`` and the ``list_labs`` filters."""

    def test_update_lab(self) -> None:
        """Write access changes the settings; a reader and a read token are refused."""
        result = self.mcp("carol").tool(
            "update_lab", lab_id=self.lab.pk, description="via MCP", tags=["a"]
        )
        self.assertFalse(result["isError"], result)
        self.lab.refresh_from_db()
        self.assertEqual((self.lab.description, self.lab.tags), ("via MCP", ["a"]))
        refused = self.mcp("bob").tool("update_lab", lab_id=self.lab.pk, name="x")
        self.assertEqual(refused["structuredContent"]["error"]["code"], "lab_read_only")
        read_token = self.mcp("reader").tool("update_lab", lab_id=self.lab.pk, name="x")
        self.assertEqual(read_token["structuredContent"]["error"]["code"], "read_only_token")

    def test_update_lab_errors(self) -> None:
        """No setting is a bad request; a refused name changes nothing, as PATCH."""
        empty = self.mcp().tool("update_lab", lab_id=self.lab.pk)
        self.assertEqual(empty["structuredContent"]["error"]["code"], "bad_request")
        bad = self.mcp().tool("update_lab", lab_id=self.lab.pk, name="Bad name", description="d")
        self.assertTrue(bad["isError"])
        self.lab.refresh_from_db()
        self.assertNotEqual(self.lab.description, "d")

    def test_get_clab_yaml(self) -> None:
        """A reader gets the file, as REST; a stranger does not see the lab."""
        result = self.mcp("bob").tool("get_clab_yaml", lab_id=self.lab.pk)
        self.assertFalse(result["isError"], result)
        rest = self.api("bob").get(self.lab_path("/clab.yml"))
        self.assertEqual(result["structuredContent"]["content"], rest.content.decode())
        self.assertEqual(result["structuredContent"]["name"], f"{self.lab.name}.clab.yml")
        missing = self.mcp("sam").tool("get_clab_yaml", lab_id=self.lab.pk)
        self.assertEqual(missing["structuredContent"]["error"]["code"], "not_found")

    def test_list_lab_operations(self) -> None:
        """The activity of the lab, paged as REST; a stranger gets not found."""
        self.start()
        result = self.mcp("bob").tool("list_lab_operations", lab_id=self.lab.pk, page_size=1)
        page = result["structuredContent"]
        rest = self.api("bob").get(self.lab_path("/operations"), page_size=1).json()
        self.assertEqual(page, rest)
        self.assertEqual(page["results"][0]["kind"], "lab_start")
        missing = self.mcp("sam").tool("list_lab_operations", lab_id=self.lab.pk)
        self.assertTrue(missing["isError"])

    def test_list_labs_filters(self) -> None:
        """host, owner and team narrow the list as the REST query does."""
        other = make_lab(self.carol, self.host, name="carol-lab")
        client = self.mcp("root")
        for args, rest in (
            ({"owner": self.carol.pk}, {"owner": self.carol.pk}),
            ({"host": self.host.pk}, {"host": self.host.pk}),
            ({"owner": self.user.pk, "host": self.host.pk}, {"owner": self.user.pk}),
        ):
            with self.subTest(args=args):
                mine = client.tool("list_labs", **args)["structuredContent"]
                expected = self.api("root").get("labs", **rest).json()
                self.assertEqual(
                    [row["id"] for row in mine["results"]],
                    [row["id"] for row in expected["results"]],
                )
        owned = client.tool("list_labs", owner=self.carol.pk)["structuredContent"]["results"]
        self.assertEqual([row["id"] for row in owned], [other.pk])
        wrong = client.tool("list_labs", team="x")
        self.assertEqual(wrong["structuredContent"]["error"]["code"], "bad_arguments")
        self.assertEqual(Lab.objects.count(), 2)


class ShareToolTests(ApiFixture):
    """``get_shares`` and ``set_shares``: as ``GET`` and ``PUT /labs/<id>/shares``."""

    def test_get_shares(self) -> None:
        """Any reader sees the shares, as REST; a stranger does not see the lab."""
        result = self.mcp("bob").tool("get_shares", lab_id=self.lab.pk)
        rest = self.api("bob").get(self.lab_path("/shares")).json()
        self.assertEqual(result["structuredContent"], rest)
        self.assertTrue(self.mcp("sam").tool("get_shares", lab_id=self.lab.pk)["isError"])

    def test_set_shares(self) -> None:
        """Admin access replaces them, all or nothing; a write share is refused."""
        shares = [{"target": f"user:{self.carol.pk}", "access": "admin"}]
        refused = self.mcp("carol").tool("set_shares", lab_id=self.lab.pk, shares=shares)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "lab_admin_only")
        self.assertEqual(self.lab.shares.count(), 3)
        result = self.mcp().tool(
            "set_shares", lab_id=self.lab.pk, everyone_access=None, shares=shares
        )
        self.assertFalse(result["isError"], result)
        self.assertEqual(
            list(self.lab.shares.values_list("user__username", "access")), [("carol", "admin")]
        )
        bad = self.mcp().tool(
            "set_shares", lab_id=self.lab.pk, shares=[{"target": "user:999999", "access": "read"}]
        )
        self.assertEqual(bad["structuredContent"]["error"]["code"], "invalid")
        self.assertEqual(self.lab.shares.count(), 1)


class HostAndMeToolTests(ApiFixture):
    """``get_host`` and ``get_me``: as ``GET /hosts/<id>`` and ``GET /me``."""

    def test_get_host(self) -> None:
        """A lab user gets the choice, an administrator the detail; a viewer is refused."""
        mine = self.mcp().tool("get_host", host_id=self.host.pk)["structuredContent"]
        self.assertEqual(mine, self.api().get(f"hosts/{self.host.pk}").json())
        full = self.mcp("root").tool("get_host", host_id=self.host.pk)["structuredContent"]
        self.assertEqual(full, self.api("root").get(f"hosts/{self.host.pk}").json())
        self.assertIn("description", full)
        self.assertNotIn("description", mine)
        self.assertTrue(self.mcp("vera").tool("get_host", host_id=self.host.pk)["isError"])
        missing = self.mcp().tool("get_host", host_id=999999)
        self.assertEqual(missing["structuredContent"]["error"]["code"], "not_found")

    def test_get_me(self) -> None:
        """The user, the role and the token, never its value; a read token may call it."""
        result = self.mcp("reader").tool("get_me")["structuredContent"]
        self.assertEqual(result, self.api("reader").get("me").json())
        self.assertEqual(result["user"]["username"], "alice")
        self.assertNotIn(self.reader_token, str(result))


class PaginationTests(ApiFixture):
    """The MCP list tools page as the REST lists: same keys, default, maximum, last page."""

    def test_same_page_as_rest(self) -> None:
        """list_labs answers what GET /labs answers, ``pages`` included."""
        make_lab(self.user, self.host, name="second-lab")
        for args in ({}, {"page": 2, "page_size": 1}, {"page": 10**6, "page_size": 1}):
            with self.subTest(args=args):
                mine = self.mcp().tool("list_labs", **args)["structuredContent"]
                self.assertEqual(mine, self.api().get("labs", **args).json())
        self.assertEqual(self.mcp().tool("list_labs")["structuredContent"]["page_size"], 50)

    def test_over_the_maximum_is_refused(self) -> None:
        """page_size over 200 is an error in both ways, never a silent clamp."""
        self.assertEqual(self.api().get("labs", page_size=201).status_code, 400)
        result = self.mcp().tool("list_labs", page_size=201)
        self.assertTrue(result["isError"])
        self.assertIn("page_size", result["structuredContent"]["error"]["message"])
