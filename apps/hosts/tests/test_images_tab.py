"""Images tab of the host page: the library compared with the host, push and remove."""

import json

from apps.accounts.roles import Role
from apps.catalog.models import Image
from apps.daemonapi.tests.helpers import stored_image
from apps.daemonapi.tests.test_images import StoreTestCase
from apps.hosts.models import HostImage
from apps.hosts.tests.helpers import HTMX, make_host, make_user
from apps.operations.models import Job, Operation

TAB = {**HTMX, "HTTP_HX_TARGET": "tab-content"}
ROWS = {**HTMX, "HTTP_HX_TARGET": "host-images"}


class ImagesTabTests(StoreTestCase):
    """The tab lists the live library images and says which are on the host."""

    def setUp(self) -> None:
        """Two images, one on the host, an older copy on the host; an administrator."""
        super().setUp()
        self.admin = make_user("admin")
        self.client.force_login(self.admin)
        self.nginx = stored_image(self.store)
        self.srl = stored_image(
            self.store, "ghcr.io/nokia/srlinux", "25.7.1", image_id="sha256:" + "5a" * 32
        )
        self.old = stored_image(self.store, "alpine", "3", image_id="sha256:" + "3c" * 32)
        newer = stored_image(
            self.store, "alpine", "3", image_id="sha256:" + "4d" * 32, status="pulling"
        )
        self.old.supersede(newer)
        HostImage.objects.create(host=self.host, image=self.nginx, present=True)
        HostImage.objects.create(host=self.host, image=self.old, present=True)
        self.url = f"/hosts/{self.host.pk}/"

    def references(self, response) -> list[str]:
        """Return the references of the rows, in order."""
        return [row.image.reference for row in response.context["image_rows"]]

    def test_tab(self) -> None:
        """Present, missing and older copy rows; the count on the tab; the free disk."""
        page = self.client.get(self.url, {"tab": "images"})
        self.assertTemplateUsed(page, "host/partials/tab_images.html")
        self.assertContains(
            page, 'Images <span class="cnt" id="host-image-count">1 / 3</span>', html=False
        )
        self.assertEqual(
            self.references(page),
            ["alpine:3", "alpine:3", "ghcr.io/nokia/srlinux:25.7.1", "nginx:1.29-alpine"],
        )
        self.assertContains(page, "Older copy")
        self.assertContains(page, "Present", count=2)
        self.assertContains(page, "Missing")
        self.assertContains(page, "940 GB")
        self.assertContains(page, f"/hosts/{self.host.pk}/images/{self.srl.pk}/push")
        self.assertContains(page, f"/hosts/{self.host.pk}/images/{self.nginx.pk}/remove")
        self.assertContains(page, f"/hosts/{self.host.pk}/images/{self.old.pk}/remove")
        self.assertNotContains(page, f"/hosts/{self.host.pk}/images/{self.old.pk}/push")
        fragment = self.client.get(self.url, {"tab": "images"}, **TAB)
        self.assertTemplateNotUsed(fragment, "base.html")
        self.assertContains(fragment, "nginx:1.29-alpine")

    def test_filters(self) -> None:
        """Search and the All / On this host / Missing filter, as rows for HTMX."""
        rows = self.client.get(self.url, {"tab": "images", "show": "missing"}, **ROWS)
        self.assertTemplateUsed(rows, "host/partials/image_rows.html")
        self.assertTemplateNotUsed(rows, "host/partials/tab_images.html")
        self.assertEqual(self.references(rows), ["alpine:3", "ghcr.io/nokia/srlinux:25.7.1"])
        rows = self.client.get(self.url, {"tab": "images", "show": "present"}, **ROWS)
        self.assertEqual(self.references(rows), ["alpine:3", "nginx:1.29-alpine"])
        rows = self.client.get(self.url, {"tab": "images", "q": "srl"}, **ROWS)
        self.assertEqual(self.references(rows), ["ghcr.io/nokia/srlinux:25.7.1"])
        rows = self.client.get(self.url, {"tab": "images", "q": "nothing"}, **ROWS)
        self.assertContains(rows, "No image matches")
        page = self.client.get(self.url, {"tab": "images", "show": "bogus"})
        self.assertEqual(len(page.context["image_rows"]), 4)

    def test_vendor_and_os(self) -> None:
        """Vendor and OS / model columns, and a filter on each."""
        page = self.client.get(self.url, {"tab": "images"})
        self.assertContains(page, "<th>Image</th><th>Vendor</th><th>OS / model</th>")
        self.assertIn("Nokia", page.context["vendor_choices"])
        self.assertIn("SR Linux", page.context["os_choices"])
        rows = self.client.get(self.url, {"tab": "images", "vendor": "Nokia"}, **ROWS)
        self.assertEqual(self.references(rows), ["ghcr.io/nokia/srlinux:25.7.1"])
        rows = self.client.get(self.url, {"tab": "images", "os": "nginx"}, **ROWS)
        self.assertEqual(self.references(rows), ["nginx:1.29-alpine"])
        both = {"tab": "images", "vendor": "Nokia", "os": "nginx"}
        self.assertContains(self.client.get(self.url, both, **ROWS), "No image matches")

    def test_rows_carry_the_tab_count(self) -> None:
        """The rows poll brings the tab count out of band: it follows a push (B4-4)."""
        oob = '<span class="cnt" id="host-image-count" hx-swap-oob="true">{}</span>'
        rows = self.client.get(self.url, {"tab": "images"}, **ROWS)
        self.assertContains(rows, oob.format("1 / 3"), html=False)
        HostImage.objects.create(host=self.host, image=self.srl, present=True)
        rows = self.client.get(self.url, {"tab": "images"}, **ROWS)
        self.assertContains(rows, oob.format("2 / 3"), html=False)
        page = self.client.get(self.url, {"tab": "images"})
        self.assertNotContains(page, "hx-swap-oob")

    def test_transfer_in_progress(self) -> None:
        """A queued push shows as Sending, without actions, and the rows poll."""
        self.client.post(f"/hosts/{self.host.pk}/images/{self.srl.pk}/push", **HTMX)
        page = self.client.get(self.url, {"tab": "images"})
        self.assertContains(page, "Sending")
        self.assertContains(page, 'hx-trigger="every 3s"')
        self.assertNotContains(page, f"/hosts/{self.host.pk}/images/{self.srl.pk}/push")

    def test_empty_library(self) -> None:
        """No image: an empty state."""
        HostImage.objects.all().delete()
        Image.objects.filter(superseded_by__isnull=False).delete()
        Image.objects.all().delete()
        page = self.client.get(self.url, {"tab": "images"})
        self.assertContains(page, "The library is empty")

    def test_push(self) -> None:
        """The modal, then the push: an operation, a message, back to the tab."""
        url = f"/hosts/{self.host.pk}/images/{self.srl.pk}/push"
        modal = self.client.get(url, **HTMX)
        self.assertTemplateUsed(modal, "host/image_push_modal.html")
        self.assertContains(modal, "Free space checked first")
        self.assertRedirects(
            self.client.get(url), f"{self.url}?tab=images", fetch_redirect_response=False
        )
        response = self.client.post(
            url, HTTP_HX_CURRENT_URL=f"http://t{self.url}?tab=images&q=srlinux", **HTMX
        )
        self.assertNotIn("HX-Redirect", response)
        self.assertContains(response, 'id="host-images" hx-swap-oob="true"')
        self.assertContains(response, 'id="host-image-count" hx-swap-oob="true"')
        self.assertContains(response, "Sending")
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(
            notify["message"], "Transfer of ghcr.io/nokia/srlinux:25.7.1 to lab-host-1 queued"
        )
        operation = Operation.objects.get()
        self.assertEqual(operation.kind, Operation.Kind.IMAGE_PUSH)
        self.assertEqual(operation.user, self.admin)
        self.assertEqual(operation.jobs.get().type, Job.Type.IMAGES_ENSURE)
        plain = self.client.post(url)
        self.assertRedirects(plain, f"{self.url}?tab=images", fetch_redirect_response=False)

    def test_push_refused(self) -> None:
        """Not enough free disk: the modal says why, the button is off, POST gives 422."""
        self.host.facts = {**self.host.facts, "disk_free_bytes": 10}
        self.host.save()
        url = f"/hosts/{self.host.pk}/images/{self.srl.pk}/push"
        modal = self.client.get(url, **HTMX)
        self.assertContains(modal, "does not fit on lab-host-1")
        self.assertContains(modal, "disabled")
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post(url, **HTMX)
        self.assertEqual(response.status_code, 422)
        response = self.client.post(url)
        self.assertRedirects(response, f"{self.url}?tab=images", fetch_redirect_response=False)
        self.assertFalse(Operation.objects.exists())

    def test_remove(self) -> None:
        """The modal, then the removal (full page path)."""
        url = f"/hosts/{self.host.pk}/images/{self.nginx.pk}/remove"
        modal = self.client.get(url, **HTMX)
        self.assertTemplateUsed(modal, "host/image_remove_modal.html")
        self.assertContains(modal, "It stays in the library")
        response = self.client.post(url)
        self.assertRedirects(response, f"{self.url}?tab=images", fetch_redirect_response=False)
        operation = Operation.objects.get()
        self.assertEqual(operation.kind, Operation.Kind.IMAGE_REMOVE)
        self.assertEqual(operation.image, self.nginx)

    def test_not_found(self) -> None:
        """An image that is not ready, an unknown image or host: 404."""
        pulling = Image.objects.create(
            repository="redis", tag="8", source=Image.Source.REGISTRY, status="pulling"
        )
        for url in (
            f"/hosts/{self.host.pk}/images/{pulling.pk}/push",
            f"/hosts/{self.host.pk}/images/999999/push",
            f"/hosts/999999/images/{self.srl.pk}/remove",
        ):
            with self.subTest(url=url), self.assertLogs("django.request", level="WARNING"):
                self.assertEqual(self.client.post(url).status_code, 404)

    def test_no_actions_without_daemon(self) -> None:
        """A host whose daemon is revoked lists images without actions."""
        credential = self.host.daemon_credential
        credential.revoked_at = credential.issued_at
        credential.save()
        page = self.client.get(self.url, {"tab": "images"})
        self.assertNotContains(page, "/push")
        self.assertNotContains(page, "/remove")

    def test_other_roles(self) -> None:
        """Lab users and viewers get 403 on the actions."""
        other = make_host("lab-host-2")
        for role in (Role.LAB_USER, Role.VIEWER):
            self.client.force_login(make_user(f"u-{role}", role))
            for action in ("push", "remove"):
                url = f"/hosts/{other.pk}/images/{self.srl.pk}/{action}"
                for method in ("get", "post"):
                    with (
                        self.subTest(role=role, url=url, method=method),
                        self.assertLogs("django.request", level="WARNING"),
                    ):
                        self.assertEqual(getattr(self.client, method)(url).status_code, 403)
        self.assertFalse(Operation.objects.exists())
