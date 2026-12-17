"""Library columns and row actions: Used by, Present on, Push to hosts, Delete.

Regression tests: the Library once had no delete, no push to several hosts and
no Used by / Present on columns.
"""

from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.images.services import delete
from apps.catalog.models import Image
from apps.catalog.tests.helpers import make_template
from apps.daemonapi.tests.helpers import stored_image
from apps.daemonapi.tests.test_images import StoreTestCase
from apps.hosts.models import HostImage
from apps.hosts.tests.helpers import enroll, make_host, make_user
from apps.operations.models import Job, Operation

HTMX = {"HTTP_HX_REQUEST": "true"}
LIST_URL = reverse("images:list")


class LibraryActionsTestCase(StoreTestCase):
    """An enrolled host (``self.host``), a second one, an administrator, two stored images."""

    def setUp(self) -> None:
        """Images in the store, a second host, sign in."""
        super().setUp()
        self.other = make_host("lab-host-2")
        enroll(self.other)
        self.admin = make_user("admin")
        self.client.force_login(self.admin)
        self.nginx = stored_image(self.store)
        self.srl = stored_image(
            self.store, "ghcr.io/nokia/srlinux", "25.7.1", image_id="sha256:" + "5a" * 32
        )


class ColumnsTests(LibraryActionsTestCase):
    """Used by counts templates and labs; Present on names the hosts holding a copy."""

    def test_columns(self) -> None:
        """Header, counts, host chips and the disabled delete of a used image."""
        make_template()  # default image ghcr.io/nokia/srlinux:25.7.1
        HostImage.objects.create(host=self.other, image=self.srl, present=True)
        HostImage.objects.create(host=self.host, image=self.srl, present=False)
        response = self.client.get(LIST_URL)
        html = response.content.decode()
        self.assertRegex(
            html, r'<th class="p2-num"><span class="ns-th"><a class="sort"[^>]*>Used by'
        )
        self.assertIn("<th>Present on</th>", html)
        images = {image.reference: image for image in response.context["images"]}
        self.assertEqual(images["ghcr.io/nokia/srlinux:25.7.1"].used_by, 1)
        self.assertEqual(images["ghcr.io/nokia/srlinux:25.7.1"].present_on, ["lab-host-2"])
        self.assertEqual(images["nginx:1.29-alpine"].used_by, 0)
        self.assertEqual(images["nginx:1.29-alpine"].present_on, [])
        self.assertIn('<span class="chip ns-mono">lab-host-2</span>', html)
        self.assertIn("Used by 1 template or lab: cannot be deleted", html)
        self.assertIn(reverse("images:delete", args=[self.nginx.pk]), html)
        self.assertNotIn(reverse("images:delete", args=[self.srl.pk]), html)
        self.assertIn(reverse("images:push", args=[self.srl.pk]), html)

    def test_older_copy_is_not_the_new_copy(self) -> None:
        """Present on is by image id: a host with only the replaced copy is apart."""
        newer = stored_image(self.store, image_id="sha256:" + "6b" * 32, status="pulling")
        self.nginx.supersede(newer)
        HostImage.objects.create(host=self.host, image=self.nginx, present=True)
        HostImage.objects.create(host=self.other, image=self.nginx, present=True)
        HostImage.objects.create(host=self.other, image=newer, present=True)
        response = self.client.get(LIST_URL)
        images = {image.reference: image for image in response.context["images"]}
        live = images["nginx:1.29-alpine"]
        self.assertEqual(live.pk, newer.pk)
        self.assertEqual(live.present_on, ["lab-host-2"])
        self.assertEqual(live.older_on, ["lab-host-1"])
        self.assertIn("lab-host-1 (older copy)</span>", response.content.decode())
        self.assertNotIn('<span class="chip ns-mono">lab-host-1</span>', response.content.decode())


