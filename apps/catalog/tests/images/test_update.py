"""Tests of the update check and "Pull again".

The registry is an ``httpx.MockTransport`` (no test reaches the network); pulls run
with the fake skopeo on ``PATH`` (``FakeSkopeoMixin``). Tasks are called directly.
"""

import hashlib
from unittest import mock

import httpx
from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.images.services import pull, update
from apps.catalog.images.services import registry as client
from apps.catalog.images.services.reference import PullTarget
from apps.catalog.images.tasks import check_image_updates_all
from apps.catalog.models import DOCKER_HUB_URL, Image, Registry
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_image, make_registry, make_user
from apps.catalog.tests.images.test_pull import FakeSkopeoMixin
from apps.labs.models import Lab
from apps.labs.tests.helpers import make_host, make_lab, make_node

REALM = "https://auth.example.com/token"
HTMX = {"HTTP_HX_REQUEST": "true"}
OLD = "sha256:" + "0d" * 32
NEW = "sha256:" + "e4" * 32
UPLOAD_ID = "sha256:" + "b" * 64


def manifest_registry(digests: dict[str, str], seen: list | None = None, header: bool = True):
    """A Bearer registry (anonymous tokens) that answers the manifests of ``digests``
    (``path:tag`` -> digest), with ``Docker-Content-Digest`` unless ``header`` is False."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if str(request.url).startswith(REALM):
            return httpx.Response(200, json={"token": "good"})
        if request.headers.get("Authorization") != "Bearer good":
            path = request.url.path.removeprefix("/v2/").split("/manifests/")[0]
            challenge = f'Bearer realm="{REALM}",service="registry",scope="repository:{path}:pull"'
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        path, _, tag = request.url.path.removeprefix("/v2/").partition("/manifests/")
        digest = digests.get(f"{path}:{tag}")
        if digest is None:
            return httpx.Response(404, json={"errors": [{"code": "MANIFEST_UNKNOWN"}]})
        headers = {"Docker-Content-Digest": digest} if header else {}
        body = b"" if request.method == "HEAD" else b'{"schemaVersion": 2}'
        return httpx.Response(200, headers=headers, content=body)

    return httpx.MockTransport(handler)


class UpdateTestCase(TestCase):
    """Docker Hub, a private registry and images pulled from them."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Registries and images."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.hub = Registry.objects.get(url=DOCKER_HUB_URL)
        cls.private = make_registry("Arolo", "registry.example.com")
        cls.nginx = make_image(registry=cls.hub, manifest_digest=OLD, remote_digest=OLD)
        cls.ceos = make_image(
            "registry.example.com/vendors/ceos",
            "4.35.0F",
            registry=cls.private,
            manifest_digest=OLD,
            image_id="sha256:" + "c3" * 32,
        )

    def registry(self, digests: dict[str, str], **kwargs):
        """Route registry calls to ``manifest_registry(digests)``."""
        return mock.patch.object(client, "TRANSPORT", manifest_registry(digests, **kwargs))


