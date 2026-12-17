"""The Provisioning section of the instance panel and its actions."""

from django.test import TestCase
from django.urls import reverse

from apps.catalog.models import Stack
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, LabStack, Node
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import HTMX, make_host, make_lab, make_user
from apps.labs.tests.test_stacks import make_stack, stack_nodes, with_stack
from apps.labs.tests.topology_data import make_templates, node
from apps.operations.models import Operation
from apps.operations.services.provision import KEY_PASSWORD, ensure_account_password

STEPS = [{"type": "wait", "container": "${node:tool}"}]
SETTINGS = [{"name": "bgp_as", "label": "AS of the peers", "default": "65000"}]
API = {"url": "http://${ip:tool}:80", "auth": "", "insecure_tls": False}


class PanelTests(TestCase):
    """A running lab, router ``r1``, instance ``tool1`` with provisioning."""

    def setUp(self) -> None:
        """Templates, owner, a reader, a running lab, the instance with steps and addresses."""
        make_templates()
        self.owner = make_user("ana")
        self.reader = make_user("rita")
        self.host = make_host()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.ONLINE)
        self.lab = make_lab(self.owner, self.host, name="lab1")
        self.stack = make_stack()
        nodes = [node("new-2", "r1"), *stack_nodes(self.stack, "new-1", "tool1")]
        instances = [{"id": "new-1", "stack": self.stack.slug, "name": "tool1"}]
        save_topology(self.lab, with_stack(nodes, instances), self.owner, None)
        self.instance = LabStack.objects.get(lab=self.lab)
        Stack.objects.filter(pk=self.stack.pk).update(steps=STEPS, api=API)
        for number, member in enumerate(Node.objects.filter(lab=self.lab).order_by("name"), 10):
            Node.objects.filter(pk=member.pk).update(mgmt_ipv4=f"172.20.3.{number}")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        LabShare.objects.create(lab=self.lab, user=self.reader, access=LabShare.Access.READ)
        self.password = ensure_account_password(self.instance)[KEY_PASSWORD]
        self.client.force_login(self.owner)
        self.panel_url = reverse("labs:map-panel", args=[self.lab.pk])
        self.group = f"stack-{self.instance.pk}"

    def panel(self):
        """Fetch the instance panel."""
        return self.client.get(self.panel_url, {"group": self.group}, **HTMX)

    def test_section_for_a_writer(self) -> None:
        """The button; no NetStudio account in the panel."""
        response = self.panel()
        self.assertContains(response, 'id="stack-provisioning"')
        self.assertNotContains(response, self.password)
        self.assertNotContains(response, "<dt>NetStudio</dt>", html=False)
        self.assertContains(response, 'data-action="map-provision"')
        self.assertContains(response, "Not provisioned yet")

    def test_reader_sees_no_password_and_no_button(self) -> None:
        """A user without write access sees the section, not the account password."""
        self.client.force_login(self.reader)
        response = self.panel()
        self.assertContains(response, 'id="stack-provisioning"')
        self.assertNotContains(response, self.password)
        self.assertNotContains(response, 'data-action="map-provision"')
        self.assertNotContains(response, "data-stack-more")

    def test_no_section_without_steps(self) -> None:
        """A stack with no provisioning shows nothing."""
        Stack.objects.filter(pk=self.stack.pk).update(steps=[])
        self.assertNotContains(self.panel(), 'id="stack-provisioning"')

    def test_provision_queues_the_operation(self) -> None:
        """The button posts: an operation tool_provision, the toast, no secret in the page."""
        url = reverse("labs:provision", args=[self.lab.pk])
        response = self.client.post(url, {"instance": self.instance.pk}, **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).count(), 1)
        self.assertIn("Provisioning of tool1 requested", response["HX-Trigger"])
        again = self.panel()
        self.assertContains(again, "Last run")
        self.assertContains(again, "disabled")  # the button waits for the operation

    def test_forget_kept_values_without_a_reset(self) -> None:
        """A wrong token can be forgotten from the panel: the account password stays, the
        provisioned mark goes, the next Provision fetches the token again."""
        from apps.operations.services.provision import KEY_DONE

        state = self.instance.get_provision_state()
        state.update({"token": "LOG LINE\nTOKEN", KEY_DONE: "2026-11-09T10:00:00"})
        self.instance.set_provision_state(state)
        self.instance.save(update_fields=["provision_state_encrypted"])
        self.assertContains(self.panel(), 'data-action="map-forget"')
        url = reverse("labs:provision-forget", args=[self.lab.pk])
        response = self.client.post(url, {"instance": self.instance.pk}, **HTMX)
        self.assertIn("token forgotten", response["HX-Trigger"])
        self.assertNotIn("TOKEN", response["HX-Trigger"])
        self.instance.refresh_from_db()
        kept = self.instance.get_provision_state()
        self.assertNotIn("token", kept)
        self.assertEqual(kept[KEY_PASSWORD], self.password)
        self.assertNotIn(KEY_DONE, kept, "provisioned again by the next run")
        self.assertNotContains(self.panel(), 'data-action="map-forget"')
        self.instance.set_provision_state(kept | {"token": "t"})
        self.instance.save(update_fields=["provision_state_encrypted"])
        self.client.force_login(self.reader)
        self.client.post(url, {"instance": self.instance.pk}, **HTMX)
        self.instance.refresh_from_db()
        self.assertIn("token", self.instance.get_provision_state(), "a reader forgets nothing")

    def test_forget_refused_while_an_operation_runs(self) -> None:
        """Its result would write the values back: refused with the reason."""
        state = self.instance.get_provision_state() | {"token": "t"}
        self.instance.set_provision_state(state)
        self.instance.save(update_fields=["provision_state_encrypted"])
        self.client.post(
            reverse("labs:provision", args=[self.lab.pk]), {"instance": self.instance.pk}, **HTMX
        )
        url = reverse("labs:provision-forget", args=[self.lab.pk])
        response = self.client.post(url, {"instance": self.instance.pk}, **HTMX)
        self.assertIn("in progress", response["HX-Trigger"])
        self.instance.refresh_from_db()
        self.assertIn("token", self.instance.get_provision_state())

    def test_provision_refused_says_why(self) -> None:
        """A stopped lab: an error toast, no operation."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        url = reverse("labs:provision", args=[self.lab.pk])
        response = self.client.post(url, {"instance": self.instance.pk}, **HTMX)
        self.assertIn("start it first", response["HX-Trigger"])
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exists())

    def test_reader_cannot_act(self) -> None:
        """Provision needs write access."""
        self.client.force_login(self.reader)
        response = self.client.post(
            reverse("labs:provision", args=[self.lab.pk]), {"instance": self.instance.pk}
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exists())

    def test_unknown_instance_is_404(self) -> None:
        """An instance of another lab or none is not found."""
        url = reverse("labs:provision", args=[self.lab.pk])
        self.assertEqual(self.client.post(url, {"instance": 99999}).status_code, 404)
        self.assertEqual(self.client.post(url, {}).status_code, 404)

    def test_no_router_choice(self) -> None:
        """The panel lists no router to tick: every router is provisioned."""
        self.assertNotContains(self.panel(), "data-provision-routers")


class ResetPanelTests(PanelTests):
    """The Back to the start state button, its dialog and its action."""

    def test_button_and_dialog(self) -> None:
        """The panel offers it; the dialog says what is deleted and what restarts."""
        self.assertContains(self.panel(), 'data-action="map-reset"')
        url = reverse("labs:provision-reset", args=[self.lab.pk])
        dialog = self.client.get(url, {"instance": self.instance.pk}, **HTMX)
        self.assertContains(dialog, "tool1 · Tool")
        self.assertContains(dialog, "Only the members of tool1 restart")
        self.assertContains(dialog, "keeps running")

    def test_dialog_for_a_stopped_lab(self) -> None:
        """A stopped lab has nothing to recreate: the dialog says so."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        url = reverse("labs:provision-reset", args=[self.lab.pk])
        dialog = self.client.get(url, {"instance": self.instance.pk}, **HTMX)
        self.assertContains(dialog, "is stopped")

    def test_reader_cannot_reset(self) -> None:
        """Write access is needed, for the dialog and the action."""
        self.client.force_login(self.reader)
        url = reverse("labs:provision-reset", args=[self.lab.pk])
        self.assertEqual(self.client.post(url, {"instance": self.instance.pk}).status_code, 403)
        self.assertEqual(
            self.client.get(url, {"instance": self.instance.pk}, **HTMX).status_code, 403
        )

    def test_post_queues_the_reset(self) -> None:
        """The post queues the stack_reset operation; the toast says the tool is recreated."""
        from django.utils import timezone

        from apps.labs.models import NodeVolume

        NodeVolume.objects.filter(node__stack=self.instance).update(
            created_on_host_at=timezone.now()
        )
        url = reverse("labs:provision-reset", args=[self.lab.pk])
        response = self.client.post(url, {"instance": self.instance.pk}, **HTMX)
        self.assertIn("is being recreated", response["HX-Trigger"])
        self.assertTrue(Operation.objects.filter(kind=Operation.Kind.STACK_RESET).exists())
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.LAB_REDEPLOY).exists())

    def test_refused_while_busy(self) -> None:
        """An operation in progress: the button is disabled and the post says why."""
        from apps.operations.services.provision import provision

        provision(self.instance, self.owner)
        self.assertContains(self.panel(), "Back to the start state…")
        self.assertNotContains(self.panel(), 'data-action="map-reset"')
        url = reverse("labs:provision-reset", args=[self.lab.pk])
        response = self.client.post(url, {"instance": self.instance.pk}, **HTMX)
        self.assertIn("in progress", response["HX-Trigger"])


