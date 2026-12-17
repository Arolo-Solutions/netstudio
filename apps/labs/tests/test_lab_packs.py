"""The packs of a lab: chosen once for the lab, each instance receives the
section of its stack.

``LabPack`` holds the order and the pin; a stack dropped in a lab brings no pack; the Duplicate
copies them; a pack a lab applies cannot be deleted.
"""

from django.test import TestCase

from apps.catalog.models import Pack, PackSource, PackVersion
from apps.catalog.services import packs as catalog_packs
from apps.catalog.tests.test_packs import make_pack
from apps.labs.models import LabPack, LabStack
from apps.labs.services import lab_packs
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.test_stacks import make_stack

STEP = {"type": "wait", "container": "c", "name": "one"}


def add_instance(lab, stack, name: str) -> LabStack:
    """A stack instance of ``lab``, without the studio."""
    instance = LabStack(lab=lab, stack=stack, name=name)
    instance.take_snapshot(stack)
    instance.save()
    return instance


class LabPacksTests(TestCase):
    """Order, defaults, copy, deletion, sections."""

    def setUp(self) -> None:
        self.owner = make_user("ana")
        self.lab = make_lab(self.owner, make_host(), name="lab1")
        self.stack = make_stack()
        self.instance = add_instance(self.lab, self.stack, "tool1")
        self.first, self.second, self.third = (make_pack(n) for n in ("First", "Second", "Third"))

    def ids(self, lab=None) -> list[int]:
        return [pack.pk for pack in lab_packs.lab_packs(lab or self.lab)]

    def test_set_keeps_the_order_and_the_pins_of_the_packs_kept(self) -> None:
        lab_packs.set_packs(self.lab, [self.second.pk, self.first.pk, self.second.pk])
        self.assertEqual(self.ids(), [self.second.pk, self.first.pk])
        LabPack.objects.filter(lab=self.lab, pack=self.first).update(ref="v1", commit="a" * 40)
        lab_packs.set_packs(self.lab, [self.first.pk, self.third.pk])
        self.assertEqual(self.ids(), [self.first.pk, self.third.pk])
        self.assertEqual(lab_packs.pinned(self.lab, self.first), {"ref": "v1", "commit": "a" * 40})
        with self.assertRaisesMessage(lab_packs.PacksRefused, "No pack with the id 999999"):
            lab_packs.set_packs(self.lab, [999999])

    def test_move_up_and_down_stops_at_the_ends(self) -> None:
        lab_packs.set_packs(self.lab, [self.first.pk, self.second.pk, self.third.pk])
        lab_packs.move_pack(self.lab, self.third, -1)
        self.assertEqual(self.ids(), [self.first.pk, self.third.pk, self.second.pk])
        lab_packs.move_pack(self.lab, self.first, -1)
        self.assertEqual(self.ids(), [self.first.pk, self.third.pk, self.second.pk])
        lab_packs.move_pack(self.lab, self.first, 5)
        self.assertEqual(self.ids(), [self.third.pk, self.second.pk, self.first.pk])
        with self.assertRaises(lab_packs.PacksRefused):
            lab_packs.move_pack(self.lab, make_pack("Elsewhere"), 1)

    def test_duplicate_copies_order_and_pins(self) -> None:
        lab_packs.set_packs(self.lab, [self.second.pk, self.first.pk])
        LabPack.objects.filter(lab=self.lab, pack=self.first).update(ref="v1", commit="b" * 40)
        copy = make_lab(self.owner, make_host("lab-host-2"), name="lab2")
        LabPack.objects.create(lab=copy, pack=self.third)
        lab_packs.copy_packs(self.lab, copy)
        self.assertEqual(self.ids(copy), [self.second.pk, self.first.pk])
        self.assertEqual(lab_packs.pinned(copy, self.first), {"ref": "v1", "commit": "b" * 40})

    def test_a_pack_a_lab_applies_cannot_be_deleted(self) -> None:
        lab_packs.set_packs(self.lab, [self.first.pk])
        usage = catalog_packs.usage(self.first)
        self.assertEqual((usage.labs, usage.in_use, usage.text), (["lab1"], True, "1 lab"))
        with self.assertRaisesMessage(catalog_packs.PackInUse, "used by 1 lab"):
            catalog_packs.delete_pack(self.first)
        lab_packs.set_packs(self.lab, [])
        catalog_packs.delete_pack(self.first)
        self.assertFalse(Pack.objects.filter(pk=self.first.pk).exists())

    def test_an_instance_receives_only_the_section_of_its_stack(self) -> None:
        """A Git version with a section for another stack only does not reach the instance."""
        source = PackSource.objects.create(name="s", url="file:///x", auth=PackSource.Auth.NONE)
        demo = Pack.objects.create(name="Demo", source=source, folder="demo")
        PackVersion.objects.create(pack=demo, commit="c" * 40, sections={"other": [STEP]})
        lab_packs.set_packs(self.lab, [demo.pk])
        self.assertEqual(lab_packs.applied(self.instance), [])
        PackVersion.objects.filter(pack=demo).update(
            sections={"other": [STEP], self.stack.slug: []}
        )
        ((pack, version),) = lab_packs.applied(self.instance)
        self.assertEqual((pack, version.steps_for(self.stack)), (demo, []))
        (row,) = lab_packs.instance_rows(self.instance)
        self.assertEqual((row["label"], row["steps"]), (f"Demo @ {'c' * 10}", 0))


