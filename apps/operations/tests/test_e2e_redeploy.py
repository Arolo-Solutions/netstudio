"""Fake host scenario of Apply now.

A rule added on a running lab is pending; Apply now extracts the configurations, one node
fails (``tests/fakedaemon/lab-redeploy.yaml``), the redeploy waits for the user, who goes on
without it: the lab is destroyed and started again, and the rule is deployed. Tagged ``e2e``:
``make e2e-fake``.
"""

from pathlib import Path

from django.conf import settings
from django.test import override_settings, tag

from apps.labs.models import Lab, NodeConfig, PortForward
from apps.labs.services.forwards import NewForward, change_forwards
from apps.operations.models import Job, Operation
from apps.operations.services import go_on_without_configs, redeploy_lab, start_lab
from apps.operations.tests import test_e2e_labs

SCENARIO = Path(settings.BASE_DIR) / "tests" / "fakedaemon" / "lab-redeploy.yaml"


@tag("e2e")
class RedeployTests(test_e2e_labs.FakeHostTestCase):
    """Apply now with one extraction failure: the user goes on, the rules are deployed."""

    scenario = SCENARIO

    @override_settings(NETSTUDIO_PUBLIC_URL="http://127.0.0.1")
    def test_redeploy_with_extraction_failure(self) -> None:
        """Pending rule, extraction fails on leaf1, go on, rule deployed, lab running."""
        lab = self.finish(start_lab(self.lab, self.user))
        self.assertEqual(lab.state, Lab.State.RUNNING)
        spine = lab.nodes.get(name="spine1")
        rule = change_forwards(lab, [NewForward(spine, 22, description="SSH")]).added[0]
        self.assertEqual(rule.status, PortForward.Status.PENDING_ADD)

        operation = redeploy_lab(lab, self.user)

        def waiting() -> bool:
            operation.refresh_from_db()
            return operation.status == Operation.Status.WAITING_USER

        self.wait_for(waiting, "the redeploy waiting for the user")
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertEqual(operation.options["extract_failed"], {"leaf1": "container exited"})
        self.assertFalse(operation.jobs.filter(type=Job.Type.LAB_DESTROY).exists())
        saved = NodeConfig.objects.get(node=spine)
        self.assertEqual(saved.content, "set / system name host-name spine1\n")

        go_on_without_configs(self.lab, self.user)
        lab = self.finish(operation)
        self.assertEqual(lab.state, Lab.State.RUNNING)
        types = list(operation.jobs.order_by("sequence").values_list("type", flat=True))
        self.assertEqual(
            types,
            ["config.save", "lab.destroy", "images.ensure", "lab.deploy", "lab.inspect"],
        )
        deploy = operation.jobs.get(type=Job.Type.LAB_DEPLOY)
        self.assertIn("- 20000:22/tcp", deploy.payload["yaml"])
        rule.refresh_from_db()
        self.assertEqual(rule.status, PortForward.Status.DEPLOYED)
        self.assertEqual(lab.pending_forward_changes, 0)
        self.assertIn("alice goes on without the configurations of leaf1.", operation.log)
        self.assertIn("Port forwards applied: 1 added, 0 removed.", operation.log)
