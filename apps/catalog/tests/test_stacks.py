"""Tests of the stacks: model checks, shipped stacks, pages."""

import json

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Pack, Stack
from apps.catalog.services import packs as pack_service
from apps.catalog.services import stacks
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_image, make_user

HTMX = {"HTTP_HX_REQUEST": "true"}

DEFINITION = """web: app
secrets: [pw]
members:
  app:
    template: linux
    image: nginx:1.29-alpine
    env: {DB: "${node:db}", PW: "${secret:pw}"}
    forwards: ["80/tcp HTTP"]
  db:
    template: linux
    image: postgres:18-alpine
"""


def form_data(**extra) -> dict:
    """Return the POST of the stack form for DEFINITION (two members), with ``extra`` on top."""
    data = {
        "name": "New one",
        "vendor": "Arolo",
        "logo": "arolo",
        "instance_name": "one",
        "login_username": "",
        "login_password": "",
        "secrets": "pw",
        "web": "0",
        "m0_key": "app",
        "m0_template": "linux",
        "m0_image": "nginx:1.29-alpine",
        "m0_mgmt": "on",
        "m0_env_k": ["DB", "PW"],
        "m0_env_v": ["${node:db}", "${secret:pw}"],
        "m0_fwd": ["80/tcp HTTP"],
        "m1_key": "db",
        "m1_template": "linux",
        "m1_image": "postgres:18-alpine",
        "m1_mgmt": "on",
    }
    data.update(extra)
    return data


def settings_post(*rows: tuple[str, str, str]) -> dict:
    """Return the post of the settings rows of the stack form: ``(name, default, label)``."""
    data = {"setting-TOTAL_FORMS": str(len(rows)), "setting-INITIAL_FORMS": "0"}
    for index, (name, default, label) in enumerate(rows):
        data.update(
            {
                f"setting-{index}-name": name,
                f"setting-{index}-default": default,
                f"setting-{index}-label": label,
            }
        )
    return data


def make_stack(name: str = "Demo stack", definition: str = DEFINITION, **extra) -> Stack:
    """Create a checked stack."""
    stack = Stack(name=name, instance_name="demo", definition=definition, **extra)
    return stacks.save_stack(stack)


