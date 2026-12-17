"""Teams and users in REST and MCP, on the services of the Teams and Users tabs: the same forms,
the same guards (one's own role and account, the SSO password), administrators only, and no
password in any answer."""

from apps.accounts.models import Team, User
from apps.accounts.roles import Role
from apps.accounts.services import get_role
from apps.api.mcp.tools import BY_NAME
from apps.api.models import ApiToken
from apps.api.tests.fixtures import ApiFixture
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.labs.models import LabShare
from apps.labs.tests.helpers import make_team

GOOD = "plover-quartz-41"
OTHER = "harbor-violet-73"


class AccountApiCase(ApiFixture):
    """The fixture and a read token of the administrator."""

    def setUp(self) -> None:
        """Add the read token of root."""
        super().setUp()
        self.root_reader = make_token(self.root, ApiToken.Scope.READ, name="root-read")

    def root_read(self) -> ApiClient:
        """The administrator's read token."""
        return ApiClient(self.root_reader)

    def root_read_mcp(self) -> McpClient:
        """The administrator's read token, on MCP."""
        return McpClient(self.root_reader)


class TeamApiTests(AccountApiCase):
    """``/teams`` and the team tools."""

    def test_create_list_get(self) -> None:
        """Members by id or username; the list is paged; the tool answers as REST."""
        body = {"name": "NOC", "description": "on call", "members": [self.bob.pk, "carol"]}
        created = self.api("root").post("teams", body)
        self.assertEqual(created.status_code, 201, created.content)
        data = created.json()
        self.assertEqual({m["username"] for m in data["members"]}, {"bob", "carol"})
        self.assertEqual(data["member_count"], 2)
        listed = self.api("root").get("teams", page_size=1).json()
        self.assertEqual((listed["count"], listed["pages"]), (1, 1))
        self.assertEqual(listed["results"][0]["name"], "NOC")
        rest = self.root_read().get(f"teams/{data['id']}").json()
        tool = self.root_read_mcp().tool("get_team", team_id=data["id"])
        self.assertEqual(tool["structuredContent"], rest)
        page = self.mcp("root").tool("list_teams")["structuredContent"]
        self.assertEqual(page, self.api("root").get("teams").json())

    def test_refused(self) -> None:
        """A lab user is refused, a read token cannot write; nothing is created."""
        refused = self.api().post("teams", {"name": "x"})
        self.assertEqual(refused.json()["error"]["code"], "admin_only")
        self.assertEqual(self.api().get("teams").status_code, 403)
        read = self.root_read().post("teams", {"name": "x"})
        self.assertEqual(read.json()["error"]["code"], "read_only_token")
        tool = self.root_read_mcp().tool("add_team", name="x")
        self.assertEqual(tool["structuredContent"]["error"]["code"], "read_only_token")
        lab_user = self.mcp().tool("list_teams")
        self.assertEqual(lab_user["structuredContent"]["error"]["code"], "admin_only")
        self.assertFalse(Team.objects.exists())

    def test_invalid(self) -> None:
        """The dialog's checks (422 per field); an unknown field is a 400."""
        make_team("NOC")
        taken = self.api("root").post("teams", {"name": " noc "})
        self.assertEqual(taken.status_code, 422)
        self.assertIn("name", taken.json()["error"]["details"]["fields"])
        nobody = self.api("root").post("teams", {"name": "Ops", "members": ["nobody"]})
        self.assertIn("members", nobody.json()["error"]["details"]["fields"])
        unknown = self.api("root").post("teams", {"name": "Ops", "owner": 1})
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(Team.objects.count(), 1)

    def test_update_keeps_what_is_left_out(self) -> None:
        """PATCH changes the fields given; members given is the exact list (set_team too)."""
        team = make_team("NOC", self.bob, self.carol)
        team.description = "on call"
        team.save()
        renamed = self.api("root").patch(f"teams/{team.pk}", {"name": "NOC 2"})
        self.assertEqual(renamed.status_code, 200, renamed.content)
        self.assertEqual(renamed.json()["description"], "on call")
        self.assertEqual(renamed.json()["member_count"], 2)
        result = self.mcp("root").tool("set_team", team_id=team.pk, members=["bob"])
        self.assertFalse(result["isError"], result)
        self.assertEqual([m["username"] for m in result["structuredContent"]["members"]], ["bob"])
        self.assertEqual(result["structuredContent"]["name"], "NOC 2")
        empty = self.api("root").patch(f"teams/{team.pk}", {})
        self.assertEqual(empty.status_code, 400)

    def test_delete(self) -> None:
        """A delete takes the lab shares of the team; the tool is announced destructive."""
        team = make_team("NOC", self.bob)
        LabShare.objects.create(lab=self.lab, team=team, access=LabShare.Access.READ)
        done = self.api("root").delete(f"teams/{team.pk}").json()
        self.assertEqual(done, {"deleted": "NOC", "members": 1, "lab_shares": 1})
        self.assertFalse(LabShare.objects.filter(team__isnull=False).exists())
        missing = self.mcp("root").tool("delete_team", team_id=team.pk)
        self.assertEqual(missing["structuredContent"]["error"]["code"], "not_found")
        annotations = BY_NAME["delete_team"].definition()["annotations"]
        self.assertTrue(annotations["destructiveHint"])