class LabPacksChecksTests(TestCase):
    """What a change of the packs checks, and what stays possible."""

    def setUp(self) -> None:
        self.owner = make_user("ana")
        self.lab = make_lab(self.owner, make_host(), name="lab1")
        self.stack = make_stack()
        self.instance = add_instance(self.lab, self.stack, "tool1")
        self.good = make_pack("Good")
        self.bad = make_pack("Bad", steps=[{"type": "wait", "container": "${node:ghost}"}])

    def test_a_problem_already_there_does_not_block_another_change(self) -> None:
        """A pack that fails its checks (added before them) does not keep the lab from adding
        or removing another one; adding a new failing pack is refused."""
        LabPack.objects.create(lab=self.lab, pack=self.bad)
        lab_packs.add_pack(self.lab, self.good)
        self.assertEqual(lab_packs.lab_packs(self.lab), [self.bad, self.good])
        lab_packs.remove_pack(self.lab, self.good)
        other = make_pack("Other", steps=[{"type": "wait", "container": "${node:nobody}"}])
        with self.assertRaisesMessage(lab_packs.PacksRefused, "tool1, pack Other"):
            lab_packs.add_pack(self.lab, other)

    def test_removing_a_pack_the_lab_does_not_apply_is_refused(self) -> None:
        with self.assertRaisesMessage(lab_packs.PacksRefused, "does not apply Good"):
            lab_packs.remove_pack(self.lab, self.good)

    def test_a_pack_for_another_stack_that_cannot_be_read_does_not_block(self) -> None:
        """A Git pack written for another stack, whose repository is gone, stays unpinned; one
        written for this stack refuses the run."""
        from apps.catalog.models import Stack

        source = PackSource.objects.create(name="s", url="file:///gone", auth=PackSource.Auth.NONE)
        other = Pack.objects.create(name="Elsewhere", source=source, folder="e")
        other.for_stacks.set([Stack.objects.get(slug="prelude-maestro")])
        LabPack.objects.create(lab=self.lab, pack=other)
        lab_packs.ensure_pinned(self.lab, self.stack)
        self.assertIsNone(LabPack.objects.get(lab=self.lab, pack=other).pin)
        other.for_stacks.add(self.stack)
        from apps.gitsync.services.errors import GitError

        with self.assertRaises(GitError):
            lab_packs.ensure_pinned(self.lab, self.stack)