class SettingsPanelTests(PanelTests):
    """The Settings form of the Provisioning section."""

    def setUp(self) -> None:
        """The stack declares a setting."""
        super().setUp()
        Stack.objects.filter(pk=self.stack.pk).update(instance_settings=SETTINGS)

    def url(self) -> str:
        """The URL of the settings action."""
        return reverse("labs:provision-settings", args=[self.lab.pk])

    def test_form_in_the_panel(self) -> None:
        """The setting shows with its label, its default as placeholder and a save button."""
        page = self.panel()
        self.assertContains(page, "data-provision-settings")
        self.assertContains(page, "AS of the peers")
        self.assertContains(page, 'name="setting_bgp_as"')
        self.assertContains(page, 'placeholder="65000"')

    def test_no_form_without_settings(self) -> None:
        """A stack that declares none shows no Settings form."""
        Stack.objects.filter(pk=self.stack.pk).update(instance_settings=[])
        self.assertNotContains(self.panel(), "data-provision-settings")

    def test_save_and_show_back(self) -> None:
        """A saved value is kept and shown in the field."""
        response = self.client.post(
            self.url(), {"instance": self.instance.pk, "setting_bgp_as": "64512"}, **HTMX
        )
        self.assertIn("Settings of tool1 saved", response["HX-Trigger"])
        self.assertEqual(
            LabStack.objects.get(pk=self.instance.pk).provision_settings, {"bgp_as": "64512"}
        )
        self.assertContains(self.panel(), 'value="64512"')

    def test_unsafe_value_is_refused(self) -> None:
        """A value outside the safe alphabet: an error toast, nothing saved."""
        response = self.client.post(
            self.url(), {"instance": self.instance.pk, "setting_bgp_as": 'x"y'}, **HTMX
        )
        self.assertIn("AS of the peers", response["HX-Trigger"])
        self.assertEqual(LabStack.objects.get(pk=self.instance.pk).provision_settings, {})

    def test_reader_sees_the_values_but_cannot_save(self) -> None:
        """A reader gets disabled fields and a 403 on the action."""
        self.client.force_login(self.reader)
        self.assertContains(self.panel(), "disabled")
        response = self.client.post(self.url(), {"instance": self.instance.pk})
        self.assertEqual(response.status_code, 403)