class RemoteDigestTests(UpdateTestCase):
    """``fetch_remote_digest``: HEAD on the manifest, top-level digest."""

    def test_head_with_index_types(self) -> None:
        """One HEAD after the token, asking for the index and list types first."""
        seen: list[httpx.Request] = []
        with self.registry({"library/nginx:1.29-alpine": NEW}, seen=seen):
            digest = update.fetch_remote_digest(PullTarget.from_image(self.nginx))
        self.assertEqual(digest, NEW)
        manifest_calls = [r for r in seen if "/manifests/" in r.url.path]
        self.assertTrue(all(r.method == "HEAD" for r in manifest_calls))
        self.assertEqual(
            str(manifest_calls[-1].url),
            f"https://{DOCKER_HUB_URL}/v2/library/nginx/manifests/1.29-alpine",
        )
        accept = manifest_calls[-1].headers["Accept"]
        self.assertTrue(accept.startswith("application/vnd.oci.image.index.v1+json"))
        self.assertIn("application/vnd.docker.distribution.manifest.list.v2+json", accept)

    def test_without_header_hashes_the_body(self) -> None:
        """No ``Docker-Content-Digest``: a GET, and the sha256 of the manifest body."""
        with self.registry({"vendors/ceos:4.35.0F": NEW}, header=False):
            digest = update.fetch_remote_digest(PullTarget.from_image(self.ceos))
        expected = "sha256:" + hashlib.sha256(b'{"schemaVersion": 2}').hexdigest()
        self.assertEqual(digest, expected)

    def test_errors(self) -> None:
        """Missing tag, refusal, rate limit, no connection: a message for the library."""
        target = PullTarget.from_image(self.ceos)
        with self.registry({}), self.assertRaisesMessage(update.CheckError, "Tag 4.35.0F not"):
            update.fetch_remote_digest(target)
        cases = {
            403: "Arolo requires credentials for vendors/ceos: add them to the registry.",
            429: "Arolo is limiting requests (HTTP 429), try again later.",
            500: "Arolo has a server error (HTTP 500), try again later.",
            418: "Arolo answered HTTP 418. Test the registry connection, then try again.",
        }
        for status, message in cases.items():
            transport = httpx.MockTransport(lambda r, s=status: httpx.Response(s))
            with (
                self.subTest(status=status),
                mock.patch.object(client, "TRANSPORT", transport),
                self.assertRaisesMessage(update.CheckError, message),
            ):
                update.fetch_remote_digest(target)

        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        with (
            mock.patch.object(client, "TRANSPORT", httpx.MockTransport(refuse)),
            self.assertRaisesMessage(update.CheckError, "Cannot connect to Arolo."),
        ):
            update.fetch_remote_digest(target)

    def test_bad_request_explained(self) -> None:
        """Harbor answers 400 to a repository without project: the GET gives its reason.

        Regression: the toast said only "Arolo answered HTTP 400."
        """
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.method)
            if request.method == "HEAD":
                return httpx.Response(400)
            body = {"errors": [{"code": "BAD_REQUEST", "message": "invalid repository name"}]}
            return httpx.Response(400, json=body)

        with (
            mock.patch.object(client, "TRANSPORT", httpx.MockTransport(handler)),
            self.assertRaises(update.CheckError) as raised,
        ):
            update.fetch_remote_digest(PullTarget.from_image(self.ceos))
        self.assertEqual(seen, ["HEAD", "GET"])
        self.assertEqual(
            str(raised.exception),
            "Arolo refused the repository name vendors/ceos (invalid repository name). "
            "Check that the image exists under this name in Arolo.",
        )


class CheckTests(UpdateTestCase):
    """``check_image`` and the daily task compare digests and record the result."""

    def test_same_digest_up_to_date(self) -> None:
        """The tag did not move: no update, digest and date recorded."""
        with self.registry({"library/nginx:1.29-alpine": OLD}):
            result = update.check_image(self.nginx)
        self.assertTrue(result.ok)
        self.assertFalse(result.update_available)
        self.nginx.refresh_from_db()
        self.assertFalse(self.nginx.update_available)
        self.assertEqual(self.nginx.remote_digest, OLD)
        self.assertIsNotNone(self.nginx.checked_at)

    def test_moved_tag_update_available(self) -> None:
        """The tag moved: update available, the registry digest recorded."""
        with self.registry({"library/nginx:1.29-alpine": NEW}):
            result = update.check_image(self.nginx)
        self.assertTrue(result.update_available)
        self.nginx.refresh_from_db()
        self.assertTrue(self.nginx.update_available)
        self.assertEqual(self.nginx.remote_digest, NEW)
        self.assertEqual(self.nginx.manifest_digest, OLD)

    def test_moved_back_clears_the_flag(self) -> None:
        """A tag moved back to the library copy: the flag goes away."""
        Image.objects.filter(pk=self.nginx.pk).update(update_available=True, remote_digest=NEW)
        self.nginx.refresh_from_db()
        with self.registry({"library/nginx:1.29-alpine": OLD}):
            update.check_image(self.nginx)
        self.nginx.refresh_from_db()
        self.assertFalse(self.nginx.update_available)

    def test_failed_check_keeps_the_last_state(self) -> None:
        """A registry that does not answer changes nothing on the image."""
        Image.objects.filter(pk=self.nginx.pk).update(update_available=True, remote_digest=NEW)
        self.nginx.refresh_from_db()
        with self.registry({}):
            result = update.check_image(self.nginx)
        self.assertFalse(result.ok)
        self.assertIn("not found", result.message)
        self.nginx.refresh_from_db()
        self.assertTrue(self.nginx.update_available)
        self.assertEqual(self.nginx.remote_digest, NEW)
        self.assertIsNone(self.nginx.checked_at)

    def test_no_recorded_digest_is_not_an_update(self) -> None:
        """A copy without ``manifest_digest`` cannot be compared: no update claimed."""
        Image.objects.filter(pk=self.nginx.pk).update(manifest_digest="")
        self.nginx.refresh_from_db()
        with self.registry({"library/nginx:1.29-alpine": NEW}):
            result = update.check_image(self.nginx)
        self.assertTrue(result.ok)
        self.assertFalse(result.update_available)

    def test_not_checkable(self) -> None:
        """Uploads, superseded copies, pulls in progress and deleted registries are skipped."""
        upload = make_image("ceos", "4.34", source=Image.Source.UPLOAD, image_id=UPLOAD_ID)
        orphan = make_image("busybox", "1", registry=None, image_id="sha256:" + "d" * 64)
        pulling = make_image("alpine", "3", registry=self.hub, status=Image.Status.PULLING)
        newer = make_image(registry=self.hub, status=Image.Status.PULLING, image_id=NEW)
        self.nginx.supersede(newer)
        for image in (upload, orphan, pulling, self.nginx):
            with self.subTest(image=image.reference), self.registry({}, seen=(seen := [])):
                result = update.check_image(image)
                self.assertFalse(result.ok)
                self.assertEqual(seen, [])
        self.assertEqual(
            set(update.checkable_images()), {newer, self.ceos}, "only live ready registry images"
        )

    def test_daily_task(self) -> None:
        """Every checkable image is checked; the counts say what happened."""
        make_image("ceos", "4.34", source=Image.Source.UPLOAD, image_id=UPLOAD_ID)
        with self.registry({"library/nginx:1.29-alpine": NEW}):
            counts = check_image_updates_all()
        self.assertEqual(counts, {"checked": 1, "updates": 1, "failed": 1})
        self.assertEqual(
            set(Image.objects.filter(update_available=True)), {self.nginx}, "ceos not found"
        )

    def test_daily_task_scheduled(self) -> None:
        """Celery beat runs the task once a day."""
        entry = settings.CELERY_BEAT_SCHEDULE["check-image-updates"]
        self.assertEqual(entry["task"], check_image_updates_all.name)
        self.assertEqual(check_image_updates_all.name, "apps.images.tasks.check_image_updates_all")


