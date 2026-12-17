"""Reads of a lab with a stack instance: one tool address on every
page, read-only users, the REST API, the daemon job, Git, the studio templates."""

import json

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.api.models import ApiToken
from apps.api.services.access import Caller
from apps.api.services.actions import topology as api_topology
from apps.catalog.models import Template
from apps.daemonapi.tests.helpers import get
from apps.hosts.tests.helpers import enroll
from apps.labs.models import LabShare, LabStack, Node, PortForward
from apps.labs.services.stacks import tool_address, tool_forward
from apps.labs.services.studio import palette_templates
from apps.labs.services.topology import lab_payload, save_topology
from apps.labs.tests.helpers import HTMX, make_host, make_lab, make_user
from apps.labs.tests.test_stacks import make_stack, stack_nodes, with_stack
from apps.labs.tests.topology_data import make_templates
from apps.operations.models import Job, Operation
from apps.operations.services.labs import _deploy_payload
from apps.operations.services.operations import add_jobs, create_operation


class ToolAddressTests(SimpleTestCase):
    """``tool_address``: a URL for HTTPS and HTTP, the rule's access string otherwise."""

    def test_forms(self) -> None:
        """HTTPS, HTTP and other descriptions, UDP."""
        rule = PortForward(node_port=4030, protocol="tcp", host_port=20001, description="HTTPS")
        self.assertEqual(tool_address(rule, "h1"), "https://h1:20001")
        rule.description = "web HTTP"
        self.assertEqual(tool_address(rule, "h1"), "http://h1:20001")
        rule.description, rule.node_port = "", 6379
        rule.node = Node(credentials_username="", template=Template(credentials_hint=""))
        self.assertEqual(tool_address(rule, "h1"), "h1:20001")
        rule.protocol, rule.description = "udp", "HTTPS"
        self.assertEqual(tool_address(rule, "h1"), "h1:20001")


class StackReadsTests(TestCase):
    """A lab with instance ``tool1``, an owner and a reader."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Templates, users, lab, instance."""
        make_templates()
        cls.owner = make_user("ana")
        cls.reader = make_user("rob")
        cls.host = make_host()
        cls.lab = make_lab(cls.owner, cls.host, name="lab1")
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)
        cls.stack = make_stack()
        nodes = stack_nodes(cls.stack, "new-1", "tool1")
        instances = [{"id": "new-1", "stack": cls.stack.slug, "name": "tool1"}]
        save_topology(cls.lab, with_stack(nodes, instances), cls.owner, None)
        cls.instance = LabStack.objects.get(lab=cls.lab)
        cls.secret = cls.instance.get_secrets()["db_password"]

    def test_same_tool_address_everywhere(self) -> None:
        """Map panel, Nodes tab, Access tab and the member's node panel print one URL."""
        forward = tool_forward(self.instance)
        url = f"https://{self.host.shown_address}:{forward.host_port}"
        self.client.force_login(self.owner)
        panel = reverse("labs:map-panel", args=[self.lab.pk])
        detail = reverse("labs:detail", args=[self.lab.pk])
        pages = {
            "group": self.client.get(panel, {"group": f"stack-{self.instance.pk}"}, **HTMX),
            "node": self.client.get(panel, {"device": f"node-{forward.node_id}"}, **HTMX),
            "nodes": self.client.get(detail, {"tab": "nodes"}, **HTMX),
            "access": self.client.get(detail, {"tab": "access"}, **HTMX),
        }
        for name, response in pages.items():
            with self.subTest(page=name):
                self.assertContains(response, url)

    def test_read_only_user(self) -> None:
        """A reader sees the members and the address, not the login nor the actions."""
        self.client.force_login(self.reader)
        panel = reverse("labs:map-panel", args=[self.lab.pk])
        response = self.client.get(panel, {"group": f"stack-{self.instance.pk}"}, **HTMX)
        self.assertContains(response, 'data-member="db"')
        self.assertNotContains(response, 'data-copy="pw"')
        self.assertNotContains(response, 'data-action="terminal"')
        self.assertNotContains(response, 'data-action="map-restart"')
        nodes = self.client.get(
            reverse("labs:detail", args=[self.lab.pk]), {"tab": "nodes"}, **HTMX
        )
        self.assertContains(nodes, 'data-stack="tool1"')
        self.assertNotContains(nodes, 'data-copy="pw"')

    def test_rest_api_reads_instances_without_secrets(self) -> None:
        """The topology read and the answer of a save have the instances, never a secret."""
        caller = Caller(self.owner, ApiToken(scope=ApiToken.Scope.WRITE))
        data = api_topology.get(caller, self.lab.pk)
        self.assertEqual(data["stacks"][0]["name"], "tool1")
        self.assertNotIn(self.secret, json.dumps(data))
        saved = api_topology.save(caller, self.lab.pk, lab_payload(self.lab))
        self.assertNotIn(self.secret, json.dumps(saved))

    def test_daemon_gets_the_opened_yaml(self) -> None:
        """The job row keeps the YAML sealed; the jobs endpoint gives the daemon the secret."""
        enroll(self.host)
        operation = create_operation(Operation.Kind.LAB_START, host=self.host, lab=self.lab)
        add_jobs(operation, [(Job.Type.LAB_DEPLOY, _deploy_payload(self.lab))])
        job = operation.jobs.get()
        self.assertNotIn(self.secret, json.dumps(job.payload))
        response = get(self.client, "jobs/next?wait=0", self.host)
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"DB_PASSWORD: {self.secret}", response.json()["payload"]["yaml"])

    def test_member_templates_in_the_studio(self) -> None:
        """A disabled template a stack member uses still reaches the studio (for the drop)."""
        Template.objects.filter(slug="linux").update(enabled=False)
        slugs = {template["slug"] for template in palette_templates(self.lab)}
        self.assertIn("linux", slugs)