class NeedsPanelTests(PanelTests):
    """The panel of an application that reads the values of a tool."""

    def setUp(self) -> None:
        """A second instance whose steps read a value of tool1."""
        super().setUp()
        from apps.catalog.tests.test_stacks import make_stack as make_catalog_stack

        definition = (
            "web: app\nmembers:\n  app:\n    template: linux\n    image: nginx:1.29-alpine\n"
            '    forwards: ["8000/tcp HTTP"]\n'
        )
        app_stack = make_catalog_stack("App", definition)
        steps = [{"type": "http", "path": "/x", "body": "${peer:tool1:atlantic_token}"}]
        Stack.objects.filter(pk=app_stack.pk).update(steps=steps, api={"url": "http://10.0.0.5:80"})
        self.app = LabStack(lab=self.lab, stack=app_stack, name="app1")
        self.app.take_snapshot(app_stack)
        self.app.save()

    def app_panel(self):
        """Fetch the panel of app1."""
        return self.client.get(self.panel_url, {"group": f"stack-{self.app.pk}"}, **HTMX)

    def test_says_it_is_provisioned_after_the_tools(self) -> None:
        """The note names the tool and its state; Provision is disabled with the reason."""
        page = self.app_panel()
        self.assertContains(page, 'id="provision-needs"')
        self.assertContains(page, "Provisioned after the tools it reads")
        self.assertContains(page, "not provisioned yet")
        self.assertContains(page, "Provision tool1 first")
        self.assertNotContains(page, 'data-action="map-provision"')

    def test_ready_when_the_tool_is_provisioned(self) -> None:
        """Once the tool kept its values, the note says so and Provision is available."""
        from apps.operations.services.provision import KEY_DONE

        self.instance.set_provision_state(
            {KEY_PASSWORD: "p" * 24, KEY_DONE: "x", "atlantic_token": "T" * 20}
        )
        self.instance.save()
        page = self.app_panel()
        self.assertNotContains(page, 'id="provision-needs"')
        self.assertContains(page, 'id="provision-after"')
        self.assertContains(page, 'data-action="map-provision"')

    def test_a_tool_shows_no_note(self) -> None:
        """tool1 reads nothing: no note."""
        self.assertNotContains(self.panel(), 'id="provision-needs"')