class DeleteTests(LibraryActionsTestCase):
    """Delete: refused while used or on a host, else the rows and archives go."""

    def test_delete_with_older_copies(self) -> None:
        """The live copy and the older copies go, with their archives."""
        newer = stored_image(self.store, image_id="sha256:" + "6b" * 32, status="pulling")
        self.nginx.supersede(newer)
        response = self.client.get(reverse("images:delete", args=[newer.pk]), **HTMX)
        self.assertTemplateUsed(response, "image/delete_modal.html")
        self.assertContains(response, "Delete nginx:1.29-alpine?")
        self.assertContains(response, "with 1 older copy of it")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("images:delete", args=[newer.pk]), **HTMX)
        self.assertEqual(response["HX-Redirect"], LIST_URL + "?tab=library")
        self.assertFalse(Image.objects.filter(reference="nginx:1.29-alpine").exists())
        self.assertFalse((self.store / self.nginx.archive_path).exists())
        self.assertFalse((self.store / newer.archive_path).exists())
        self.assertTrue((self.store / self.srl.archive_path).exists())
        page = self.client.get(LIST_URL)
        self.assertContains(page, "Image nginx:1.29-alpine deleted")

    def test_refused_when_used(self) -> None:
        """A template or a lab naming the reference keeps the image."""
        make_template()
        response = self.client.get(reverse("images:delete", args=[self.srl.pk]), **HTMX)
        self.assertContains(response, "Used by 1 template or lab: cannot be deleted.")
        self.assertNotContains(response, "Delete image</button>")
        response = self.client.post(reverse("images:delete", args=[self.srl.pk]), follow=True)
        self.assertContains(response, "Used by 1 template or lab: cannot be deleted.")
        self.assertTrue(Image.objects.filter(pk=self.srl.pk).exists())

    def test_refused_when_on_a_host(self) -> None:
        """An image on a host must be removed from it first."""
        HostImage.objects.create(host=self.host, image=self.nginx, present=True)
        self.assertEqual(
            delete.refusal(self.nginx),
            "On lab-host-1: remove it from the host first (host page, Images tab).",
        )
        with self.assertRaises(delete.DeleteRefused):
            delete.delete_image(self.nginx)

    def test_refused_during_a_transfer(self) -> None:
        """A queued push keeps the image until it ends."""
        Operation.objects.create(
            kind=Operation.Kind.IMAGE_PUSH, host=self.host, image=self.nginx, user=self.admin
        )
        self.assertIn("is running", delete.refusal(self.nginx))

    def test_failed_pull_row_deleted(self) -> None:
        """A failed pull row (no archive) can be deleted."""
        failed = Image.objects.create(
            repository="alpine", tag="nope", source=Image.Source.REGISTRY, status="failed"
        )
        self.client.post(reverse("images:delete", args=[failed.pk]), **HTMX)
        self.assertFalse(Image.objects.filter(pk=failed.pk).exists())

    def test_full_page_and_roles(self) -> None:
        """A direct visit gets a page; lab users and viewers get 403."""
        page = self.client.get(reverse("images:delete", args=[self.nginx.pk]))
        self.assertTemplateUsed(page, "image/delete.html")
        for role in (Role.LAB_USER, Role.VIEWER):
            self.client.force_login(make_user(f"user-{role}", role))
            for method in ("get", "post"):
                url = reverse("images:delete", args=[self.nginx.pk])
                self.assertEqual(getattr(self.client, method)(url).status_code, 403)
        self.assertTrue(Image.objects.filter(pk=self.nginx.pk).exists())