class RepullTests(FakeSkopeoMixin, TestCase):
    """Pull again: a new copy supersedes the live one."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and Docker Hub."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.hub = Registry.objects.get(url=DOCKER_HUB_URL)

    def pulled(self, digest: str, config: str = "v1") -> Image:
        """Pull nginx:1.29-alpine with the fake skopeo; return the live copy."""
        target = PullTarget.build(self.hub, "nginx", "1.29-alpine")
        with self.captureOnCommitCallbacks():
            image = pull.start_pull(target, self.admin)
        with self.env(digest=digest, config=config):
            return pull.run_pull(image.pk)

    def test_repull_supersedes_the_live_copy(self) -> None:
        """Moved tag: checked, pulled again, the new copy is live, the old one superseded."""
        old = self.pulled(OLD)
        with mock.patch.object(
            client, "TRANSPORT", manifest_registry({"library/nginx:1.29-alpine": NEW})
        ):
            self.assertTrue(update.check_image(old).update_available)
        with self.captureOnCommitCallbacks() as callbacks:
            queued = update.start_repull(old, self.admin)
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(queued.status, Image.Status.PULLING)
        with self.env(digest=NEW, config="v2"):
            new = pull.run_pull(queued.pk)
        old.refresh_from_db()
        self.assertEqual(old.superseded_by, new)
        self.assertEqual(new.status, Image.Status.READY)
        self.assertEqual(new.manifest_digest, NEW)
        self.assertFalse(new.update_available)
        self.assertNotEqual(new.image_id, old.image_id)
        self.assertEqual(list(Image.objects.live().filter(reference=old.reference)), [new])
        self.assertTrue((self.store / old.archive_path).exists(), "old copy kept for labs")

    def test_repull_same_image_keeps_the_copy(self) -> None:
        """The registry gives the same image: the new row is dropped, the flag cleared."""
        live = self.pulled(OLD)
        Image.objects.filter(pk=live.pk).update(update_available=True, remote_digest=NEW)
        live.refresh_from_db()
        with self.captureOnCommitCallbacks():
            queued = update.start_repull(live, self.admin)
        with self.env(digest=NEW, config="v1"):
            kept = pull.run_pull(queued.pk)
        self.assertEqual(kept.pk, live.pk)
        self.assertFalse(Image.objects.filter(pk=queued.pk).exists())
        kept.refresh_from_db()
        self.assertFalse(kept.update_available)
        self.assertEqual(kept.manifest_digest, NEW)

    def test_repull_refused(self) -> None:
        """Uploads and deleted registries cannot be pulled again; a running pull blocks one."""
        upload = make_image("ceos", "4.34", source=Image.Source.UPLOAD)
        orphan = make_image("busybox", "1", registry=None, image_id="sha256:" + "d" * 64)
        for image in (upload, orphan):
            with self.subTest(image=image.reference), self.assertRaises(update.RepullError):
                update.start_repull(image, self.admin)
        live = self.pulled(OLD)
        with self.captureOnCommitCallbacks():
            update.start_repull(live, self.admin)
        with self.assertRaises(pull.PullInProgress):
            update.start_repull(live, self.admin)


class UsageTests(TestCase):
    """``usage``: templates and labs naming a reference, deployed labs among them."""

    def test_usage(self) -> None:
        """Default image, allowed image and lab nodes count once per template or lab."""
        reference = "ghcr.io/nokia/srlinux:25.7.1"
        make_template()
        make_template("Other", default_image="ghcr.io/nokia/srlinux:25.3", images=(reference,))
        template = make_template("Unrelated", default_image="ghcr.io/nokia/srlinux:24.10")
        owner = make_user("owner", Role.LAB_USER)
        host = make_host()
        running = make_lab(owner, host, "running")
        make_node(running, template, "a", image_reference=reference)
        make_node(running, template, "b", image_reference=reference)
        make_node(make_lab(owner, host, "draft"), template, "a", image_reference=reference)
        make_node(make_lab(owner, host, "other"), template, "a")
        Lab.objects.filter(pk=running.pk).update(state=Lab.State.RUNNING)
        self.assertEqual(
            update.usage(reference), update.Usage(templates=2, labs=2, deployed_labs=1)
        )
        self.assertEqual(update.usage("nothing:1"), update.Usage())


class ViewTests(UpdateTestCase):
    """Check button, "Pull again" dialog and the library table (both HTMX and full page)."""

    def setUp(self) -> None:
        """Sign in as an administrator."""
        self.client.force_login(self.admin)

    def test_non_admins_refused(self) -> None:
        """Lab users and viewers get 403."""
        self.client.force_login(make_user("viewer", Role.VIEWER))
        check = reverse("images:check", args=[self.nginx.pk])
        repull = reverse("images:repull", args=[self.nginx.pk])
        self.assertEqual(self.client.post(check, **HTMX).status_code, 403)
        self.assertEqual(self.client.get(repull, **HTMX).status_code, 403)
        self.assertEqual(self.client.post(repull).status_code, 403)

    def test_check_htmx(self) -> None:
        """HTMX: the table with the toolbar filters kept, and a toast."""
        url = reverse("images:check", args=[self.nginx.pk])
        with self.registry({"library/nginx:1.29-alpine": NEW}):
            response = self.client.post(
                url, **HTMX, HTTP_HX_CURRENT_URL="http://x/images/?tab=library&q=nginx"
            )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "image/partials/table.html")
        self.assertContains(response, "Update available")
        self.assertNotContains(response, "vendors/ceos", msg_prefix="search filter kept")
        self.assertIn("update available in the registry", response["HX-Trigger"])
        self.assertContains(response, reverse("images:repull", args=[self.nginx.pk]))
        # The KPI row follows the check out of band (follow-up B4-11).
        html = response.content.decode()
        self.assertIn('id="image-kpis" hx-swap-oob="true"', html)
        self.assertRegex(
            html, r'kpi--amber"><div><div class="k">Updates available</div><div class="n">1<'
        )

    def test_check_failed_htmx(self) -> None:
        """A failed check: error toast."""
        url = reverse("images:check", args=[self.ceos.pk])
        with self.registry({}):
            response = self.client.post(url, **HTMX)
        self.assertIn('"status": "error"', response["HX-Trigger"])
        self.assertIn("Tag 4.35.0F not found", response["HX-Trigger"])

    def test_check_full_page(self) -> None:
        """Without htmx: a message and the Library tab."""
        url = reverse("images:check", args=[self.nginx.pk])
        with self.registry({"library/nginx:1.29-alpine": OLD}):
            response = self.client.post(url, follow=True)
        self.assertRedirects(response, reverse("images:list") + "?tab=library")
        self.assertContains(response, "up to date with the registry")

    def test_check_get_not_allowed(self) -> None:
        """The check is a POST."""
        self.assertEqual(self.client.get(reverse("images:check", args=[1])).status_code, 405)

    def test_table_actions(self) -> None:
        """Pull again on an image with an update, Check elsewhere, nothing on uploads."""
        Image.objects.filter(pk=self.nginx.pk).update(update_available=True, remote_digest=NEW)
        upload = make_image("ceos", "4.34", source=Image.Source.UPLOAD, image_id=UPLOAD_ID)
        response = self.client.get(reverse("images:list"))
        self.assertContains(response, reverse("images:repull", args=[self.nginx.pk]))
        self.assertNotContains(response, reverse("images:check", args=[self.nginx.pk]))
        self.assertContains(response, reverse("images:check", args=[self.ceos.pk]))
        self.assertNotContains(response, reverse("images:check", args=[upload.pk]))
        self.assertNotContains(response, reverse("images:repull", args=[upload.pk]))

    def test_repull_dialog_htmx(self) -> None:
        """The modal: digests in the library and the registry, usage, the Pull again button."""
        Image.objects.filter(pk=self.nginx.pk).update(
            update_available=True, remote_digest=NEW, checked_at=timezone.now()
        )
        response = self.client.get(reverse("images:repull", args=[self.nginx.pk]), **HTMX)
        self.assertTemplateUsed(response, "image/repull_modal.html")
        self.assertContains(response, "Pull nginx:1.29-alpine again?")
        self.assertContains(response, "points to a newer image in the registry")
        self.assertContains(response, "sha256:0d0d0d0d0d0d")
        self.assertContains(response, "sha256:e4e4e4e4e4e4")
        self.assertContains(response, "no template and no lab")
        self.assertContains(response, ">Pull again</button>")
        self.assertIn("HX-Request", response["Vary"])

    def test_repull_dialog_labels_each_hash(self) -> None:
        """The image id of the library row shows, and each digest says what it is.

        Regression: the dialog showed the manifest digest as "In the library", unlabelled,
        while the library row shows the image id: two hashes for the same image.
        """
        Image.objects.filter(pk=self.nginx.pk).update(remote_digest=NEW, checked_at=timezone.now())
        response = self.client.get(reverse("images:repull", args=[self.nginx.pk]), **HTMX)
        html = response.content.decode()
        self.assertIn(f"image id <code>{self.nginx.short_id}</code>", html)
        self.assertIn(f"manifest digest <code>{self.nginx.short_manifest_digest}</code>", html)
        self.assertIn("<dt>In the registry</dt><dd>manifest digest <code>sha256:", html)

    def test_repull_dialog_full_page(self) -> None:
        """Opened directly: the page with the same content."""
        response = self.client.get(reverse("images:repull", args=[self.nginx.pk]))
        self.assertTemplateUsed(response, "image/repull.html")
        self.assertContains(response, "Pull nginx:1.29-alpine again?")
        self.assertContains(response, "not checked yet")

    def test_repull_dialog_deleted_registry(self) -> None:
        """No registry any more: the reason, no Pull again button."""
        orphan = make_image("busybox", "1", registry=None, image_id="sha256:" + "d" * 64)
        response = self.client.get(reverse("images:repull", args=[orphan.pk]), **HTMX)
        self.assertContains(response, "The registry of this image was deleted")
        self.assertNotContains(response, ">Pull again</button>")

    def test_repull_post_htmx(self) -> None:
        """HTMX: the pull is queued and htmx reloads the library."""
        url = reverse("images:repull", args=[self.nginx.pk])
        with self.captureOnCommitCallbacks() as callbacks:
            response = self.client.post(url, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["HX-Redirect"], reverse("images:list") + "?tab=library")
        self.assertEqual(len(callbacks), 1)
        self.assertTrue(
            Image.objects.filter(reference="nginx:1.29-alpine", status="pulling").exists()
        )

    def test_repull_post_full_page(self) -> None:
        """Without htmx: redirect with a message."""
        url = reverse("images:repull", args=[self.nginx.pk])
        with self.captureOnCommitCallbacks():
            response = self.client.post(url, follow=True)
        self.assertRedirects(response, reverse("images:list") + "?tab=library")
        self.assertContains(response, "Pull started: nginx:1.29-alpine")

    def test_repull_post_refused(self) -> None:
        """Running pull or deleted registry: 409 with an error toast (htmx), message otherwise."""
        make_image(registry=self.hub, status=Image.Status.PULLING, image_id="")
        url = reverse("images:repull", args=[self.nginx.pk])
        response = self.client.post(url, **HTMX)
        self.assertEqual(response.status_code, 409)
        self.assertIn("already being pulled", response["HX-Trigger"])
        orphan = make_image("busybox", "1", registry=None, image_id="sha256:" + "d" * 64)
        response = self.client.post(reverse("images:repull", args=[orphan.pk]), follow=True)
        self.assertContains(response, "can be pulled again")
