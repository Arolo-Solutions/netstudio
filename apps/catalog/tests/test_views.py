"""Tests of the catalog pages.

Each view through the HTMX and the full-page paths, the permission matrix, and the rule that
a license file is never rendered back.
"""

import json
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Template
from apps.catalog.services import templates
from apps.catalog.tests.helpers import EmptyCatalogTestCase, form_data, make_template
from apps.catalog.tests.images.factories import make_image, make_user

HTMX = {"HTTP_HX_REQUEST": "true"}
LIST_URL = reverse("templates:list")


def triggers(response, header: str = "HX-Trigger") -> dict:
    """Return the events of ``header``."""
    return json.loads(response[header])


class PermissionTests(TestCase):
    """Only administrators reach the catalog pages and actions."""

    @classmethod
    def setUpTestData(cls) -> None:
        """One user per role and a template."""
        cls.others = [make_user("lab", Role.LAB_USER), make_user("viewer", Role.VIEWER)]
        cls.template = make_template()

    def urls(self) -> list[tuple[str, str]]:
        """Every (method, URL) of the app."""
        pk = self.template.pk
        return [
            ("get", LIST_URL),
            ("get", reverse("templates:new")),
            ("post", reverse("templates:new")),
            ("get", reverse("templates:detail", args=[pk])),
            ("post", reverse("templates:detail", args=[pk])),
            ("post", reverse("templates:refill")),
            ("post", reverse("templates:refill", args=[pk])),
            ("get", reverse("templates:disable", args=[pk])),
            ("post", reverse("templates:disable", args=[pk])),
            ("post", reverse("templates:enable", args=[pk])),
            ("get", reverse("templates:delete", args=[pk])),
            ("post", reverse("templates:delete", args=[pk])),
        ]

    def test_anonymous_redirected(self) -> None:
        """Anonymous users go to the login page; HTMX gets ``HX-Redirect``."""
        for method, url in self.urls():
            with self.subTest(method=method, url=url):
                response = getattr(self.client, method)(url)
                self.assertEqual(response.status_code, 302)
                response = getattr(self.client, method)(url, **HTMX)
                self.assertIn("HX-Redirect", response)

    def test_other_roles_refused(self) -> None:
        """Lab users and viewers get a 403 and change nothing."""
        for user in self.others:
            self.client.force_login(user)
            for method, url in self.urls():
                with self.subTest(user=user.username, method=method, url=url):
                    self.assertEqual(getattr(self.client, method)(url).status_code, 403)
        self.assertTrue(Template.objects.get(pk=self.template.pk).enabled)


class AdminTestCase(EmptyCatalogTestCase):
    """Signed in as an administrator, with images in the library."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and the images of the templates."""
        super().setUpTestData()
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        make_image("ghcr.io/nokia/srlinux", "25.7.1")
        make_image("nginx", "1.29-alpine")

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)


class ListViewTests(AdminTestCase):
    """The Templates page."""

    def test_empty(self) -> None:
        """No template yet: the empty state and the New template button."""
        response = self.client.get(LIST_URL)
        self.assertContains(response, "No templates yet")
        self.assertContains(response, reverse("templates:new"))

    def test_groups(self) -> None:
        """Templates under their category with image, interfaces, resources, forwards."""
        make_template()
        make_template("Web server", "app", "linux", "nginx:1.29-alpine", cpu="0.5", memory_mb=256)
        response = self.client.get(LIST_URL)
        self.assertEqual(response["Vary"], "HX-Request, Cookie")
        for text in ("Routers", "Firewalls", "Apps", "Nokia SR Linux", "e1-{n}", "× 32"):
            self.assertContains(response, text)
        self.assertContains(response, "2 vCPU · 4 GB")
        self.assertContains(response, "0.5 vCPU · 0.25 GB")
        self.assertContains(response, '<span class="chip ns-mono">22/tcp</span>', html=True)
        self.assertContains(response, "No template in this category.")

    def test_image_wraps_at_separators(self) -> None:
        """The image reference wraps after "/" and ":" only, never a few characters per line."""
        make_template(default_image="ghcr.io/nokia/srlinux:25.7.1")
        response = self.client.get(LIST_URL)
        self.assertContains(response, "ghcr.io/<wbr>nokia/<wbr>srlinux:<wbr>25.7.1")
        self.assertNotContains(response, "ct-break")

    def test_filter_htmx(self) -> None:
        """The toolbar reloads only the groups."""
        make_template()
        make_template("Web server", "app", "linux", "nginx:1.29-alpine", vendor="Generic")
        response = self.client.get(
            LIST_URL, {"vendor": "Generic"}, HTTP_HX_TARGET="template-groups", **HTMX
        )
        self.assertNotContains(response, "page-head")
        self.assertContains(response, "Web server")
        self.assertNotContains(response, "Nokia SR Linux")
        response = self.client.get(LIST_URL, {"q": "zzz"}, HTTP_HX_TARGET="template-groups", **HTMX)
        self.assertContains(response, "No template matches")

    def test_disabled_row(self) -> None:
        """A disabled template shows its badge and an Enable action."""
        template = make_template(enabled=False)
        response = self.client.get(LIST_URL)
        self.assertContains(response, "badge--gray")
        self.assertContains(response, reverse("templates:enable", args=[template.pk]))
        self.assertNotContains(response, reverse("templates:disable", args=[template.pk]))