class PushTests(LibraryActionsTestCase):
    """Push to hosts: one image_push operation per host ticked."""

    def test_dialog_lists_hosts(self) -> None:
        """Hosts with the image are ticked and disabled, hosts without daemon refused."""
        HostImage.objects.create(host=self.other, image=self.nginx, present=True)
        make_host("lab-host-4")
        response = self.client.get(reverse("images:push", args=[self.nginx.pk]), **HTMX)
        self.assertTemplateUsed(response, "image/push_modal.html")
        choices = {choice.host.name: choice for choice in response.context["choices"]}
        self.assertTrue(choices["lab-host-1"].selectable)
        self.assertTrue(choices["lab-host-2"].present)
        self.assertEqual(
            choices["lab-host-4"].refused, "lab-host-4 has no daemon: install it first."
        )
        self.assertContains(response, "940.0\xa0GB free · online")
        self.assertContains(response, "Not present")
        self.assertContains(response, "Present</span>")
        page = self.client.get(reverse("images:push", args=[self.nginx.pk]))
        self.assertTemplateUsed(page, "image/push.html")

    def test_push_to_several_hosts(self) -> None:
        """Two hosts ticked: two operations with an images.ensure job each."""
        url = reverse("images:push", args=[self.srl.pk])
        response = self.client.post(url, {"hosts": [self.host.pk, self.other.pk]}, **HTMX)
        self.assertEqual(response["HX-Redirect"], LIST_URL + "?tab=library")
        operations = Operation.objects.filter(kind=Operation.Kind.IMAGE_PUSH, image=self.srl)
        self.assertEqual({op.host.name for op in operations}, {"lab-host-1", "lab-host-2"})
        self.assertEqual(
            set(Job.objects.filter(operation__in=operations).values_list("type", flat=True)),
            {Job.Type.IMAGES_ENSURE},
        )
        page = self.client.get(LIST_URL)
        self.assertContains(
            page, "Transfer of ghcr.io/nokia/srlinux:25.7.1 queued to lab-host-1, lab-host-2"
        )

    def test_nothing_selected_or_refused(self) -> None:
        """No host ticked, or only a refused one: 422 with the reason, nothing queued."""
        url = reverse("images:push", args=[self.nginx.pk])
        response = self.client.post(url, {}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Select at least one host.", status_code=422)
        bare = make_host("lab-host-4")
        response = self.client.post(url, {"hosts": [bare.pk]}, **HTMX)
        self.assertContains(
            response, "lab-host-4 has no daemon: install it first.", status_code=422
        )
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.IMAGE_PUSH).exists())

    def test_only_ready_live_images(self) -> None:
        """A pulling image cannot be pushed (404)."""
        pulling = Image.objects.create(
            repository="alpine", tag="3", source=Image.Source.REGISTRY, status="pulling"
        )
        self.assertEqual(
            self.client.get(reverse("images:push", args=[pulling.pk]), **HTMX).status_code, 404
        )


class LibraryFollowsChangesTests(LibraryActionsTestCase):
    """The table follows a push until Present on changes, and every table reload brings the
    KPI row and the Library count along.

    Regression: after a push, Present on stayed "none" until a reload and no toast came; after
    an upload or a pull the cards and the Library count kept their old figures.
    """

    def table(self, **params):
        """Reload the table as the poll and the uploader do."""
        return self.client.get(
            LIST_URL, {"tab": "library", **params}, HTTP_HX_TARGET="image-table", **HTMX
        )

    def test_kpis_and_count_out_of_band(self) -> None:
        """A table reload carries the KPI row and the Library count with the new total."""
        response = self.table()
        html = response.content.decode()
        self.assertIn('id="image-kpis" hx-swap-oob="true"', html)
        self.assertIn('<span class="cnt" id="image-count" hx-swap-oob="true">2</span>', html)
        stored_image(self.store, "alpine", "3", image_id="sha256:" + "7c" * 32)
        html = self.table().content.decode()
        self.assertIn('<span class="cnt" id="image-count" hx-swap-oob="true">3</span>', html)
        self.assertIn('<div class="k">Images</div><div class="n">3</div>', html)

    def test_full_page_has_no_out_of_band_parts(self) -> None:
        """The page itself renders the KPI row once, in place."""
        html = self.client.get(LIST_URL).content.decode()
        self.assertEqual(html.count('id="image-kpis"'), 1)
        self.assertNotIn("hx-swap-oob", html)

    def test_polls_during_a_push_then_toasts(self) -> None:
        """A push to an online host keeps the table polling; its end is toasted once."""
        self.host.status = "online"
        self.host.save(update_fields=["status"])
        push = Operation.objects.create(
            kind=Operation.Kind.IMAGE_PUSH, host=self.host, image=self.nginx, user=self.admin
        )
        response = self.table()
        self.assertTrue(response.context["has_pushing"])
        self.assertContains(response, 'hx-trigger="every 3s"')
        since = response.context["rendered_at"]
        HostImage.objects.create(host=self.host, image=self.nginx, present=True)
        push.finish(Operation.Status.SUCCEEDED, "sent")
        poll = self.table(since=since)
        self.assertFalse(poll.context["has_pushing"])
        self.assertNotContains(poll, 'hx-trigger="every 3s"')
        self.assertContains(poll, '<span class="chip ns-mono">lab-host-1</span>')
        self.assertIn("nginx:1.29-alpine is present on lab-host-1.", poll["HX-Trigger"])

    def test_push_to_an_offline_host_not_followed(self) -> None:
        """A push waiting for an offline host does not keep the table polling."""
        self.other.status = "offline"
        self.other.save(update_fields=["status"])
        Operation.objects.create(
            kind=Operation.Kind.IMAGE_PUSH, host=self.other, image=self.nginx, user=self.admin
        )
        self.assertFalse(self.table().context["has_pushing"])