class LeftOutTests(TestCase):
    """Two instances of one stack (two Collectors, one per site): one can be left out of a pack."""

    def setUp(self) -> None:
        self.owner = make_user("ana")
        self.lab = make_lab(self.owner, make_host(), name="lab1")
        self.stack = make_stack()
        self.site_a = add_instance(self.lab, self.stack, "tool1")
        self.site_b = add_instance(self.lab, self.stack, "tool2")
        self.pack = make_pack("Site A")
        lab_packs.set_packs(self.lab, [self.pack.pk])

    def received(self, instance) -> list:
        return [pack for pack, _ in lab_packs.applied(instance)]

    def test_both_receive_it_by_default_then_one_is_left_out(self) -> None:
        self.assertEqual(self.received(self.site_b), [self.pack])
        lab_packs.set_receives(self.lab, self.pack, self.site_b, False)
        self.assertEqual(self.received(self.site_a), [self.pack])
        self.assertEqual(self.received(self.site_b), [])
        row = lab_packs.version_rows(self.lab)[0]
        cells = {cell["instance"].name: cell["on"] for cell in row["cells"]}
        self.assertEqual(cells, {"tool1": True, "tool2": False})
        self.assertEqual([item["instance"] for item in row["reached"]], [self.site_a])
        lab_packs.set_receives(self.lab, self.pack, self.site_b, True)
        self.assertEqual(self.received(self.site_b), [self.pack])

    def test_an_instance_without_a_section_cannot_receive_it(self) -> None:
        source = PackSource.objects.create(name="s", url="file:///x", auth=PackSource.Auth.NONE)
        other = Pack.objects.create(name="Other", source=source, folder="o")
        PackVersion.objects.create(pack=other, commit="e" * 40, sections={"else": [STEP]})
        lab_packs.set_packs(self.lab, [self.pack.pk, other.pk])
        with self.assertRaisesMessage(lab_packs.PacksRefused, "no section for Tool"):
            lab_packs.set_receives(self.lab, other, self.site_a, True)

    def test_receiving_again_is_checked(self) -> None:
        lab_packs.set_receives(self.lab, self.pack, self.site_b, False)
        bad = [{"type": "wait", "container": "${node:ghost}"}]
        PackVersion.objects.filter(pack=self.pack, commit=PackVersion.LEGACY).update(steps=bad)
        with self.assertRaisesMessage(lab_packs.PacksRefused, "tool2, pack Site A"):
            lab_packs.set_receives(self.lab, self.pack, self.site_b, True)
        self.assertEqual(self.received(self.site_b), [])

    def test_the_duplicate_keeps_who_is_left_out(self) -> None:
        lab_packs.set_receives(self.lab, self.pack, self.site_b, False)
        copy = make_lab(self.owner, make_host("lab-host-2"), name="lab2")
        add_instance(copy, self.stack, "tool1")
        copy_b = add_instance(copy, self.stack, "tool2")
        lab_packs.copy_packs(self.lab, copy)
        self.assertEqual([p for p, _ in lab_packs.applied(copy_b)], [])

    def test_the_add_row_is_out_of_the_scroll_box(self) -> None:
        """The pack picker sits under the pack rows, in no scroll box, so its menu is not cut;
        no intro paragraph."""
        from django.urls import reverse

        self.client.force_login(self.owner)
        tab = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=packs")
        html = tab.content.decode()
        panel = html[html.index('id="lab-packs"') : html.index('class="lpm-add-row"')]
        self.assertIn('class="lpm-packrow"', panel)
        self.assertNotIn("p2-scroll-x", panel)
        self.assertNotContains(tab, "A pack is one demo")

    def test_the_toggles_and_the_version_dialog(self) -> None:
        from django.urls import reverse

        self.client.force_login(self.owner)
        tab = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=packs")
        self.assertContains(tab, f'id="pack-inst-{self.site_b.pk}"')
        self.assertContains(tab, 'aria-pressed="true"', count=2)
        response = self.client.post(
            reverse("labs:packs", args=[self.lab.pk]),
            {"action": "exclude", "pack": self.pack.pk, "instance": self.site_b.pk},
            HTTP_HX_REQUEST="true",
        )
        self.assertIn("tool2 is left out of Site A", response.headers["HX-Trigger"])
        self.assertEqual(self.received(self.site_b), [])
        tab = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=packs")
        self.assertContains(tab, "left out")
        dialog = self.client.get(
            reverse("labs:pack-version", args=[self.lab.pk]),
            {"pack": self.pack.pk},
            HTTP_HX_REQUEST="true",
        )
        self.assertContains(dialog, 'id="m-pack-version"')
        self.assertContains(dialog, "Version of Site A")

    def test_rest_and_mcp(self) -> None:
        from apps.api.tests.helpers import ApiClient, McpClient, make_token

        api = ApiClient(make_token(self.owner, name="w"))
        url = f"/api/v1/labs/{self.lab.pk}/packs/{self.pack.pk}/exclude"
        answer = api.post(url, {"instance": "tool2"})
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(answer.json()["results"][0]["left_out"], ["tool2"])
        self.assertEqual(api.post(url, {}).status_code, 400)
        mcp = McpClient(make_token(self.owner, name="m"))
        back = mcp.tool(
            "lab_packs",
            lab_id=self.lab.pk,
            action="include",
            pack_id=self.pack.pk,
            instance="tool2",
        )
        self.assertEqual(back["structuredContent"]["results"][0]["left_out"], [])