class ShippedStacksTests(TestCase):
    """The shipped stacks come with the migrations, parsed, enabled."""

    def test_shipped(self) -> None:
        """Collector and Maestro with their Postgres, Topology Engine alone (NetBox and
        Infrahub: ``test_shipped.ShippedStackDefinitionsTests``)."""
        shipped = {s.slug: s for s in Stack.objects.filter(slug__startswith="prelude-")}
        self.assertEqual(
            set(shipped),
            {"prelude-collector", "prelude-maestro", "prelude-topology-engine"},
        )
        collector = shipped["prelude-collector"]
        self.assertEqual(collector.member_keys, ["collector", "db"])
        self.assertEqual(collector.web, "collector")
        self.assertEqual(collector.secrets, ["db_password"])
        self.assertEqual(collector.member("collector")["wait_for"], ["db"])
        self.assertIn("healthcheck", collector.member("db")["advanced"])
        self.assertEqual(shipped["prelude-topology-engine"].member_keys, ["te"])
        self.assertTrue(
            all(stack.enabled and stack.logo == "prelude" for stack in shipped.values())
        )

    def test_shipped_stacks_are_arolo_software(self) -> None:
        """The migration puts Arolo as the vendor of the three shipped stacks."""
        vendors = {s.slug: s.vendor for s in Stack.objects.filter(slug__startswith="prelude-")}
        self.assertEqual(set(vendors.values()), {"Arolo"})
        self.assertEqual(len(vendors), 3)

    def test_our_images_are_the_latest_ones(self) -> None:
        """The three products come with the ``latest`` tag of their image, in the definition and
        in the parsed members: a lab starts the current product."""
        for stack in Stack.objects.filter(vendor="Arolo"):
            with self.subTest(stack=stack.slug):
                images = [m["image"] for m in stack.members if "arolo-solutions.com" in m["image"]]
                self.assertTrue(images)
                self.assertTrue(all(image.endswith(":latest") for image in images), images)
                self.assertNotRegex(stack.definition, r"arolo-solutions\.com/prelude/[a-z-]+:v\d")

    def test_our_products_come_first(self) -> None:
        """Whatever the names, the stacks of vendor Arolo are listed before the others."""
        Stack.objects.create(
            name="AAA first by name", slug="aaa", instance_name="aaa", definition="members: {}"
        )
        names = list(Stack.objects.arolo_first().values_list("name", flat=True))
        self.assertEqual(
            names[:3], ["Prelude Collector", "Prelude Maestro", "Prelude Topology Engine"]
        )
        self.assertEqual(names[3], "AAA first by name")

    def test_template_of_a_stack_member_cannot_be_deleted(self) -> None:
        """The template of a member is refused for deletion, the message names the stacks."""
        from apps.catalog.models import Template
        from apps.catalog.services import templates

        template = Template.objects.get(slug="linux")
        used = templates.usage(template)
        self.assertEqual(
            used.stacks,
            [
                "Infrahub",
                "NetBox",
                "Prelude Collector",
                "Prelude Maestro",
                "Prelude Topology Engine",
            ],
        )
        self.assertTrue(used.locked)
        with self.assertRaisesMessage(templates.TemplateInUse, "the stacks Infrahub, NetBox"):
            templates.delete_template(template)
        self.assertTrue(Template.objects.filter(pk=template.pk).exists())

    def test_logo_and_map_icon_follow_the_logo_choice(self) -> None:
        """Each logo (Prelude, Arolo, NetBox, Infrahub) has its own file and NetMap icon."""
        stack = Stack.objects.get(slug="prelude-collector")
        self.assertEqual(stack.logo_static, "img/prelude-logo/prelude-brand-icon-full-color.svg")
        self.assertEqual(stack.map_icon, "stack-prelude")
        stack.logo = Stack.Logo.AROLO
        self.assertEqual(stack.logo_static, "img/arolo-logo/arolo-brand-icon-color.svg")
        self.assertEqual(stack.map_icon, "stack-arolo")
        stack.logo = Stack.Logo.NETBOX
        self.assertEqual(stack.logo_static, "img/netbox-logo/netbox-icon.svg")
        self.assertEqual(stack.map_icon, "stack-netbox")
        stack.logo = Stack.Logo.INFRAHUB
        self.assertEqual(stack.logo_static, "img/infrahub-logo/infrahub-icon.svg")
        self.assertEqual(stack.map_icon, "stack-infrahub")

    def test_shipped_definitions_still_check(self) -> None:
        """Each shipped definition passes the checks of the model (templates included)."""
        for stack in Stack.objects.all():
            with self.subTest(stack=stack.slug):
                checked = stacks.check_definition(stack.definition)
                self.assertEqual(checked.errors, [])


class CheckDefinitionTests(TestCase):
    """The database checks: app templates refused otherwise, images warned."""

    def test_template_must_be_an_app(self) -> None:
        """A router template cannot be a member; an unknown slug neither."""
        router = make_template()
        checked = stacks.check_definition(f"members: {{a: {{template: {router.slug}}}}}")
        self.assertTrue(any("not an app template" in e for e in checked.errors), checked.errors)
        checked = stacks.check_definition("members: {a: {template: nope}}")
        self.assertTrue(any("no template 'nope'" in e for e in checked.errors), checked.errors)

    def test_missing_image_is_a_warning(self) -> None:
        """An image not in the library warns; the definition is kept."""
        make_image(repository="nginx", tag="1.29-alpine")
        checked = stacks.check_definition(DEFINITION)
        self.assertEqual(checked.errors, [])
        self.assertEqual(len(checked.warnings), 1)
        self.assertIn("postgres:18-alpine", checked.warnings[0])

    def test_model_clean_stores_parsed(self) -> None:
        """Saving a stack keeps web, secrets and members parsed next to the text."""
        stack = make_stack()
        self.assertEqual(stack.slug, "demo-stack")
        self.assertEqual(stack.member_keys, ["app", "db"])
        self.assertEqual(stack.secrets, ["pw"])


