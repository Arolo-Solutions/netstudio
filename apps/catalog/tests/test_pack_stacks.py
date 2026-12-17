"""A pack is written for stacks (``Pack.for_stacks``)."""

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Pack, Stack
from apps.catalog.services import pack_git, packs
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_pack_git import STEP, GitCase
from apps.catalog.tests.test_packs import make_pack
from apps.labs.models import LabStack
from apps.labs.services import lab_packs as ip
from apps.labs.tests.helpers import make_lab


def shipped(slug: str) -> Stack:
    return Stack.objects.get(slug=slug)


class PackFormTests(TestCase):
    """The pack form asks for the stacks."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.collector, cls.maestro = shipped("prelude-collector"), shipped("prelude-maestro")

    def setUp(self) -> None:
        self.client.force_login(self.admin)

    def post(self, url, **data):
        return self.client.post(url, {"name": "Kit", "steps": "", **data})

    def test_at_least_one_stack(self) -> None:
        response = self.post(reverse("packs:new"))
        self.assertContains(response, "Pick at least one stack", status_code=422)
        self.assertFalse(Pack.objects.exists())

    def test_create_with_several_stacks_and_see_them_on_the_page(self) -> None:
        self.post(reverse("packs:new"), for_stacks=[self.collector.pk, self.maestro.pk])
        pack = Pack.objects.get()
        self.assertEqual(set(pack.for_stacks.all()), {self.collector, self.maestro})
        page = self.client.get(reverse("packs:detail", args=[pack.pk]))
        self.assertContains(page, 'id="pack-for"')
        self.assertEqual(
            sorted(page.context["form"].initial["for_stacks"]),
            sorted([self.collector.pk, self.maestro.pk]),
        )

    def test_the_new_pack_page_lists_every_stack_of_the_catalog(self) -> None:
        page = self.client.get(reverse("packs:new"))
        for stack in Stack.objects.all():
            self.assertContains(page, stack.name)


class RemovalTests(TestCase):
    """A stack cannot be taken away while it, or one of its instances, applies the pack."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.collector, cls.maestro = shipped("prelude-collector"), shipped("prelude-maestro")
        cls.pack = make_pack("Kit", stacks=[cls.collector, cls.maestro])

    def setUp(self) -> None:
        self.client.force_login(self.admin)

    def test_free_stack_can_be_removed(self) -> None:
        packs.set_pack_stacks(self.pack, [self.collector])
        self.assertEqual(list(self.pack.for_stacks.all()), [self.collector])

    def test_a_stack_link_left_from_before_blocks_nothing(self) -> None:
        """No default pack on a stack (owner, 2026-11-04): an old link keeps nothing."""
        packs.set_stack_packs(self.maestro, [self.pack.pk])
        packs.set_pack_stacks(self.pack, [self.collector])
        self.assertEqual(list(self.pack.for_stacks.all()), [self.collector])

    def test_a_lab_that_applies_it_with_an_instance_of_the_stack_keeps_it(self) -> None:
        from apps.labs.tests.helpers import make_host

        lab = make_lab(self.admin, make_host(), name="lab-x")
        instance = LabStack(lab=lab, stack=self.maestro, name="maestro1")
        instance.take_snapshot(self.maestro)
        instance.save()
        ip.set_packs(lab, [self.pack.pk])
        with self.assertRaises(packs.PackStacksRefused) as caught:
            packs.set_pack_stacks(self.pack, [self.collector])
        self.assertIn("instance maestro1 of lab lab-x", str(caught.exception))
        ip.set_packs(lab, [])
        packs.set_pack_stacks(self.pack, [self.collector])

    def test_the_form_shows_the_refusal_and_saves_nothing(self) -> None:
        from apps.labs.services import lab_packs
        from apps.labs.tests.helpers import make_host

        lab = make_lab(self.admin, make_host(), name="lab-f")
        instance = LabStack(lab=lab, stack=self.maestro, name="maestro1")
        instance.take_snapshot(self.maestro)
        instance.save()
        lab_packs.set_packs(lab, [self.pack.pk])
        url = reverse("packs:detail", args=[self.pack.pk])
        response = self.client.post(
            url, {"name": "Kit renamed", "steps": "", "for_stacks": [self.collector.pk]}
        )
        self.assertContains(response, "cannot leave Prelude Maestro", status_code=422)
        self.pack.refresh_from_db()
        self.assertEqual(self.pack.name, "Kit")
        self.assertEqual(self.pack.for_stacks.count(), 2)