class ProvisionedPanelTests(PanelTests):
    """The Provisioned list in the instance panel and in the Packs tab."""

    def finish(self, failed: bool = False) -> None:
        """Run a provisioning to its end; ``failed``: its router step answers 400."""
        from apps.operations.services import finish_job
        from apps.operations.services.jobs import claim_job
        from apps.operations.services.provision import provision

        operation = provision(self.instance, self.owner)
        job = operation.jobs.get()
        claim_job(job.host, job.pk)
        result = {
            "steps": [
                {"index": "1", "name": "Create the account", "status": "ok"},
                {"index": "2.1", "name": "Device", "status": "ok", "item": "r1", "detail": "201"},
            ],
            "captured": {"token": "TOPSECRET-TOKEN-9999"},
        }
        if failed:
            result["steps"][1].update(status="failed", detail="POST /api/devices answered 400")
        finish_job(job.host, job.pk, "failed" if failed else "succeeded", result)

    def test_panel_lists_what_was_done_without_values(self) -> None:
        """Steps, the router, the names kept; never the token."""
        self.finish()
        page = self.panel()
        self.assertContains(page, "data-provisioned-steps")
        self.assertContains(page, "Create the account")
        self.assertContains(page, "Device")
        # The routers of a step fold into a count; each one is in its tooltip.
        self.assertContains(page, 'title="r1 ✓">1/1<')
        self.assertContains(page, "Kept (values never shown)")
        self.assertContains(page, "2/2 steps")
        self.assertNotContains(page, "TOPSECRET-TOKEN-9999")

    def packs_tab(self):
        """The Packs tab of the lab."""
        return self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=packs")

    def test_packs_tab_shows_it_per_instance(self) -> None:
        """The head of the card says how the last run went; its steps are under the cards,
        folded while nothing failed."""
        before = self.packs_tab()
        self.assertContains(before, "</span>Not yet</span>")
        self.assertContains(before, "Not provisioned yet")
        self.assertContains(before, 'data-action="packs-provision"')
        self.finish()
        after = self.packs_tab()
        self.assertContains(after, "lpm-prov--ok")
        self.assertContains(after, "Create the account")
        self.assertContains(after, '<span class="lpm-n">2.1</span>')
        self.assertContains(after, f'id="pack-steps-{self.instance.pk}" data-provisioned hidden')
        self.assertNotContains(after, "TOPSECRET-TOKEN-9999")

    def test_packs_tab_shows_a_failure_open(self) -> None:
        """A failed run: the step and its error in view, its steps open, Retry."""
        self.finish(failed=True)
        page = self.packs_tab()
        self.assertContains(page, "Failed at step 2.1")
        self.assertContains(page, "Step 2.1 failed: Device (r1)")
        self.assertContains(page, "POST /api/devices answered 400")
        self.assertContains(page, f'id="pack-steps-{self.instance.pk}" data-provisioned>')
        self.assertContains(page, "Retry")