class StackPagesTests(TestCase):
    """Catalog pages of the stacks: administrators only, errors under the definition."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a lab user and a stack."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.user = make_user("lab", Role.LAB_USER)
        # A member picks its image in the library: these two are the ones of DEFINITION.
        make_image(repository="nginx", tag="1.29-alpine")
        make_image(repository="postgres", tag="18-alpine")
        cls.stack = make_stack()

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def test_lab_user_refused(self) -> None:
        """Lab users get a 403 on every stack page and action."""
        self.client.force_login(self.user)
        pk = self.stack.pk
        for method, name, args in [
            ("get", "stacks:new", []),
            ("get", "stacks:detail", [pk]),
            ("post", "stacks:detail", [pk]),
            ("post", "stacks:disable", [pk]),
            ("post", "stacks:enable", [pk]),
            ("get", "stacks:delete", [pk]),
            ("post", "stacks:delete", [pk]),
        ]:
            with self.subTest(name=name, method=method):
                response = getattr(self.client, method)(reverse(name, args=args))
                self.assertEqual(response.status_code, 403)

    def test_list_shows_stacks(self) -> None:
        """The Templates page lists the stacks under their own section."""
        response = self.client.get(reverse("templates:list"))
        self.assertContains(response, 'id="stack-section"')
        self.assertContains(response, "Demo stack")
        self.assertContains(response, "Prelude Collector")

    def test_create(self) -> None:
        """A valid definition saves; the page shows its warnings."""
        response = self.client.post(reverse("stacks:new"), form_data(), follow=True)
        stack = Stack.objects.get(name="New one")
        self.assertRedirects(response, reverse("stacks:detail", args=[stack.pk]))
        self.assertNotContains(
            response, "is not in the library yet", msg_prefix="a picked image is in it"
        )
        self.assertEqual(stack.vendor, "Arolo")
        self.assertEqual(stack.member_keys, ["app", "db"])
        self.assertEqual(stack.web, "app")
        self.assertEqual(stack.secrets, ["pw"])
        self.assertEqual(stack.member("app")["env"], {"DB": "${node:db}", "PW": "${secret:pw}"})
        self.assertEqual(stack.member("app")["forwards"][0]["port"], 80)

    def test_vendor_is_required(self) -> None:
        """A stack form without a vendor is refused on that field."""
        response = self.client.post(reverse("stacks:new"), form_data(vendor=""))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(Stack.objects.filter(name="New one").count(), 0)

    def test_form_keeps_the_settings_of_a_member(self) -> None:
        """Icon, resources, volumes, files, start order, exec and advanced come back as posted."""
        data = form_data(
            web="0",
            m1_icon="database",
            m1_cpu="1.5",
            m1_memory_mb="1024",
            m1_vol_n=["pgdata"],
            m1_vol_p=["/var/lib/postgresql"],
            m1_file_p=["/etc/x.conf"],
            m1_file_c=["a=1\nb=2"],
            m1_exec="echo hi\n\nls",
            m1_advanced="healthcheck: {test: [CMD-SHELL, pg_isready], interval: 5}",
            m0_wait_for="db",
            login_username="admin",
            login_password="pw1",
        )
        del data["m1_mgmt"]
        response = self.client.post(reverse("stacks:new"), data, follow=True)
        self.assertEqual(response.status_code, 200)
        stack = Stack.objects.get(name="New one")
        db = stack.member("db")
        self.assertEqual(db["icon"], "database")
        self.assertEqual((db["cpu"], db["memory_mb"]), ("1.5", 1024))
        self.assertEqual(db["volumes"], [{"name": "pgdata", "path": "/var/lib/postgresql"}])
        self.assertEqual(db["files"][0]["content"], "a=1\nb=2")
        self.assertEqual(db["exec"], ["echo hi", "ls"])
        self.assertEqual(db["advanced"]["healthcheck"]["interval"], 5)
        self.assertIs(db["mgmt"], False)
        self.assertEqual(stack.member("app")["wait_for"], ["db"])
        self.assertEqual(stack.login, {"username": "admin", "password": "pw1"})

    def test_members_with_a_problem_are_marked_open(self) -> None:
        """A problem names its member: its card is open and marked."""
        for change, card in [
            ({"m0_env_k": ["1BAD", "PW"]}, "m0_key"),
            ({"m1_key": "Bad Name"}, "m1_key"),
            ({"web": "1"}, "m1_key"),
            ({"m0_key": ""}, "m0_key"),
        ]:
            with self.subTest(change=change):
                response = self.client.post(reverse("stacks:new"), form_data(**change))
                self.assertEqual(response.status_code, 422)
                index = int(card[1])
                self.assertIs(response.context["form"].rows[index]["has_error"], True)

    def test_tabs_with_an_error_are_marked_and_the_first_opens(self) -> None:
        """The server marks each tab that holds an error and names the first one to open."""
        nav = (
            '<nav class="tabs ns-page-tabs" id="stack-tabs" data-page-tabs role="tablist"'
            ' aria-label="Parts of the stack"'
        )
        for change, tabs in [
            ({"vendor": ""}, ["identity"]),
            ({"m1_key": "Bad Name"}, ["members"]),
            (settings_post(("1bad", "x", "")), ["provisioning"]),
            ({"vendor": "", **settings_post(("1bad", "x", ""))}, ["identity", "provisioning"]),
        ]:
            with self.subTest(change=change):
                response = self.client.post(reverse("stacks:new"), form_data(**change))
                self.assertEqual(response.context["form"].error_tabs, tabs)
                self.assertContains(
                    response, f'{nav} data-first-tab="{tabs[0]}" hidden>', status_code=422
                )
                html = response.content.decode()
                for tab in ("identity", "tool", "members", "provisioning"):
                    marked = f'class="tab has-error" data-tab-target="{tab}"' in html
                    self.assertIs(marked, tab in tabs, tab)

    def test_a_page_without_error_marks_no_tab(self) -> None:
        """A stack page shown or saved without error opens no tab by itself."""
        response = self.client.get(reverse("stacks:detail", args=[self.stack.pk]))
        self.assertEqual(response.context["form"].error_tabs, [])
        self.assertContains(response, 'data-first-tab="" hidden>')
        self.assertNotContains(response, "has-error")

    def test_page_shows_a_card_per_member_and_no_yaml(self) -> None:
        """The stack page is a form: one card per member, picked in a list; the YAML of the
        definition is not shown (owner, 2026-11-25)."""
        response = self.client.get(reverse("stacks:detail", args=[self.stack.pk]))
        self.assertContains(response, 'name="m0_key" value="app"')
        self.assertContains(response, 'name="m1_key" value="db"')
        self.assertContains(response, 'data-member-pick="0"')
        self.assertContains(response, 'data-member-pick="__i__"', msg_prefix="a new member")
        self.assertContains(response, 'data-sub-target="env"')
        self.assertNotContains(response, "Show the YAML")
        self.assertNotContains(response, "sf-yaml")
        self.assertNotContains(response, 'name="definition"')

    def test_overview_reads_the_saved_stack(self) -> None:
        """The Overview tab, shown first: each member as a card, the provisioning in lines."""
        response = self.client.get(reverse("stacks:detail", args=[self.stack.pk]))
        self.assertContains(response, 'data-tab-target="overview"')
        self.assertContains(response, 'id="stack-overview"')
        overview = response.context["overview"]
        self.assertEqual([card["key"] for card in overview["members"]], ["app", "db"])
        self.assertEqual(overview["step_count"], len(self.stack.steps))
        new = self.client.get(reverse("stacks:new"))
        self.assertNotContains(new, 'data-tab-target="overview"', msg_prefix="nothing saved yet")

    def test_connection_reads_as_one_line(self) -> None:
        """Provisioning: the connection to the tool is one line read from the saved stack, its
        fields folded under it (a <details>) when the stack is saved with an address and no
        error in them; open on a new stack, without an address, or on an error there. The
        fields are always in the form."""
        Stack.objects.filter(pk=self.stack.pk).update(
            api={"url": "https://${ip:app}:4030", "auth": "Bearer x", "insecure_tls": True},
            instance_settings=[{"name": "bgp_as", "default": "65000", "label": "AS"}],
        )
        url = reverse("stacks:detail", args=[self.stack.pk])
        response = self.client.get(url)
        connection = response.context["connection"]
        self.assertEqual(
            (connection["url"], connection["auth"], connection["insecure"]),
            ("https://${ip:app}:4030", "Bearer x", True),
        )
        self.assertEqual((connection["settings"], connection["open"]), (1, False))
        self.assertContains(response, '<details class="sf-conn" id="stack-connection">')
        self.assertContains(response, "certificate not checked")
        self.assertContains(response, "Instance settings: 1")
        self.assertContains(response, 'name="api_url"')
        self.assertContains(response, 'name="setting-0-name"')
        # A setting row wrong: the fields open; the line still reads the saved stack.
        data = form_data(name="Demo stack", instance_name="demo", api_url="https://x")
        bad = self.client.post(url, {**data, **settings_post(("1bad", "x", ""))})
        self.assertContains(bad, '<details class="sf-conn" id="stack-connection" open>', 1, 422)
        self.assertEqual(bad.context["connection"]["url"], "https://${ip:app}:4030")
        # An error elsewhere: still folded.
        other = self.client.post(url, {**data, "vendor": ""})
        self.assertIs(other.context["connection"]["open"], False)
        # A request step without an address: the callout line opens it.
        steps = json.dumps([{"type": "http", "name": "Ping", "method": "GET", "path": "/"}])
        nourl = self.client.post(url, {**data, "api_url": "", "steps": steps})
        self.assertIs(nourl.context["form"].connection_has_error, True)
        self.assertIs(nourl.context["connection"]["open"], True)
        # A new stack, and a saved one without an address: open.
        new = self.client.get(reverse("stacks:new"))
        self.assertContains(new, '<details class="sf-conn" id="stack-connection" open>')
        self.assertContains(new, "no API address")
        Stack.objects.filter(pk=self.stack.pk).update(api={})
        self.assertIs(self.client.get(url).context["connection"]["open"], True)

    def test_unsaved_bar_is_written_hidden(self) -> None:
        """The bar stack-form.js shows at the first change: hidden, Save stack posts the form,
        Discard loads the page again."""
        url = reverse("stacks:detail", args=[self.stack.pk])
        for page, path in [(url, url), (reverse("stacks:new"), reverse("stacks:new"))]:
            with self.subTest(page=page):
                response = self.client.get(page)
                bar = '<div class="sf-dirty" id="stack-dirty" role="status" hidden>'
                self.assertContains(response, bar)
                discard = f'<a class="btn btn-ghost btn-sm" href="{path}">Discard</a>'
                self.assertContains(response, discard)
                save = 'type="submit" form="stack-form">Save stack</button></div>'
                self.assertContains(response, save)

    def test_then_per_lab_note_links_the_packs_of_the_stack(self) -> None:
        """Under the sequence: what runs next per lab, with a link to the Packs page filtered
        on the stack and the number of packs with a section for it."""
        pack = pack_service.save_pack(Pack(name="For demo"))
        pack.for_stacks.add(self.stack)
        pack_service.save_pack(Pack(name="For none"))
        response = self.client.get(reverse("stacks:detail", args=[self.stack.pk]))
        self.assertContains(response, 'id="stack-then"')
        self.assertContains(response, "in the order of its Packs tab")
        link = f"{reverse('packs:list')}?stack={self.stack.slug}"
        words = "Packs with a section for Demo stack (1)"
        self.assertContains(response, f'<a href="{link}">{words}</a>')
        new = self.client.get(reverse("stacks:new"))
        self.assertContains(new, 'id="stack-then"')
        self.assertNotContains(new, "Packs with a section for")

    def test_untouched_form_saves_the_same_stack(self) -> None:
        """Posting what the page shows changes no member (the page is a faithful editor)."""
        before = Stack.objects.get(pk=self.stack.pk).members
        data = form_data(name="Demo stack", instance_name="demo")
        self.client.post(reverse("stacks:detail", args=[self.stack.pk]), data, follow=True)
        after = Stack.objects.get(pk=self.stack.pk).members
        self.assertEqual(after, before)

    def test_errors_shown_in_the_callout(self) -> None:
        """A refused definition answers 422, each problem naming its member and setting."""
        data = form_data(name="Demo stack", instance_name="demo", m0_advanced="privileged: true")
        response = self.client.post(reverse("stacks:detail", args=[self.stack.pk]), data)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "The stack was not saved", status_code=422)
        self.assertContains(response, "gives access to the host", status_code=422)
        self.assertContains(response, 'value="nginx:1.29-alpine"', status_code=422)
        self.stack.refresh_from_db()
        self.assertEqual(self.stack.member_keys, ["app", "db"])

    def test_delete_dialog_of_a_template_a_stack_uses(self) -> None:
        """The template dialog explains the lock, has no delete button, and the POST is refused."""
        from apps.catalog.models import Template

        template = Template.objects.get(slug="linux")
        url = reverse("templates:delete", args=[template.pk])
        response = self.client.get(url, **HTMX)
        self.assertContains(response, "the stacks Demo stack")
        self.assertContains(response, "cannot be deleted, only disabled")
        self.assertNotContains(response, "Delete template")
        self.client.post(url, **HTMX)
        self.assertTrue(Template.objects.filter(pk=template.pk).exists())

    def test_disable_enable(self) -> None:
        """Disable hides the stack from the palette; enable shows it again."""
        self.client.post(reverse("stacks:disable", args=[self.stack.pk]))
        self.assertFalse(Stack.objects.get(pk=self.stack.pk).enabled)
        self.client.post(reverse("stacks:enable", args=[self.stack.pk]))
        self.assertTrue(Stack.objects.get(pk=self.stack.pk).enabled)

    def test_delete_dialog_and_delete(self) -> None:
        """The dialog through htmx, the page otherwise; POST deletes an unused stack."""
        url = reverse("stacks:delete", args=[self.stack.pk])
        self.assertContains(self.client.get(url, **HTMX), "stack-delete-modal")
        self.assertContains(self.client.get(url), "<h1>Delete Demo stack?</h1>", html=False)
        self.client.post(url)
        self.assertFalse(Stack.objects.filter(pk=self.stack.pk).exists())

    def test_disable_enable_htmx(self) -> None:
        """From the list through htmx: the groups out of band, a toast, no redirect."""
        url = reverse("stacks:disable", args=[self.stack.pk])
        response = self.client.post(url, HTTP_HX_CURRENT_URL="http://t/templates/?q=demo", **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Stack.objects.get(pk=self.stack.pk).enabled)
        self.assertContains(response, 'id="template-groups" hx-swap-oob="true"')
        self.assertContains(response, "Disabled")
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(notify["message"], "Stack Demo stack disabled")
        self.assertIn("close-modal", json.loads(response["HX-Trigger-After-Settle"]))
        response = self.client.post(reverse("stacks:enable", args=[self.stack.pk]), **HTMX)
        self.assertTrue(Stack.objects.get(pk=self.stack.pk).enabled)
        self.assertEqual(json.loads(response["HX-Trigger"])["notify"]["status"], "success")

    def test_list_buttons_post_through_htmx(self) -> None:
        """The enable switch and the delete dialog of the list post through htmx."""
        response = self.client.get(reverse("templates:list"))
        disable = reverse("stacks:disable", args=[self.stack.pk])
        self.assertContains(response, f'hx-post="{disable}"')
        url = reverse("stacks:delete", args=[self.stack.pk])
        self.assertContains(self.client.get(url, **HTMX), f'hx-post="{url}"')

    def test_disable_from_page(self) -> None:
        """From the stack page: the stack page loads again with a message."""
        page = reverse("stacks:detail", args=[self.stack.pk])
        url = reverse("stacks:disable", args=[self.stack.pk])
        self.assertContains(self.client.get(page), f'hx-post="{url}"')
        response = self.client.post(url, {"from_page": "1"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], page)
        self.assertContains(self.client.get(page), "Stack Demo stack disabled")
        response = self.client.post(url, {"from_page": "1"})
        self.assertRedirects(response, page)

    def test_delete_htmx(self) -> None:
        """Delete from the list: the groups without the stack, a toast, the dialog closed."""
        url = reverse("stacks:delete", args=[self.stack.pk])
        response = self.client.post(url, **HTMX)
        self.assertFalse(Stack.objects.filter(pk=self.stack.pk).exists())
        self.assertContains(response, 'hx-swap-oob="true"')
        self.assertNotContains(response, f'id="stack-{self.stack.pk}"')
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(notify["message"], "Stack Demo stack deleted")

    def test_delete_from_page(self) -> None:
        """The dialog of the stack page: once the stack is deleted, the list loads."""
        url = reverse("stacks:delete", args=[self.stack.pk])
        response = self.client.get(url + "?from=page", **HTMX)
        self.assertContains(response, 'name="from_page"')
        response = self.client.post(url, {"from_page": "1"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], reverse("templates:list"))


class StackReviewTests(TestCase):
    """Review fixes: name collisions, used stacks, search, instance name length, shipped env."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and a stack."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.stack = make_stack()

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def test_slug_collision_is_a_form_error(self) -> None:
        """A name whose slug another stack has answers 422 on the name, not a 500."""
        data = form_data(name="Demo-Stack", instance_name="x")
        response = self.client.post(reverse("stacks:new"), data)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "same short name (demo-stack)", status_code=422)

    def test_delete_refused_while_used(self) -> None:
        """A stack with an instance in a lab is kept, with a message."""
        from apps.labs.models import LabStack
        from apps.labs.tests.helpers import make_host, make_lab

        lab = make_lab(self.admin, make_host(), name="lab1")
        LabStack.objects.create(lab=lab, stack=self.stack, name="demo1")
        url = reverse("stacks:delete", args=[self.stack.pk])
        response = self.client.post(url, follow=True)
        self.assertTrue(Stack.objects.filter(pk=self.stack.pk).exists())
        self.assertContains(response, "is used by 1 lab")
        response = self.client.post(url, **HTMX)
        self.assertTrue(Stack.objects.filter(pk=self.stack.pk).exists())
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(notify["status"], "error")
        self.assertIn("is used by 1 lab", notify["message"])

    def test_search_filters_stacks(self) -> None:
        """The catalog search narrows the Stacks section too, through htmx."""
        response = self.client.get(
            reverse("templates:list"),
            {"q": "collector"},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="template-groups",
        )
        self.assertContains(response, "Prelude Collector")
        self.assertNotContains(response, "Demo stack")
        self.assertContains(response, "Tool port")

    def test_instance_name_at_most_27(self) -> None:
        """A numbered drop must fit the 30 characters of an instance name."""
        stack = Stack(name="Long", instance_name="a" * 28, definition=DEFINITION)
        with self.assertRaises(ValidationError):
            stacks.save_stack(stack)

    def test_wait_for_cycle_refused(self) -> None:
        """a waits for b and b for a: refused, neither would start."""
        health = "advanced: {healthcheck: {test: [CMD, 'true']}}"
        text = (
            f"members:\n  a: {{template: linux, wait_for: [b], {health}}}\n"
            f"  b: {{template: linux, wait_for: [a], {health}}}\n"
        )
        errors = stacks.check_definition(text).errors
        self.assertTrue(any("waits for itself" in e for e in errors), errors)

    def test_shipped_settings(self) -> None:
        """The shipped tools have storage, time zone and a healthcheck (migration 0012)."""
        for stack in Stack.objects.filter(slug__startswith="prelude-"):
            with self.subTest(stack=stack.slug):
                tool = stack.member(stack.web)
                self.assertIn("healthcheck", tool["advanced"])
                self.assertIn("Europe/Paris", tool["env"].values())
                self.assertIn("/app/storage", tool["env"].values())