class OfferedOnlyToTheirStacksTests(TestCase):
    """The stack form and the instances only see the packs written for their stack."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.collector, cls.maestro = shipped("prelude-collector"), shipped("prelude-maestro")
        cls.for_collector = make_pack("Only collector", stacks=[cls.collector])
        cls.for_both = make_pack("Both", stacks=[cls.collector, cls.maestro])

    def test_packs_for(self) -> None:
        self.assertEqual(list(packs.packs_for(self.maestro)), [self.for_both])
        names = [p.name for p in packs.packs_for(self.collector)]
        self.assertEqual(names, ["Both", "Only collector"])

    def test_set_stack_packs_ignores_a_pack_for_other_stacks(self) -> None:
        packs.set_stack_packs(self.maestro, [self.for_collector.pk, self.for_both.pk])
        self.assertEqual(packs.stack_packs(self.maestro), [self.for_both])

    def lab(self, name: str):
        """A lab with one Maestro instance."""
        from apps.labs.tests.helpers import make_host

        lab = make_lab(self.admin, make_host(), name=name)
        instance = LabStack(lab=lab, stack=self.maestro, name="maestro1")
        instance.take_snapshot(self.maestro)
        instance.save()
        return lab, instance

    def test_an_instance_receives_only_the_packs_written_for_its_stack(self) -> None:
        """A pack of the lab without a section for the stack does not reach the instance."""
        lab, instance = self.lab("lab-y")
        ip.set_packs(lab, [self.for_collector.pk, self.for_both.pk])
        self.assertEqual([pack for pack, _ in ip.applied(instance)], [self.for_both])
        rows = {row["pack"].name: row for row in ip.version_rows(lab)}
        self.assertEqual(rows["Only collector"]["reached"], [])
        self.assertEqual(rows["Only collector"]["unused"], ["Prelude Collector"])
        self.assertEqual([r["instance"] for r in rows["Both"]["reached"]], [instance])

    def test_the_packs_tab_offers_the_packs_the_lab_does_not_apply(self) -> None:
        from apps.gitsync.views.context import packs_tab_context

        lab, _ = self.lab("lab-z")
        offered = packs_tab_context(lab, True, True)["available_packs"]
        self.assertEqual([p.name for p in offered], ["Both", "Only collector"])
        ip.add_pack(lab, self.for_both)
        offered = packs_tab_context(lab, True, True)["available_packs"]
        self.assertEqual([p.name for p in offered], ["Only collector"])

    def test_the_studio_says_which_stacks_each_pack_of_the_lab_has_a_section_for(self) -> None:
        from apps.labs.services.studio import studio_packs

        lab, _ = self.lab("lab-s")
        ip.set_packs(lab, [self.for_both.pk, self.for_collector.pk])

        def received(slug: str) -> list[str]:
            context = studio_packs(lab, True, stack=slug)
            return [item["row"]["pack"].name for item in context["received"]]

        self.assertEqual(received("prelude-collector"), ["Both", "Only collector"])
        self.assertEqual(received("prelude-maestro"), ["Both"])


class PacksPageTests(TestCase):
    """The Packs page: a column and a filter."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.collector, cls.maestro = shipped("prelude-collector"), shipped("prelude-maestro")
        make_pack("Alpha", stacks=[cls.collector])
        make_pack("Beta", stacks=[cls.maestro])

    def setUp(self) -> None:
        self.client.force_login(self.admin)

    def test_column_and_filter(self) -> None:
        page = self.client.get(reverse("packs:list"))
        self.assertContains(page, "steps per stack")
        self.assertContains(page, 'id="pack-filter"')
        self.assertEqual([r["pack"].name for r in page.context["pack_rows"]], ["Alpha", "Beta"])
        filtered = self.client.get(reverse("packs:list"), {"stack": "prelude-maestro"})
        self.assertEqual([r["pack"].name for r in filtered.context["pack_rows"]], ["Beta"])
        # The search keeps the stack chosen with a pill, and the pill is marked.
        self.assertContains(filtered, '<input type="hidden" name="stack" value="prelude-maestro">')
        self.assertContains(filtered, 'aria-current="true" data-stack="prelude-maestro"')
        self.assertContains(filtered, "Prelude Maestro · 1")
        empty = self.client.get(reverse("packs:list"), {"stack": "prelude-topology-engine"})
        self.assertEqual(empty.context["pack_rows"], [])
        self.assertContains(empty, "No pack matches these filters")

    def test_rows_show_the_sections_and_the_labs_that_use_a_pack(self) -> None:
        from apps.labs.services import lab_packs
        from apps.labs.tests.helpers import make_host

        alpha = Pack.objects.get(name="Alpha")
        lab = make_lab(self.admin, make_host(), name="lab-a")
        lab_packs.set_packs(lab, [alpha.pk])
        page = self.client.get(reverse("packs:list"))
        self.assertContains(page, 'class="pk-sec" data-stack="prelude-collector"')
        self.assertContains(page, "Prelude Collector · 0")
        self.assertContains(page, f'<a class="pk-lab" href="/labs/{lab.pk}/?tab=packs">lab-a</a>')
        self.assertNotContains(page, "pack-detail-", msg_prefix="nothing to unfold: all is shown")
        self.assertContains(page, "Used by a lab · 1")
        used = self.client.get(reverse("packs:list"), {"used": "used"})
        self.assertEqual([r["pack"].name for r in used.context["pack_rows"]], ["Alpha"])
        unused = self.client.get(reverse("packs:list"), {"used": "unused"})
        self.assertEqual([r["pack"].name for r in unused.context["pack_rows"]], ["Beta"])
        self.assertContains(unused, "Clear the filters")

    def test_search_by_name_description_or_folder(self) -> None:
        make_pack("Gamma", stacks=[self.collector], description="Atlantic demo")
        found = self.client.get(reverse("packs:list"), {"q": "atlantic"})
        self.assertEqual([r["pack"].name for r in found.context["pack_rows"]], ["Gamma"])
        self.assertContains(found, 'value="atlantic"')
        both = self.client.get(reverse("packs:list"), {"q": "a", "stack": "prelude-maestro"})
        self.assertEqual([r["pack"].name for r in both.context["pack_rows"]], ["Beta"])
        none = self.client.get(reverse("packs:list"), {"q": "zzz"})
        self.assertContains(none, 'id="pack-search-none"')


