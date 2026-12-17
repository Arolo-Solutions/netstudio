"""Tests of the pull dialog views: both HTMX and full-page paths.

Registry calls go to a mocked transport; the Celery task is not sent (on-commit callbacks are
captured).
"""

from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.images.services import registry as client
from apps.catalog.models import DOCKER_HUB_URL, Image, Registry
from apps.catalog.tests.images.factories import make_image, make_registry, make_user
from apps.catalog.tests.images.test_browse import private_registry

HTMX = {"HTTP_HX_REQUEST": "true"}
PULL_URL = reverse("images:pull")
REPOS_URL = reverse("images:pull_repositories")
TAGS_URL = reverse("images:pull_tags")
REGISTRY_URL = reverse("images:pull_registry")


class PullViewTestCase(TestCase):
    """An administrator, Docker Hub and a private registry with a catalog."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Users and registries."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.hub = Registry.objects.get(url=DOCKER_HUB_URL)
        cls.private = make_registry(
            "Arolo",
            "registry.example.com",
            auth=Registry.Auth.BASIC,
            username="pull",
            secret="s3cret",
        )

    def setUp(self) -> None:
        """Sign in, mock the registry, clear the browse cache."""
        cache.clear()
        self.client.force_login(self.admin)
        tags = {"vendors/ceos": ["4.35.0F", "4.34.2F"], "library/nginx": ["latest", "1.29-alpine"]}
        patcher = mock.patch.object(
            client, "TRANSPORT", private_registry(tags=tags, anonymous_ok=True)
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class PermissionTests(PullViewTestCase):
    """Only administrators reach the pull views."""

    def test_non_admins_refused(self) -> None:
        """Lab users and viewers get 403 on every pull URL, HTMX or not."""
        for role in (Role.LAB_USER, Role.VIEWER):
            self.client.force_login(make_user(f"user-{role}", role))
            for url in (PULL_URL, REPOS_URL, TAGS_URL, REGISTRY_URL):
                for headers in ({}, HTMX):
                    with self.subTest(role=role, url=url, htmx=bool(headers)):
                        self.assertEqual(self.client.get(url, **headers).status_code, 403)
            response = self.client.post(PULL_URL, {"registry": self.hub.pk})
            self.assertEqual(response.status_code, 403)

    def test_anonymous_redirected(self) -> None:
        """Signed out: the login page."""
        self.client.logout()
        response = self.client.get(PULL_URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])


class DialogTests(PullViewTestCase):
    """The dialog and its fragments."""

    def test_reference_copy_button(self) -> None:
        """The Reference box has a copy button."""
        response = self.client.get(
            TAGS_URL, {"registry": self.private.pk, "repository": "vendors/ceos"}, **HTMX
        )
        self.assertContains(response, 'data-copy="registry.example.com/vendors/ceos:4.35.0F"')

    def test_another_repository_does_not_keep_the_tag(self) -> None:
        """A click on another image of the list: the tag of the previous one is not carried over
        (it was inserted in the new list and kept, so the tag never changed)."""
        first = self.client.get(
            TAGS_URL, {"registry": self.private.pk, "repository": "vendors/ceos"}, **HTMX
        )
        self.assertContains(first, '<option value="4.35.0F" selected>')
        scope = first.context["tag_for"]
        self.assertEqual(scope, f"{self.private.pk}|vendors/ceos")
        again = self.client.get(
            TAGS_URL,
            {
                "registry": self.private.pk,
                "repository": "vendors/ceos",
                "tag": "4.34.2F",
                "tag_for": scope,
            },
            **HTMX,
        )
        self.assertContains(again, '<option value="4.34.2F" selected>')
        other = self.client.get(
            TAGS_URL,
            {
                "registry": self.private.pk,
                "repository": "library/nginx",
                "tag": "4.34.2F",
                "tag_for": scope,
            },
            **HTMX,
        )
        self.assertContains(other, '<option value="latest" selected>')
        self.assertNotContains(other, "4.34.2F")
        self.assertContains(
            other, f'name="tag_for" id="pull-tag-for" value="{self.private.pk}|library/nginx"'
        )

    def test_a_folder_is_not_a_repository(self) -> None:
        """``vendors/`` narrows the repository search: the tag panel waits for a pick instead of
        asking the registry for the tags of a folder (and showing its HTTP 400)."""
        seen: list = []
        with mock.patch.object(client, "TRANSPORT", private_registry(seen=seen)):
            response = self.client.get(
                TAGS_URL, {"registry": self.private.pk, "repository": "vendors/"}, **HTMX
            )
            page = self.client.get(PULL_URL + f"?registry={self.private.pk}&repository=vendors/")
        self.assertNotContains(response, "answered HTTP")
        self.assertNotContains(page, "answered HTTP")
        self.assertFalse([r for r in seen if r.url.path.endswith("/tags/list")])

    def test_page_with_values(self) -> None:
        """Full page: the lists are rendered from the query string."""
        query = f"?registry={self.private.pk}&repository=vendors/ceos"
        response = self.client.get(PULL_URL + query)
        self.assertTemplateUsed(response, "image/pull.html")
        self.assertContains(response, 'data-repo="vendors/ceos"')
        self.assertContains(response, '<option value="4.35.0F" selected>')
        self.assertContains(response, "<code>registry.example.com/vendors/ceos:4.35.0F</code>")

    def test_repositories_fragment(self) -> None:
        """The repository list of a registry catalog."""
        response = self.client.get(
            REPOS_URL, {"registry": self.private.pk, "repository": "crpd"}, **HTMX
        )
        self.assertTemplateUsed(response, "image/partials/pull_repositories.html")
        self.assertContains(response, 'data-repo="vendors/crpd"')
        self.assertNotContains(response, "vendors/ceos")

    def test_another_registry_empties_the_repository_and_the_tag(self) -> None:
        """The server draws the repository field and the tag panel again for the registry
        alone: what was typed for the previous registry is left out."""
        response = self.client.get(
            REGISTRY_URL,
            {"registry": self.private.pk, "repository": "nginx", "tag": "1.29-alpine"},
            **HTMX,
        )
        self.assertTemplateUsed(response, "image/partials/pull_registry.html")
        self.assertContains(response, 'id="pull-repository" value=""')
        # The repositories of the new registry (its catalog, by folder).
        self.assertContains(response, 'data-repo="vendors')
        self.assertContains(response, '<div id="pull-tag-panel" hx-swap-oob="true"')
        self.assertContains(response, "Pick a repository to see its tags.")
        self.assertNotContains(response, "nginx")
        dialog = self.client.get(PULL_URL, **HTMX)
        self.assertContains(dialog, f'hx-get="{REGISTRY_URL}" hx-include="this"')
        self.assertNotContains(dialog, "change from:#pull-registry")

    def test_tags_fragment(self) -> None:
        """Tags of the repository, the library copy flagged, the reference shown."""
        make_image("nginx", "1.29-alpine", registry=self.hub)
        response = self.client.get(
            TAGS_URL, {"registry": self.hub.pk, "repository": "nginx", "tag": "1.29-alpine"}, **HTMX
        )
        self.assertTemplateUsed(response, "image/partials/pull_tags.html")
        self.assertContains(response, '<option value="latest">latest</option>')
        self.assertContains(response, "1.29-alpine (in the library)")
        self.assertContains(response, "<code>docker.io/library/nginx:1.29-alpine</code>")
        self.assertContains(response, "a copy is in the library")

    def test_tags_of_typed_reference(self) -> None:
        """A full reference picks its registry; an undeclared host is explained."""
        response = self.client.get(
            TAGS_URL,
            {"registry": self.hub.pk, "repository": "registry.example.com/vendors/ceos"},
            **HTMX,
        )
        self.assertContains(response, "<code>registry.example.com/vendors/ceos:4.35.0F</code>")
        response = self.client.get(TAGS_URL, {"repository": "quay.io/x/y"}, **HTMX)
        self.assertContains(response, "No registry quay.io is declared")

    def test_typed_full_reference_shows_target(self) -> None:
        """Typing a full reference (no pick) shows its tags, registry and stored name."""
        response = self.client.get(
            TAGS_URL,
            {
                "registry": self.private.pk,
                "repository": "docker.io/library/nginx:1.29-alpine",
                "typed": "1",
            },
            **HTMX,
        )
        self.assertContains(response, '<option value="1.29-alpine" selected>')
        self.assertContains(response, "<code>docker.io/library/nginx:1.29-alpine</code>")
        self.assertContains(response, "<dd>Docker Hub</dd>")
        self.assertContains(response, "<code>nginx:1.29-alpine</code>")
        self.assertNotContains(response, "Pick a repository to see its tags.")

    def test_typed_name_waits_for_a_pick(self) -> None:
        """A plain name being typed is a search: no tag lookup, the panel asks for a pick."""
        response = self.client.get(
            TAGS_URL,
            {"registry": self.private.pk, "repository": "vendors/no", "typed": "1"},
            **HTMX,
        )
        self.assertContains(response, "Pick a repository to see its tags.")
        self.assertNotContains(response, "No repository vendors/no")

    def test_dialog_follows_typing(self) -> None:
        """The dialog refreshes the tag panel while the repository field is typed in."""
        response = self.client.get(PULL_URL, **HTMX)
        self.assertContains(response, 'hx-vals=\'{"typed": "1"}\'')
        self.assertContains(response, 'hx-trigger="input delay:400ms from:#pull-repository"')

    def test_tags_unknown_repository(self) -> None:
        """A repository the registry does not know: a message and a tag field to type."""
        response = self.client.get(
            TAGS_URL, {"registry": self.private.pk, "repository": "vendors/none"}, **HTMX
        )
        self.assertContains(response, "No repository vendors/none in Arolo.")
        self.assertContains(response, 'type="text" name="tag"')

    def test_fragments_redirect_without_htmx(self) -> None:
        """Opened directly, a fragment URL goes to the pull page with the same values."""
        response = self.client.get(REPOS_URL, {"registry": self.hub.pk, "repository": "nginx"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], f"{PULL_URL}?registry={self.hub.pk}&repository=nginx&tag="
        )


class StartPullTests(PullViewTestCase):
    """POST: the pull is queued, errors come back with status 422."""

    def post(self, headers: dict, **data):
        """Post the dialog, capturing the on-commit task call."""
        values = {"registry": self.hub.pk, "repository": "", "tag": "", **data}
        with (
            mock.patch("apps.catalog.images.tasks.pull_image.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(PULL_URL, values, **headers)
        return response, delay

    def test_start_htmx(self) -> None:
        """HTMX: the image is pulling, the task queued, the page goes to the library."""
        response, delay = self.post(HTMX, repository="nginx", tag="1.29-alpine")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["HX-Redirect"], reverse("images:list") + "?tab=library")
        image = Image.objects.get(reference="nginx:1.29-alpine")
        self.assertEqual(image.status, Image.Status.PULLING)
        self.assertEqual(image.added_by, self.admin)
        delay.assert_called_once_with(image.pk)
        page = self.client.get(reverse("images:list"))
        self.assertContains(page, "Pull started: nginx:1.29-alpine")
        self.assertContains(page, "Pulling")
        self.assertContains(page, 'hx-trigger="every 3s"')

    def test_start_full_page(self) -> None:
        """Without htmx: a redirect to the library."""
        response, delay = self.post({}, repository="registry.example.com/vendors/ceos:4.35.0F")
        self.assertRedirects(response, reverse("images:list") + "?tab=library")
        image = Image.objects.get()
        self.assertEqual(image.registry, self.private)
        self.assertEqual(image.reference, "registry.example.com/vendors/ceos:4.35.0F")

    def test_invalid_htmx(self) -> None:
        """Missing tag: the dialog again, 422, the error under the tag."""
        response, delay = self.post(HTMX, repository="nginx")
        self.assertEqual(response.status_code, 422)
        self.assertTemplateUsed(response, "image/pull_modal.html")
        self.assertContains(response, "Choose a tag.", status_code=422)
        delay.assert_not_called()
        self.assertFalse(Image.objects.exists())

    def test_failed_registry_refused(self) -> None:
        """A pull from a registry whose last test failed is refused on the registry field."""
        Registry.objects.filter(pk=self.private.pk).update(last_test_ok=False)
        response, delay = self.post(
            HTMX, registry=self.private.pk, repository="vendors/ceos", tag="4.35.0F"
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Arolo failed its last connection test", status_code=422)
        delay.assert_not_called()

    def test_invalid_full_page(self) -> None:
        """Undeclared registry, full page: 422 with the error."""
        response, _ = self.post({}, repository="quay.io/team/app:1")
        self.assertEqual(response.status_code, 422)
        self.assertTemplateUsed(response, "image/pull.html")
        self.assertContains(response, "No registry quay.io is declared", status_code=422)

    def test_already_pulling(self) -> None:
        """A second pull of a reference still pulling is refused on the repository field."""
        self.post(HTMX, repository="nginx", tag="latest")
        response, delay = self.post(HTMX, repository="nginx", tag="latest")
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "nginx:latest is already being pulled.", status_code=422)
        delay.assert_not_called()


class LibraryTableTests(PullViewTestCase):
    """The library shows pulls in progress and failed pulls."""

    def test_failed_pull_shows_its_reason(self) -> None:
        """A failed pull shows its message; no polling without a running pull."""
        make_image(
            "nginx",
            "nope",
            status=Image.Status.FAILED,
            registry=self.hub,
            status_message="Tag nope not found in library/nginx on Docker Hub.",
        )
        response = self.client.get(reverse("images:list"), HTTP_HX_TARGET="image-table", **HTMX)
        self.assertContains(response, "Tag nope not found in library/nginx on Docker Hub.")
        self.assertNotContains(response, "every 3s")

    def test_pull_progress_shown(self) -> None:
        """A pull shows the bytes written so far; a pull again also a percent of the library
        copy."""
        make_image("alpine", "3", status=Image.Status.PULLING, registry=self.hub, size_bytes=0)
        make_image(
            "busybox", "1", status=Image.Status.PULLING, registry=self.hub, size_bytes=3 * 1024**2
        )
        make_image("nginx", "latest", registry=self.hub, size_bytes=100 * 1024**2)
        make_image(
            "nginx",
            "latest",
            status=Image.Status.PULLING,
            registry=self.hub,
            size_bytes=40 * 1024**2,
        )
        response = self.client.get(reverse("images:list"), HTTP_HX_TARGET="image-table", **HTMX)
        self.assertContains(response, "Starting the pull")
        self.assertContains(response, "3.0\xa0MB so far")
        self.assertContains(response, "40.0\xa0MB of about 100.0\xa0MB (40%)")
        self.assertContains(response, 'max="100" value="40"')