class StudioPacksTests(TestCase):
    """The Packs group of the studio inspector, drawn by the server (``labs:studio-packs``);
    its buttons post to the Packs tab action (``labs:packs``)."""

    def setUp(self) -> None:
        self.owner = make_user("ana")
        self.lab = make_lab(self.owner, make_host(), name="lab1")
        self.stack = make_stack()
        self.tool1 = add_instance(self.lab, self.stack, "tool1")
        self.tool2 = add_instance(self.lab, self.stack, "tool2")
        self.first, self.second = make_pack("First"), make_pack("Second")
        lab_packs.set_packs(self.lab, [self.first.pk])
        self.lab.pack_links.get(pack=self.first).excluded.add(self.tool2)
        self.client.force_login(self.owner)

    def group(self, **query):
        from django.urls import reverse

        response = self.client.get(
            reverse("labs:studio-packs", args=[self.lab.pk]), query, headers={"HX-Request": "true"}
        )
        self.assertEqual(response.status_code, 200)
        return response

    def test_the_panel_of_the_lab(self) -> None:
        """The packs in order with the instances they reach, the packs to add, how the last
        provisioning of each instance went; no Apply on a lab that does not run."""
        response = self.group()
        self.assertContains(response, "1 pack")
        self.assertContains(response, "tool1 0 steps · tool2 left out")
        self.assertContains(response, f'"action": "remove", "pack": "{self.first.pk}"')
        self.assertContains(response, f'<option value="{self.second.pk}">Second</option>')
        self.assertContains(response, f'data-select-instance="{self.tool1.pk}"')
        self.assertContains(response, "not provisioned yet")
        self.assertNotContains(response, "Apply the packs</button>")
        self.assertIn("HX-Request", response.headers["Vary"])

    def test_the_packs_of_an_instance(self) -> None:
        """A saved instance: each pack with a section for its stack, ticked or left out."""
        on = self.group(instance=self.tool1.pk)
        self.assertContains(on, 'aria-label="tool1 receives First"')
        self.assertContains(on, '"action": "exclude"')
        off = self.group(instance=self.tool2.pk)
        self.assertContains(off, '"action": "include"')
        self.assertContains(off, "left out")
        self.assertContains(off, "Add a pack with a section for")

    def test_an_instance_not_saved_yet(self) -> None:
        """By its stack: the packs it will receive, read only, and why."""
        response = self.group(stack=self.stack.slug)
        self.assertContains(response, "First")
        self.assertNotContains(response, "receives First")
        self.assertNotContains(response, "st-pk-add")
        self.assertContains(response, "Save the topology to choose the packs of this instance.")

    def test_a_reader_reads_but_cannot_change(self) -> None:
        """No button for a read share; the action itself is refused."""
        from django.urls import reverse

        from apps.labs.models import LabShare

        reader = make_user("rita")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        self.client.force_login(reader)
        for response in (self.group(), self.group(instance=self.tool1.pk)):
            self.assertNotContains(response, "hx-post")
        refused = self.client.post(
            reverse("labs:packs", args=[self.lab.pk]), {"action": "add", "pack": self.second.pk}
        )
        self.assertEqual(refused.status_code, 403)

    def test_an_action_asks_the_group_to_read_itself_again(self) -> None:
        """The Packs tab action answers ``lab-action``, which the group listens to."""
        from django.urls import reverse

        response = self.client.post(
            reverse("labs:packs", args=[self.lab.pk]),
            {"action": "add", "pack": self.second.pk},
            headers={"HX-Request": "true"},
        )
        self.assertIn("lab-action", response.headers["HX-Trigger"])
        self.assertEqual(lab_packs.lab_packs(self.lab), [self.first, self.second])

    def test_opened_directly_goes_to_the_studio(self) -> None:
        """Outside htmx the URL leads to the studio."""
        from django.urls import reverse

        response = self.client.get(reverse("labs:studio-packs", args=[self.lab.pk]))
        self.assertRedirects(
            response, reverse("labs:studio", args=[self.lab.pk]), fetch_redirect_response=False
        )