class StackFormImagesAndForwardsTests(TestCase):
    """The member image is picked in the library; a port forward has three fields (review I)."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, two library images and a stack."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        make_image(repository="nginx", tag="1.29-alpine")
        make_image(repository="postgres", tag="18-alpine")
        cls.stack = make_stack()
        cls.url = reverse("stacks:detail", args=[cls.stack.pk])

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def post(self, **extra):
        """Post the form of the stack with ``extra`` on top."""
        return self.client.post(
            self.url, form_data(name=self.stack.name, instance_name="demo", **extra)
        )

    def test_image_is_a_list_of_the_library(self) -> None:
        """A select with the library images, the current one selected, a link to the Images page."""
        page = self.client.get(self.url)
        self.assertContains(page, '<select class="form-select ns-mono" id="m0_image"', html=False)
        self.assertContains(page, '<option value="nginx:1.29-alpine" selected>')
        self.assertContains(page, "postgres:18-alpine")
        self.assertContains(page, "Add an image")
        self.assertContains(page, reverse("images:list"))
        self.assertNotContains(page, '<input class="form-control ns-mono" id="m0_image"')

    def test_an_image_outside_the_library_is_refused(self) -> None:
        """No free text: a new image the library lacks is a 422 naming it and the Images page."""
        response = self.post(m0_image="evil/thing:1")
        self.assertContains(response, "evil/thing:1 is not in the library", status_code=422)
        self.assertContains(response, "Images page", status_code=422)
        self.assertEqual(
            Stack.objects.get(pk=self.stack.pk).members[0]["image"], "nginx:1.29-alpine"
        )

    def test_an_image_the_stack_already_had_stays_editable(self) -> None:
        """A stack whose image left the library can still be saved with that same image."""
        from apps.catalog.models import Image

        Image.objects.filter(reference="nginx:1.29-alpine").delete()
        page = self.client.get(self.url)
        self.assertContains(page, "nginx:1.29-alpine (not in the library)")
        self.assertEqual(self.post().status_code, 302)
        self.assertEqual(self.post(m0_image="evil/thing:1").status_code, 422)

    def test_template_default_is_allowed(self) -> None:
        """An empty choice means the template default."""
        self.assertEqual(self.post(m0_image="").status_code, 302)
        self.assertFalse(Stack.objects.get(pk=self.stack.pk).members[0]["image"])

    def test_forward_fields_are_three(self) -> None:
        """Port, protocol list and description are separate fields, saved as the definition."""
        data = form_data(name=self.stack.name, instance_name="demo")
        data.pop("m0_fwd")
        data.update(
            m0_fwd_port=["80", "5353"], m0_fwd_proto=["tcp", "udp"], m0_fwd_desc=["HTTP", "DNS"]
        )
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        forwards = Stack.objects.get(pk=self.stack.pk).members[0]["forwards"]
        self.assertEqual(
            forwards,
            [
                {"port": 80, "protocol": "tcp", "description": "HTTP"},
                {"port": 5353, "protocol": "udp", "description": "DNS"},
            ],
        )
        page = self.client.get(self.url)
        self.assertContains(page, 'name="m0_fwd_port" value="5353"')
        self.assertContains(page, '<option value="udp" selected>udp</option>')
        self.assertContains(page, 'name="m0_fwd_desc" value="DNS"')
        self.assertNotContains(page, 'name="m0_fwd" ')

    def test_bad_ports_are_refused(self) -> None:
        """A port that is not a number, or out of range, is refused naming the member."""
        for port in ("abc", "0", "70000"):
            with self.subTest(port=port):
                data = form_data(name=self.stack.name, instance_name="demo")
                data.pop("m0_fwd")
                data.update(m0_fwd_port=[port], m0_fwd_proto=["tcp"], m0_fwd_desc=["x"])
                self.assertEqual(self.client.post(self.url, data).status_code, 422)

    def test_empty_forward_rows_are_dropped_and_the_old_field_still_reads(self) -> None:
        """A blank row is ignored; the one-line form of older callers is understood."""
        data = form_data(name=self.stack.name, instance_name="demo")
        data.pop("m0_fwd")
        data.update(m0_fwd_port=["", "8080"], m0_fwd_proto=["tcp", "tcp"], m0_fwd_desc=["", ""])
        data["m0_fwd"] = ["9090/udp Legacy"]
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        forwards = Stack.objects.get(pk=self.stack.pk).members[0]["forwards"]
        self.assertEqual(
            [(f["port"], f["protocol"]) for f in forwards], [(8080, "tcp"), (9090, "udp")]
        )

    def test_new_member_template_has_the_three_fields(self) -> None:
        """The row the "+ Port forward" button adds has the same three fields."""
        page = self.client.get(self.url)
        self.assertContains(page, 'name="m__i___fwd_port"')
        self.assertContains(page, 'name="m__i___fwd_proto"')
        self.assertContains(page, 'name="m__i___fwd_desc"')