class CreateViewTests(AdminTestCase):
    """New template."""

    def test_get(self) -> None:
        """The empty form proposes the SSH service and lists the library images."""
        response = self.client.get(reverse("templates:new"))
        self.assertContains(response, "New template")
        self.assertContains(response, 'name="svc_port" value="22"')
        self.assertContains(response, "nginx:1.29-alpine")
        self.assertContains(response, 'enctype="multipart/form-data"')

    def test_get_refill(self) -> None:
        """The page posts the kind and category changes to the refill view."""
        response = self.client.get(reverse("templates:new"))
        self.assertContains(response, f'hx-post="{reverse("templates:refill")}"')
        self.assertContains(response, '<input type="hidden" name="kind_before" value="">')
        self.assertContains(response, 'name="touched" value=""')
        self.assertContains(response, "js/template-form.js")
        self.assertNotContains(response, "category-defaults")

    def test_post_valid(self) -> None:
        """Saved, then the template page with a message."""
        response = self.client.post(reverse("templates:new"), form_data(), follow=True)
        template = Template.objects.get()
        self.assertRedirects(response, reverse("templates:detail", args=[template.pk]))
        self.assertContains(response, "Template Nokia SR Linux saved")
        self.assertEqual(template.updated_by, self.admin)
        self.assertContains(response, "Last change by admin")

    def test_post_invalid(self) -> None:
        """422 with the callout and the error under the pattern."""
        response = self.client.post(
            reverse("templates:new"),
            form_data(if_pattern="port", env_key=["1BAD"], env_value=["x"]),
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "The template was not saved", status_code=422)
        self.assertContains(response, "2 fields need a fix", status_code=422)
        self.assertContains(response, "must contain {n}", status_code=422)
        self.assertContains(response, 'value="1BAD"', status_code=422)
        self.assertFalse(Template.objects.exists())