class GitStacksTests(GitCase):
    """The pack.json of a repository carries the stacks."""

    def test_stacks_are_read_from_pack_json(self) -> None:
        self.repo.pack("a", "Alpha", stacks=["prelude-collector", "prelude-maestro"])
        self.repo.commit()
        pack = pack_git.add_pack(self.source(), "a")
        self.assertEqual(
            {s.slug for s in pack.for_stacks.all()}, {"prelude-collector", "prelude-maestro"}
        )

    def test_missing_empty_bad_or_unknown_stacks_refuse_the_pack_with_the_reason(self) -> None:
        cases = {
            "missing": '{"name": "P", "steps": []}',
            "empty": '{"name": "P", "stacks": [], "steps": []}',
            "bad": '{"name": "P", "stacks": [1], "steps": []}',
            "text": '{"name": "P", "stacks": "prelude-collector", "steps": []}',
        }
        for label, text in cases.items():
            with self.subTest(label):
                (self.repo.work / "pack.json").write_text(text)
                self.repo.commit(label, branch=label)
                from apps.catalog.models import PackSource

                source = PackSource.objects.create(
                    name=f"s-{label}",
                    url=self.repo.url,
                    auth=PackSource.Auth.NONE,
                    default_ref=label,
                )
                with self.assertRaisesMessage(
                    pack_git.PackRefused, "stacks is an object with one section per stack"
                ):
                    pack_git.add_pack(source, "")
        self.repo.pack("", "P", stacks=["nope", "prelude-collector"])
        self.repo.commit("unknown", branch="unknown")
        from apps.catalog.models import PackSource

        source = PackSource.objects.create(
            name="s-unknown", url=self.repo.url, auth=PackSource.Auth.NONE, default_ref="unknown"
        )
        with self.assertRaisesMessage(pack_git.PackRefused, "no stack called nope"):
            pack_git.add_pack(source, "")
        self.assertFalse(Pack.objects.exists())

    def test_the_export_layout_carries_the_stacks_back(self) -> None:
        import json

        self.repo.pack("a", "Alpha", steps=[STEP])
        self.repo.commit()
        pack = pack_git.add_pack(self.source(), "a")
        layout = packs.version_layout(pack, pack.versions.get())
        self.assertEqual(
            json.loads(layout["pack.json"])["stacks"], {"prelude-collector": {"steps": [STEP]}}
        )


class HowtoModalTests(TestCase):
    def test_the_packs_page_opens_how_to_write_a_pack_in_a_dialog(self) -> None:
        admin = make_user("admin", Role.ADMINISTRATOR)
        self.client.force_login(admin)
        page = self.client.get(reverse("packs:list"))
        self.assertContains(page, 'data-action="pack-howto"')
        self.assertNotContains(page, 'id="pack-howto"')
        dialog = self.client.get(reverse("packs:howto"), HTTP_HX_REQUEST="true")
        self.assertContains(dialog, 'id="pack-howto-modal"')
        self.assertContains(dialog, '"prelude-collector": {"steps": []}')
        self.assertRedirects(self.client.get(reverse("packs:howto")), reverse("packs:list"))
