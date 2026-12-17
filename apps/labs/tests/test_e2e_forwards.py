"""Fake host scenario of the port forward rules.

On a running lab, a rule added from the Access tab creates no job and shows as pending; the
next start after a stop with Destroy deploys it (``ports:`` of the ``lab.deploy`` payload) and
marks it deployed. Same fake host as the lifecycle scenario
(``tests/fakedaemon/lab-lifecycle.yaml``). Tagged ``e2e``: ``make e2e-fake``.
"""

from django.test import override_settings, tag

from apps.labs.models import Lab, PortForward
from apps.operations.models import Job, Operation
from apps.operations.services import start_lab, stop_lab
from apps.operations.tests import test_e2e_labs


@tag("e2e")
class ForwardRulesTests(test_e2e_labs.LabLifecycleTests):
    """A rule added while the lab runs waits for the next deployment."""

    #: The lifecycle scenario itself runs in its own class (module imported, not the class, so
    #: the test loader does not collect it here).
    test_lifecycle = None

    @override_settings(NETSTUDIO_PUBLIC_URL="http://127.0.0.1")
    def test_rule_added_on_running_lab(self) -> None:
        """Pending and no job while running; deployed by the next start."""
        lab = self.finish(start_lab(self.lab, self.user))
        self.assertIn(lab.state, Lab.DEPLOYED_STATES)
        spine = lab.nodes.get(name="spine1")
        jobs = Job.objects.count()

        self.client.force_login(self.user)
        url = f"/labs/{lab.pk}/forwards/add"
        data = {"node": spine.pk, "protocol": "tcp", "node_port": "22", "description": "SSH"}
        response = self.client.post(url, data, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 204)

        rule = lab.port_forwards.get()
        self.assertEqual((rule.status, rule.host_port), (PortForward.Status.PENDING_ADD, 20000))
        self.assertEqual(Job.objects.count(), jobs)
        self.assertFalse(Operation.objects.filter(status__in=Operation.ACTIVE_STATUSES).exists())
        page = self.client.get(f"/labs/{lab.pk}/?tab=access").content.decode()
        self.assertIn("Pending", page)
        self.assertIn("1 port forward change not applied", page)

        # Stop with Destroy, then start: the rule is in the deployed file and is deployed.
        lab = self.finish(stop_lab(lab, self.user))
        lab = self.finish(start_lab(lab, self.user))
        deploy = Job.objects.filter(type="lab.deploy").latest("created_at")
        self.assertIn("- 20000:22/tcp", deploy.payload["yaml"])
        rule.refresh_from_db()
        self.assertEqual(rule.status, PortForward.Status.DEPLOYED)
        self.assertEqual(lab.pending_forward_changes, 0)