class DetailViewTests(AdminTestCase):
    """The template page."""

    def test_get(self) -> None:
        """Filled form, palette preview, usage and actions."""
        template = make_template(env=({"key": "CLAB_MGMT_PASSTHROUGH", "value": "false"},))
        response = self.client.get(reverse("templates:detail", args=[template.pk]))
        self.assertContains(response, "Template · used by 0 labs")
        self.assertContains(response, 'value="CLAB_MGMT_PASSTHROUGH"')
        self.assertContains(response, "Preview in the palette")
        self.assertContains(response, "Shown under Routers in the studio.")
        self.assertContains(
            response, reverse("templates:disable", args=[template.pk]) + "?from=page"
        )
        self.assertContains(
            response, reverse("templates:delete", args=[template.pk]) + "?from=page"
        )

    def test_tabs_and_head(self) -> None:
        """The head shows the essentials as chips; the fields
        are in four tabs of the one form, the services counted on theirs."""
        template = make_template()
        response = self.client.get(reverse("templates:detail", args=[template.pk]))
        self.assertContains(response, '<div class="ct-meta">')
        self.assertContains(response, f"{template.interface_name(1)} to ")
        self.assertContains(response, "data-page-tabs", count=1)
        for name in ("general", "image", "access", "config"):
            self.assertContains(response, f'data-tab-target="{name}"')
            self.assertContains(response, f'data-tab="{name}"')
        rows = template.services.count()
        self.assertContains(response, f'Access and services <span class="cnt">{rows}</span>')

    def test_error_tabs_marked_by_the_server(self) -> None:
        """A refused save marks the tabs with an error and opens the first one."""
        template = make_template()
        data = form_data(cpu="0", fwd_port=["x"], fwd_protocol=["tcp"], fwd_description=[""])
        response = self.client.post(reverse("templates:detail", args=[template.pk]), data)
        self.assertContains(response, 'data-first-tab="image"', status_code=response.status_code)
        page = response.content.decode()
        self.assertIn('class="tab has-error" data-tab-target="image"', page)
        self.assertIn('class="tab has-error" data-tab-target="access"', page)
        self.assertIn('class="tab" data-tab-target="general"', page)
        clean = self.client.get(reverse("templates:detail", args=[template.pk])).content.decode()
        self.assertIn('data-first-tab=""', clean)
        self.assertNotIn("has-error", clean)

    def test_post(self) -> None:
        """Saving replaces the rows."""
        template = make_template()
        data = form_data(fwd_port=["22", "57400"], fwd_protocol=["tcp", "tcp"])
        data["fwd_description"] = ["SSH", "gNMI"]
        response = self.client.post(reverse("templates:detail", args=[template.pk]), data)
        self.assertRedirects(response, reverse("templates:detail", args=[template.pk]))
        self.assertEqual([str(f) for f in template.port_forwards.all()], ["22/tcp", "57400/tcp"])

    def test_template_without_image(self) -> None:
        """A template with no image yet (licensed routers ship so) says how to get one, on its
        page and in the list; it saves without an image."""
        template = make_template("Arista cEOS", kind="arista_ceos", default_image="")
        url = reverse("templates:detail", args=[template.pk])
        response = self.client.get(url)
        self.assertContains(response, 'id="template-no-image"')
        self.assertContains(response, "Its image needs an account with the vendor")
        self.assertContains(response, "then choose it here as the default image")
        self.assertContains(response, f'href="{reverse("images:list")}"')
        self.assertContains(response, '<span class="badge--amber">No image yet</span>', html=True)
        self.assertContains(response, "Nokia · no image yet")
        data = form_data(name="Arista cEOS", kind="arista_ceos", default_image="")
        response = self.client.post(url, data)
        self.assertRedirects(response, url)
        template.refresh_from_db()
        self.assertEqual(template.default_image, "")
        self.assertFalse(template.images.exists())
        listed = self.client.get(reverse("templates:list"))
        self.assertContains(listed, "No image yet")
        # Choosing an image takes the callout away.
        self.client.post(url, form_data(name="Arista cEOS", kind="arista_ceos"))
        self.assertNotContains(self.client.get(url), 'id="template-no-image"')

    def test_generic_vm_without_image_is_built_not_licensed(self) -> None:
        """A generic VM image comes from a free cloud image: no vendor account."""
        template = make_template("Our VM", kind="generic_vm", default_image="")
        response = self.client.get(reverse("templates:detail", args=[template.pk]))
        self.assertContains(response, 'id="template-no-image"')
        self.assertContains(response, "built from a Linux cloud image, a free download")
        self.assertNotContains(response, "account with the vendor")

    def test_post_services(self) -> None:
        """The services posted replace the template ones, with their enable commands."""
        template = make_template()
        data = form_data(fwd_port=[], fwd_protocol=[], fwd_description=[])
        data.update(
            svc_present="1",
            svc_service=["ssh", "snmp"],
            svc_port=["22", "161"],
            svc_protocol=["tcp", "udp"],
            svc_default_on=["yes", "no"],
            svc_enable=["", "snmp-server community public ro"],
        )
        response = self.client.post(reverse("templates:detail", args=[template.pk]), data)
        self.assertRedirects(response, reverse("templates:detail", args=[template.pk]))
        self.assertEqual(
            list(template.services.values_list("service", "port", "protocol", "default_on")),
            [("ssh", 22, "tcp", True), ("snmp", 161, "udp", False)],
        )
        page = self.client.get(reverse("templates:detail", args=[template.pk]))
        self.assertContains(page, "snmp-server community public ro")

    def test_post_without_the_services_keeps_them(self) -> None:
        """A page older than the services (no ``svc_present``) keeps them; an emptied list
        posted with ``svc_present`` deletes them."""
        template = make_template(port_forwards=())
        template.services.create(service="ssh", port=22)
        url = reverse("templates:detail", args=[template.pk])
        data = form_data(fwd_port=[], fwd_protocol=[], fwd_description=[])
        self.assertRedirects(self.client.post(url, data), url)
        self.assertEqual(template.services.count(), 1)
        self.assertRedirects(self.client.post(url, {**data, "svc_present": "1"}), url)
        self.assertEqual(template.services.count(), 0)

    def test_forward_on_a_service_port_is_refused(self) -> None:
        """A free forward on the port of a service is flagged on its row (422)."""
        template = make_template(port_forwards=())
        data = form_data(fwd_port=["22"], fwd_protocol=["tcp"], fwd_description=["dup"])
        data.update(
            svc_present="1",
            svc_service=["ssh"],
            svc_port=["22"],
            svc_protocol=["tcp"],
            svc_default_on=["yes"],
            svc_enable=[""],
        )
        response = self.client.post(reverse("templates:detail", args=[template.pk]), data)
        self.assertContains(
            response, "A management service above already forwards this port.", status_code=422
        )

    def test_usage_long_lab_names(self) -> None:
        """Each lab of the Usage card on its own line, with its full name on hover."""
        template = make_template()
        name = "a" * 28 + "-long-lab-name-for-the-usage-card-x"
        used = templates.Usage(labs=[name, "fw-policy"], nodes=3)
        with mock.patch.object(templates, "usage", return_value=used):
            response = self.client.get(reverse("templates:detail", args=[template.pk]))
        self.assertContains(
            response, f'<span class="ns-mono" title="{name}">{name}</span>', html=True
        )
        self.assertContains(response, '<dd class="ct-usage-labs">')

    def test_stale_page_does_not_overwrite(self) -> None:
        """A save made from a page opened before another save is refused, then allowed."""
        template = make_template()
        url = reverse("templates:detail", args=[template.pk])
        seen = self.client.get(url).context["form"]["seen"].value()
        self.assertEqual(seen, template.updated_at.isoformat())
        self.assertEqual(self.client.post(url, form_data(seen=seen, cpu="4")).status_code, 302)
        response = self.client.post(url, form_data(seen=seen, if_max="20"))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "after this page opened", status_code=422)
        self.assertNotContains(response, "field needs a fix", status_code=422)
        template.refresh_from_db()
        self.assertEqual((template.cpu, template.if_max), (4, 32))
        newer = response.context["form"]["seen"].value()
        self.assertEqual(newer, template.updated_at.isoformat())
        self.assertEqual(self.client.post(url, form_data(seen=newer, if_max="20")).status_code, 302)
        template.refresh_from_db()
        self.assertEqual(template.if_max, 20)

    def test_license_never_rendered(self) -> None:
        """Neither the license nor its ciphertext appear in the page."""
        template = make_template()
        template.set_license("SECRET-LICENSE-BODY", "fgt.lic")
        template.save()
        response = self.client.get(reverse("templates:detail", args=[template.pk]))
        self.assertContains(response, "fgt.lic · stored encrypted")
        self.assertNotContains(response, "SECRET-LICENSE-BODY")
        self.assertNotContains(response, template.license_encrypted)

    def test_not_found(self) -> None:
        """Unknown id: 404."""
        self.assertEqual(self.client.get(reverse("templates:detail", args=[999])).status_code, 404)