class UserApiTests(AccountApiCase):
    """``/users`` and the user tools."""

    def test_list_and_get_carry_no_password(self) -> None:
        """Role, state, SSO, teams; no password hash anywhere; the tool answers as REST."""
        make_team("NOC", self.bob)
        listed = self.root_read().get("users", page_size=200)
        self.assertEqual(listed.status_code, 200)
        rows = {row["username"]: row for row in listed.json()["results"]}
        self.assertEqual(rows["bob"]["role"], Role.LAB_USER)
        self.assertEqual(rows["vera"]["role"], Role.VIEWER)
        self.assertEqual(rows["bob"]["teams"][0]["name"], "NOC")
        self.assertFalse(rows["bob"]["sso"])
        rest = self.api("root").get(f"users/{self.bob.pk}")
        tool = self.mcp("root").tool("get_user", user_id=self.bob.pk)["structuredContent"]
        self.assertEqual(tool, rest.json())
        for text in (listed.content.decode(), rest.content.decode(), str(tool)):
            self.assertNotIn("pbkdf2", text)
            self.assertNotIn("password", text)

    def test_create(self) -> None:
        """A local account with its role and password; the password is never returned."""
        body = {"username": "nina", "email": "nina@example.com", "role": "viewer"}
        created = self.api("root").post("users", {**body, "password": GOOD})
        self.assertEqual(created.status_code, 201, created.content)
        self.assertNotIn(GOOD, created.content.decode())
        nina = User.objects.get(username="nina")
        self.assertTrue(nina.check_password(GOOD))
        self.assertEqual(get_role(nina), Role.VIEWER)
        tool = self.mcp("root").tool("add_user", username="omar", password=OTHER)
        self.assertFalse(tool["isError"], tool)
        self.assertEqual(tool["structuredContent"]["role"], Role.LAB_USER)
        self.assertNotIn(OTHER, str(tool))
        self.assertIn("Sensitive write", BY_NAME["add_user"].description)

    def test_create_refused_and_invalid(self) -> None:
        """A lab user and a read token are refused; a weak password and a taken email are
        refused per field; nothing is created."""
        body = {"username": "nina", "password": GOOD}
        self.assertEqual(self.api().post("users", body).json()["error"]["code"], "admin_only")
        read = self.root_read().post("users", body)
        self.assertEqual(read.json()["error"]["code"], "read_only_token")
        weak = self.api("root").post("users", {"username": "nina", "password": "12345678"})
        self.assertEqual(weak.status_code, 422)
        self.assertIn("password2", weak.json()["error"]["details"]["fields"])
        self.assertNotIn("12345678", weak.content.decode())
        self.bob.email = "bob@example.com"
        self.bob.save()
        taken = self.api("root").post("users", {**body, "email": "BOB@example.com"})
        self.assertIn("email", taken.json()["error"]["details"]["fields"])
        unknown = self.api("root").post("users", {**body, "is_superuser": True})
        self.assertEqual(unknown.status_code, 400)
        self.assertFalse(User.objects.filter(username="nina").exists())

    def test_set_role(self) -> None:
        """An administrator sets a role; nobody changes their own (409 refused), a lab user's
        token cannot raise its owner, a read token changes nothing."""
        done = self.api("root").put(f"users/{self.bob.pk}/role", {"role": "viewer"})
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(get_role(self.bob), Role.VIEWER)
        own = self.api("root").put(f"users/{self.root.pk}/role", {"role": "viewer"})
        self.assertEqual((own.status_code, own.json()["error"]["code"]), (409, "refused"))
        raise_self = self.mcp().tool("set_user_role", user_id=self.user.pk, role="administrator")
        self.assertEqual(raise_self["structuredContent"]["error"]["code"], "admin_only")
        read = self.root_read().put(f"users/{self.bob.pk}/role", {"role": "lab_user"})
        self.assertEqual(read.json()["error"]["code"], "read_only_token")
        bad = self.api("root").put(f"users/{self.bob.pk}/role", {"role": "owner"})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(get_role(self.user), Role.LAB_USER)
        self.assertEqual(get_role(self.bob), Role.VIEWER)

    def test_set_password(self) -> None:
        """A local account gets a new password; never for the token's own user nor an SSO
        account; a weak one is refused; the password is never returned."""
        done = self.api("root").put(f"users/{self.bob.pk}/password", {"password": GOOD})
        self.assertEqual(done.status_code, 200, done.content)
        self.assertNotIn(GOOD, done.content.decode())
        self.bob.refresh_from_db()
        self.assertTrue(self.bob.check_password(GOOD))
        own = self.mcp("root").tool("set_user_password", user_id=self.root.pk, password=OTHER)
        self.assertEqual(own["structuredContent"]["error"]["code"], "own_account")
        self.carol.oidc_sub = "sub-carol"
        self.carol.save()
        sso = self.api("root").put(f"users/{self.carol.pk}/password", {"password": OTHER})
        self.assertEqual((sso.status_code, sso.json()["error"]["code"]), (409, "refused"))
        weak = self.api("root").put(f"users/{self.bob.pk}/password", {"password": "bob"})
        self.assertEqual(weak.status_code, 422)
        read = self.root_read().put(f"users/{self.bob.pk}/password", {"password": OTHER})
        self.assertEqual(read.json()["error"]["code"], "read_only_token")
        self.root.refresh_from_db()
        self.assertFalse(self.root.check_password(OTHER))
        self.assertIn("Sensitive write", BY_NAME["set_user_password"].description)

    def test_deactivate_stops_the_tokens(self) -> None:
        """A deactivated account's token gets 401; reactivated, it works again. One's own
        account is refused (409)."""
        self.assertEqual(self.api("bob").get("me").status_code, 200)
        off = self.mcp("root").tool("deactivate_user", user_id=self.bob.pk)
        self.assertFalse(off["isError"], off)
        self.assertFalse(off["structuredContent"]["is_active"])
        self.assertEqual(self.api("bob").get("me").status_code, 401)
        on = self.api("root").put(f"users/{self.bob.pk}/active", {"active": True})
        self.assertTrue(on.json()["is_active"])
        self.assertEqual(self.api("bob").get("me").status_code, 200)
        own = self.api("root").put(f"users/{self.root.pk}/active", {"active": False})
        self.assertEqual((own.status_code, own.json()["error"]["code"]), (409, "refused"))
        flip = self.api("root").put(f"users/{self.bob.pk}/active", {})
        self.assertEqual(flip.status_code, 400)
        refused = self.mcp().tool("deactivate_user", user_id=self.bob.pk)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "admin_only")
        self.assertTrue(BY_NAME["deactivate_user"].definition()["annotations"]["destructiveHint"])
