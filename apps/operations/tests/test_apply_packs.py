"""Apply the packs: the packs of a running lab applied without a restart.

The first start applies the packs by itself. On a running lab, **Apply the packs** runs the whole
Provision of each instance a pack of the lab reaches, one after the other, whatever the
outcome of each; the tools another instance reads go first.
"""

from django.urls import reverse

from apps.labs.models import Lab, LabPack, LabStack
from apps.operations.models import Operation
from apps.operations.provision_results import end_provision
from apps.operations.services.provision import ProvisionRefused, apply_packs
from apps.operations.tests.test_provision import ProvisionTestCase, run


class ApplyPacksTests(ProvisionTestCase):
    """``tool1`` and ``tool2`` receive the pack Kit of the lab."""

    def setUp(self) -> None:
        super().setUp()
        self.second = LabStack(lab=self.lab, stack=self.stack, name="tool2")
        self.second.take_snapshot(self.stack)
        self.second.save()

    def names(self) -> list[str]:
        ops = Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).order_by("created_at")
        return [op.options["instance"] for op in ops]

    def finish(self, operation: Operation, status: str) -> None:
        run(operation, status, {"steps": [], "captured": {}}, "boom" if status == "failed" else "")
        end_provision(Operation.objects.get(pk=operation.pk))

    def test_each_instance_reached_is_provisioned_in_turn_whatever_the_outcome(self) -> None:
        first = apply_packs(self.lab, self.owner)
        self.assertEqual(first.options["apply"]["targets"], [self.instance.pk, self.second.pk])
        self.assertFalse(first.options["auto"])
        self.finish(first, "failed")
        self.assertEqual(self.names(), ["tool1", "tool2"], "tool2 follows although tool1 failed")
        second = Operation.objects.get(options__instance="tool2")
        self.assertEqual(second.user, self.owner)
        self.finish(second, "succeeded")
        self.assertEqual(self.names(), ["tool1", "tool2"], "the chain ends")

    def test_the_chain_stops_when_its_user_is_gone_or_lost_write_access(self) -> None:
        from apps.labs.tests.helpers import make_user

        first = apply_packs(self.lab, self.owner)
        Operation.objects.filter(pk=first.pk).update(user=None)
        self.finish(Operation.objects.get(pk=first.pk), "succeeded")
        self.assertEqual(self.names(), ["tool1"], "not run in nobody's name")
        Operation.objects.all().delete()
        stranger = make_user("sam")
        first = apply_packs(self.lab, self.owner)
        Operation.objects.filter(pk=first.pk).update(user=stranger)
        options = dict(first.options)
        options["apply"] = {**options["apply"], "user": stranger.pk}
        Operation.objects.filter(pk=first.pk).update(options=options)
        self.finish(Operation.objects.get(pk=first.pk), "succeeded")
        self.assertEqual(self.names(), ["tool1"], "a user without write access stops the chain")

    def test_a_cancelled_run_ends_the_chain(self) -> None:
        first = apply_packs(self.lab, self.owner)
        Operation.objects.filter(pk=first.pk).update(status=Operation.Status.CANCELLED)
        end_provision(Operation.objects.get(pk=first.pk))
        self.assertEqual(self.names(), ["tool1"])

    def test_an_already_provisioned_instance_is_provisioned_again(self) -> None:
        """The pack changed: the full Provision runs again, not only for new instances."""
        from apps.operations.services.provision import mark_done

        mark_done(self.instance, {})
        self.assertEqual(apply_packs(self.lab, self.owner).options["instance"], "tool1")

    def test_refused_with_the_reason(self) -> None:
        LabPack.objects.filter(lab=self.lab).delete()
        with self.assertRaisesMessage(ProvisionRefused, "No pack of lab1 reaches an instance"):
            apply_packs(self.lab, self.owner)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.lab.refresh_from_db()
        with self.assertRaisesMessage(ProvisionRefused, "start it first"):
            apply_packs(self.lab, self.owner)

    def test_the_packs_tab_offers_apply_now_on_a_running_lab(self) -> None:
        self.client.force_login(self.owner)
        tab = reverse("labs:detail", args=[self.lab.pk]) + "?tab=packs"
        self.assertContains(self.client.get(tab), 'data-action="packs-apply"')
        response = self.client.post(
            reverse("labs:packs", args=[self.lab.pk]), {"action": "apply"}, HTTP_HX_REQUEST="true"
        )
        self.assertIn(
            "Apply the packs: provisioning of tool1, tool2", response.headers["HX-Trigger"]
        )
        self.assertEqual(self.names(), ["tool1"])
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.assertNotContains(self.client.get(tab), 'data-action="packs-apply"')

    def test_rest_and_mcp(self) -> None:
        from apps.api.tests.helpers import ApiClient, McpClient, make_token

        api = ApiClient(make_token(self.owner, name="w"))
        answer = api.post(f"/api/v1/labs/{self.lab.pk}/packs/apply", {})
        self.assertEqual(answer.status_code, 202, answer.content)
        self.assertEqual(answer.json()["operation"]["kind"], "tool_provision")
        mcp = McpClient(make_token(self.owner, name="m"))
        busy = mcp.tool("lab_packs", lab_id=self.lab.pk, action="apply")
        self.assertTrue(busy["isError"], "one operation at a time")