class ProvisioningCardsTests(TestCase):
    """The Provisioning of the Packs tab: one card per instance in the order they run, its steps
    folded into lines with the status of the last run, the steps of a failed run open under
    the cards."""

    def setUp(self) -> None:
        from apps.catalog.models import Stack

        self.owner = make_user("ana")
        self.host = make_host()
        self.lab = make_lab(self.owner, self.host, name="lab1")
        self.stack = make_stack()
        reader_stack = Stack.objects.get(slug="prelude-maestro")
        Stack.objects.filter(pk=reader_stack.pk).update(
            steps=[{"type": "wait", "name": "Login", "container": "${peer:z-tool:token}"}]
        )
        # By name the reader would come first: it runs after the tool it reads.
        self.reader = add_instance(self.lab, Stack.objects.get(pk=reader_stack.pk), "a-reader")
        self.tool = add_instance(self.lab, self.stack, "z-tool")
        post = {"type": "http", "method": "POST", "path": "/x"}
        steps = [
            {**post, "name": "Transform a"},
            {**post, "name": "Transform b"},
            {
                "type": "foreach",
                "name": "Subscriptions",
                "each": "routers",
                "steps": [{**post, "name": "Device"}, {**post, "name": "Subscribe"}],
            },
        ]
        self.pack = make_pack("Demo", stacks=[self.stack], steps=steps)
        LabPack.objects.create(lab=self.lab, pack=self.pack)
        self.client.force_login(self.owner)

    def run_failed(self) -> None:
        """A last run of z-tool: the group already there, the loop failed on r2."""
        from apps.operations.models import Job, Operation

        operation = Operation.objects.create(
            kind=Operation.Kind.TOOL_PROVISION,
            lab=self.lab,
            host=self.host,
            status="failed",
            options={"instance_id": self.tool.pk},
        )
        steps = [
            {"index": "1", "name": "Transform a", "status": "skipped"},
            {"index": "2", "name": "Transform b", "status": "skipped"},
            {"index": "3.1", "name": "Device", "status": "ok", "item": "r1"},
            {"index": "3.2", "name": "Subscribe", "status": "ok", "item": "r1"},
            {"index": "3.1", "name": "Device", "status": "ok", "item": "r2"},
            {"index": "3.2", "name": "Subscribe", "status": "failed", "item": "r2"},
        ]
        Job.objects.create(
            operation=operation,
            host=self.host,
            type=Job.Type.TOOL_PROVISION,
            status="failed",
            result={"steps": steps},
        )

    def tab(self) -> str:
        from django.urls import reverse

        url = reverse("labs:detail", args=[self.lab.pk]) + "?tab=packs"
        return self.client.get(url).content.decode()

    def test_cards_in_run_order_and_the_reader_says_it_waits(self) -> None:
        html = self.tab()
        self.assertLess(
            html.index(f'id="pack-inst-{self.tool.pk}"'),
            html.index(f'id="pack-inst-{self.reader.pk}"'),
        )
        self.assertIn('waits for <span class="ns-mono">z-tool</span>: it reads its values', html)
        self.assertIn("Demo · steps 1–3", html)
        self.assertIn("Stack · step 1", html)

    def test_lines_take_the_status_of_the_last_run(self) -> None:
        self.run_failed()
        html = self.tab()
        self.assertIn('class="lpc-line lpc-line--skipped" data-line="group"', html)
        self.assertIn('class="lpc-line lpc-line--failed" data-line="loop"', html)
        self.assertIn("Failed at step 3.2", html)

    def test_a_failed_run_opens_its_steps_and_the_loop_matrix(self) -> None:
        self.run_failed()
        html = self.tab()
        self.assertIn(f'id="pack-steps-{self.tool.pk}" data-provisioned>', html)
        self.assertIn(f'id="pack-steps-{self.reader.pk}" data-provisioned hidden', html)
        self.assertIn('<details class="lpd-grp" data-line="loop" open>', html)
        self.assertIn('<details class="lpd-grp" data-line="group">', html)
        self.assertIn('<th class="lpd-c">r1</th><th class="lpd-c">r2</th>', html)
        self.assertIn('<span class="lpm-n">3.2</span>', html)
        self.assertIn("Step 3.2 failed: Subscribe (r2)", html)