class ActionTests(AdminTestCase):
    """Disable, enable, delete, from the list (htmx) and from the page."""

    def setUp(self) -> None:
        """Sign in and create a template."""
        super().setUp()
        self.template = make_template()

    def test_disable_modal(self) -> None:
        """HTMX gets the dialog, a direct GET the confirmation page."""
        url = reverse("templates:disable", args=[self.template.pk])
        response = self.client.get(url, **HTMX)
        self.assertContains(response, "Disable Nokia SR Linux?")
        self.assertContains(response, "ns-modal")
        self.assertContains(response, "hx-post")
        response = self.client.get(url)
        self.assertContains(response, "page-head")

    def test_disable_htmx(self) -> None:
        """Refreshed groups out of band, toast, dialog closed."""
        url = reverse("templates:disable", args=[self.template.pk])
        response = self.client.post(url, HTTP_HX_CURRENT_URL="http://t/templates/?q=nokia", **HTMX)
        self.template.refresh_from_db()
        self.assertFalse(self.template.enabled)
        self.assertContains(response, 'hx-swap-oob="true"')
        self.assertContains(response, "Disabled")
        self.assertEqual(
            triggers(response)["notify"]["message"], "Template Nokia SR Linux disabled"
        )
        self.assertIn("close-modal", triggers(response, "HX-Trigger-After-Settle"))

    def test_disable_from_page(self) -> None:
        """From the template page: the template page loads again with a message."""
        url = reverse("templates:disable", args=[self.template.pk])
        response = self.client.get(url + "?from=page", **HTMX)
        self.assertContains(response, 'name="from_page"')
        self.assertContains(response, f'hx-post="{url}"')
        response = self.client.post(url, {"from_page": "1"})
        self.assertRedirects(response, reverse("templates:detail", args=[self.template.pk]))
        response = self.client.post(url, {"from_page": "1"}, **HTMX)
        self.assertEqual(
            response["HX-Redirect"], reverse("templates:detail", args=[self.template.pk])
        )

    def test_enable(self) -> None:
        """Enable without htmx: back to the list."""
        templates.set_enabled(self.template, False)
        response = self.client.post(reverse("templates:enable", args=[self.template.pk]))
        self.assertRedirects(response, LIST_URL)
        self.template.refresh_from_db()
        self.assertTrue(self.template.enabled)

    def test_delete(self) -> None:
        """Delete through htmx; the image stays."""
        url = reverse("templates:delete", args=[self.template.pk])
        self.assertContains(self.client.get(url, **HTMX), "stays in the image library")
        response = self.client.post(url, **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "success")
        self.assertFalse(Template.objects.exists())

    def test_delete_from_page(self) -> None:
        """From the template page, a delete goes back to the list."""
        url = reverse("templates:delete", args=[self.template.pk])
        response = self.client.post(url, {"from_page": "1"})
        self.assertRedirects(response, LIST_URL)

    def test_delete_used(self) -> None:
        """A used template: no delete button in the dialog, the POST is refused."""
        used = templates.Usage(labs=["evpn-fabric", "fw-policy"], nodes=3)
        url = reverse("templates:delete", args=[self.template.pk])
        with mock.patch.object(templates, "usage", return_value=used):
            response = self.client.get(url, **HTMX)
            self.assertContains(response, "cannot be deleted, only disabled")
            self.assertNotContains(response, "Delete template")
            response = self.client.post(url, **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "error")
        self.assertTrue(Template.objects.exists())


