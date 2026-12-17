"""The login of a node, changed from the Nodes tab in any lab state."""

from django.urls import reverse

from apps.labs.models import Lab, Node
from apps.labs.services.node_login import LoginRefused, set_node_login
from apps.labs.tests.helpers import make_app_template, make_node, make_user
from apps.operations.models import Job, Operation
from apps.operations.services import extract_configs
from apps.operations.tests.test_labs import LabTestCase


class NodeLoginServiceTests(LabTestCase):
    """``set_node_login``: any lab state, checks, version, activity, extraction payload."""

    def setUp(self) -> None:
        """A running lab."""
        super().setUp()
        self.run_start()
        self.node = self.lab.nodes.get(name="spine1")

    def test_running_lab(self) -> None:
        """Saved on a running lab; version bumped; logged without the password."""
        version = self.lab.topology_version
        change = set_node_login(self.node, " admin ", "N3w!pass", self.user)
        self.assertTrue(change.changed)
        self.node.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertEqual(
            (self.node.credentials_username, self.node.credentials_password), ("admin", "N3w!pass")
        )
        self.assertEqual(self.lab.topology_version, version + 1)
        operation = self.lab.operations.filter(kind=Operation.Kind.TOPOLOGY_SAVE).latest("pk")
        self.assertEqual(operation.summary, "Login of spine1 changed: admin.")
        self.assertNotIn("N3w!pass", operation.log)

    def test_same_login(self) -> None:
        """The same login again writes nothing."""
        set_node_login(self.node, "admin", "x", self.user)
        version = Lab.objects.get(pk=self.lab.pk).topology_version
        self.assertFalse(set_node_login(self.node, "admin", "x", self.user).changed)
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).topology_version, version)

    def test_back_to_template(self) -> None:
        """An empty username goes back to the template login."""
        set_node_login(self.node, "admin", "x", self.user)
        set_node_login(self.node, "", "", self.user)
        self.node.refresh_from_db()
        self.assertEqual((self.node.credentials_username, self.node.credentials_password), ("", ""))
        self.assertEqual(self.node.login_hint, self.node.template.login_hint)

    def test_refused(self) -> None:
        """Password without username, too long, an app."""
        for username, password, field in (
            ("", "x", "username"),
            ("a" * 101, "", "username"),
            ("admin", "p" * 201, "password"),
        ):
            with self.assertRaises(LoginRefused) as caught:
                set_node_login(self.node, username, password, self.user)
            self.assertEqual(caught.exception.field, field)
        app = make_node(self.lab, make_app_template(), name="web1")
        with self.assertRaises(LoginRefused):
            set_node_login(app, "root", "x", self.user)

    def test_extraction_uses_it(self) -> None:
        """``config.save`` carries the login changed while the lab runs."""
        node = set_node_login(self.node, "admin", "N3w!pass", self.user).node
        save = extract_configs(self.lab, self.user, node=node).jobs.get()
        self.assertEqual(save.type, Job.Type.CONFIG_SAVE)
        self.assertEqual(
            save.payload["credentials"]["spine1"], {"username": "admin", "password": "N3w!pass"}
        )


class NodeLoginViewTests(LabTestCase):
    """The dialog of the Nodes tab (write access)."""

    def setUp(self) -> None:
        """A running lab, signed in as its owner."""
        super().setUp()
        self.run_start()
        self.node = self.lab.nodes.get(name="spine1")
        self.url = reverse("labs:node-login", args=[self.lab.pk, self.node.pk])
        self.client.force_login(self.user)

    def test_button_on_nodes_tab(self) -> None:
        """The Login cell offers the change on a running lab."""
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertContains(response, self.url)

    def test_dialog(self) -> None:
        """HTMX gets the dialog; a plain GET goes to the Nodes tab."""
        response = self.client.get(self.url, headers={"HX-Request": "true"})
        self.assertContains(response, "Login of spine1")
        self.assertContains(response, "configuration extraction")
        response = self.client.get(self.url)
        self.assertRedirects(
            response,
            reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes",
            fetch_redirect_response=False,
        )

    def test_save(self) -> None:
        """A valid login is saved and the Nodes tab reloads."""
        response = self.client.post(
            self.url, {"username": "admin", "password": "N3w"}, headers={"HX-Request": "true"}
        )
        self.assertEqual(response.status_code, 204)
        self.assertIn("tab=nodes", response.headers["HX-Redirect"])
        self.node.refresh_from_db()
        self.assertEqual(self.node.credentials_username, "admin")

    def test_invalid(self) -> None:
        """A password without username comes back as the dialog, 422."""
        response = self.client.post(
            self.url, {"username": "", "password": "x"}, headers={"HX-Request": "true"}
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Enter the username of the password.", status_code=422)

    def test_access(self) -> None:
        """Another user gets a 404; an app has no login."""
        self.client.force_login(make_user("bob"))
        self.assertEqual(self.client.post(self.url, {"username": "a"}).status_code, 404)
        self.client.force_login(self.user)
        app = make_node(self.lab, make_app_template(), name="web1")
        url = reverse("labs:node-login", args=[self.lab.pk, app.pk])
        self.assertEqual(self.client.post(url, {"username": "a"}).status_code, 404)
        self.assertFalse(Node.objects.filter(credentials_username="a").exists())