class MovedUrlTests(TestCase):
    """The page URLs of before 2026-11-12 (``/catalog/...``) redirect for good."""

    def setUp(self) -> None:
        """Signed in: an anonymous user goes to the login page first."""
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))

    def test_anonymous_signs_in_first(self) -> None:
        """The login page comes back to the old URL, which redirects."""
        self.client.logout()
        response = self.client.get("/catalog/new")
        self.assertEqual(response.status_code, 302)
        self.assertIn("next=/catalog/new", response["Location"])

    def test_reads_get_a_301(self) -> None:
        """Each old page gives its new address, query string kept."""
        cases = {
            "/catalog/": "/templates/",
            "/catalog/?q=nokia": "/templates/?q=nokia",
            "/catalog/new": "/templates/new",
            "/catalog/12/": "/templates/12/",
            "/catalog/stacks/new": "/stacks/new",
            "/catalog/stacks/3/": "/stacks/3/",
        }
        for old, new in cases.items():
            with self.subTest(old=old):
                response = self.client.get(old)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], new)

    def test_posts_get_a_308(self) -> None:
        """A form posted to an old URL keeps its method and body (308)."""
        response = self.client.post("/catalog/12/disable")
        self.assertEqual(response.status_code, 308)
        self.assertEqual(response["Location"], "/templates/12/disable")

    def test_new_urls(self) -> None:
        """The pages answer under /templates/ and /stacks/."""
        self.assertEqual(reverse("templates:detail", args=[12]), "/templates/12/")
        self.assertEqual(reverse("stacks:detail", args=[3]), "/stacks/3/")
