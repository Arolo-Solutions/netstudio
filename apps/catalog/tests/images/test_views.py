"""Tests of the Images page and the Registries tab.

Each view through both the HTMX and the full-page paths, the permission matrix, and the rule
that a registry secret is never rendered back. Registry calls go to a mocked
transport (``httpx.MockTransport``).
"""

import json
from unittest import mock

import httpx
from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.images.services import registry as client
from apps.catalog.models import DOCKER_HUB_URL, Image, Registry
from apps.catalog.tests.images.factories import make_image, make_registry, make_user

HTMX = {"HTTP_HX_REQUEST": "true"}
LIST_URL = reverse("images:list")


def ok_transport() -> httpx.MockTransport:
    """A registry that answers /v2/ without auth."""
    return httpx.MockTransport(lambda request: httpx.Response(200, json={}))


def refusing_transport() -> httpx.MockTransport:
    """A registry that refuses every login."""
    return httpx.MockTransport(
        lambda request: httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="r"'})
    )


def triggers(response) -> dict:
    """Return the ``HX-Trigger`` events of ``response``."""
    return json.loads(response["HX-Trigger"])


class PermissionTests(TestCase):
    """Only administrators reach the Images page and the registry actions."""

    @classmethod
    def setUpTestData(cls) -> None:
        """One user per role and a registry."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.others = [make_user("lab", Role.LAB_USER), make_user("viewer", Role.VIEWER)]
        cls.registry = make_registry()

    def urls(self) -> list[tuple[str, str]]:
        """Every (method, URL) of the app."""
        pk = self.registry.pk
        return [
            ("get", LIST_URL),
            ("get", LIST_URL + "?tab=registries"),
            ("get", reverse("images:registry_new")),
            ("post", reverse("images:registry_new")),
            ("get", reverse("images:registry_edit", args=[pk])),
            ("post", reverse("images:registry_edit", args=[pk])),
            ("get", reverse("images:registry_delete", args=[pk])),
            ("post", reverse("images:registry_delete", args=[pk])),
            ("post", reverse("images:registry_test", args=[pk])),
            ("post", reverse("images:registry_form_test")),
        ]

    def test_anonymous_goes_to_login(self) -> None:
        """Anonymous users are redirected (full page) or get HX-Redirect (htmx)."""
        for method, url in self.urls():
            with self.subTest(method=method, url=url):
                response = getattr(self.client, method)(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/login/", response["Location"])
                response = getattr(self.client, method)(url, **HTMX)
                self.assertIn("/login/", response["HX-Redirect"])

    def test_other_roles_refused(self) -> None:
        """Lab users and viewers get 403 on both paths, and nothing changes."""
        for user in self.others:
            self.client.force_login(user)
            for method, url in self.urls():
                for headers in ({}, HTMX):
                    with (
                        self.subTest(user=user.username, url=url, htmx=bool(headers)),
                        self.assertLogs("django.request", level="WARNING"),
                    ):
                        response = getattr(self.client, method)(url, **headers)
                        self.assertEqual(response.status_code, 403)
        self.assertTrue(Registry.objects.filter(pk=self.registry.pk).exists())

    def test_rail_entry(self) -> None:
        """The Images entry of the rail links to the page and is active on it."""
        self.client.force_login(self.admin)
        response = self.client.get(LIST_URL)
        self.assertContains(response, f'class="ar-rail__link is-active" href="{LIST_URL}"')


class LibraryTabTests(TestCase):
    """The Library tab lists the live images, with filters."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a registry, two pulled images, one upload, one old copy."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.ghcr = Registry.objects.get(url="ghcr.io")
        old = make_image(
            repository="ghcr.io/srl-labs/network-multitool",
            tag="latest",
            registry=cls.ghcr,
            image_id="sha256:" + "0f" * 32,
        )
        new = make_image(
            repository="ghcr.io/srl-labs/network-multitool",
            tag="latest",
            registry=cls.ghcr,
            status=Image.Status.PULLING,
            image_id="sha256:" + "77" * 32,
            update_available=True,
        )
        old.supersede(new)
        make_image(
            repository="ghcr.io/nokia/srlinux", tag="25.7.1", registry=cls.ghcr, size_bytes=2**30
        )
        make_image(
            repository="ceos",
            tag="4.34.1F",
            source=Image.Source.UPLOAD,
            added_by=cls.admin,
            image_id="sha256:" + "a8" * 32,
        )

    def setUp(self) -> None:
        """Sign in as the administrator."""
        self.client.force_login(self.admin)

    def test_full_page(self) -> None:
        """The page shows the KPIs, both tabs and the live images only."""
        response = self.client.get(LIST_URL)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "image/list.html")
        html = response.content.decode()
        self.assertIn("<h1>Images</h1>", html)
        self.assertIn('<span class="cnt" id="image-count">3</span>', html)
        self.assertIn("ghcr.io/nokia/srlinux:25.7.1", html)
        self.assertIn("ceos:4.34.1F", html)
        self.assertIn("sha256:777777777777", html)
        self.assertNotIn("sha256:0f0f0f0f0f0f", html)
        self.assertIn("Update available", html)
        self.assertIn("1 uploaded, 2 pulled from 1 registry", html)
        self.assertIn("by admin", html)
        # Source of a pulled image: the registry name ("Docker Hub").
        self.assertIn(
            '<div class="ns-sub ns-cut" title="GitHub Container Registry">'
            "GitHub Container Registry</div>",
            html,
        )
        self.assertIn("HX-Request", response["Vary"])

    def test_tab_fragment(self) -> None:
        """Through htmx, the tab link returns only the tab body."""
        response = self.client.get(LIST_URL + "?tab=library", HTTP_HX_TARGET="tab-content", **HTMX)
        self.assertTemplateUsed(response, "image/partials/tab_library.html")
        self.assertNotContains(response, "ar-rail")
        self.assertContains(response, 'id="image-table"')

    def test_search(self) -> None:
        """The search filters on the reference and returns only the table through htmx."""
        response = self.client.get(LIST_URL + "?q=srlinux", HTTP_HX_TARGET="image-table", **HTMX)
        self.assertTemplateUsed(response, "image/partials/table.html")
        self.assertContains(response, "ghcr.io/nokia/srlinux:25.7.1")
        self.assertNotContains(response, "ceos:4.34.1F")
        self.assertNotContains(response, 'class="ar-toolbar"')

    def test_source_and_update_filters(self) -> None:
        """Source (upload or a registry) and update state filters."""
        response = self.client.get(LIST_URL + "?source=upload")
        self.assertContains(response, "ceos:4.34.1F")
        self.assertNotContains(response, "ghcr.io/nokia/srlinux:25.7.1")
        response = self.client.get(f"{LIST_URL}?source={self.ghcr.pk}&update=available")
        self.assertContains(response, "network-multitool:latest")
        self.assertNotContains(response, "ghcr.io/nokia/srlinux:25.7.1")

    def test_no_match(self) -> None:
        """A search without result says so."""
        response = self.client.get(LIST_URL + "?q=nothing", HTTP_HX_TARGET="image-table", **HTMX)
        self.assertContains(response, "No image matches")

    def test_empty_library(self) -> None:
        """An empty library explains where images come from."""
        Image.objects.exclude(superseded_by=None).delete()
        Image.objects.all().delete()
        self.assertContains(self.client.get(LIST_URL), "No images yet")

    def test_unknown_tab(self) -> None:
        """An unknown tab falls back to the library."""
        response = self.client.get(LIST_URL + "?tab=nope")
        self.assertTemplateUsed(response, "image/partials/tab_library.html")


class RegistriesTabTests(TestCase):
    """Registries tab: list, add, edit, delete, test."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and a registry with a token."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        Registry.objects.filter(url="registry.arolo-solutions.com").delete()  # declared at install
        cls.arolo = make_registry(
            name="Arolo registry",
            url="registry.arolo-solutions.com",
            auth=Registry.Auth.TOKEN,
            username="netstudio-pull",
            secret="glpat-secret-value",
        )

    def setUp(self) -> None:
        """Sign in as the administrator; saved registries are tested against a mock."""
        self.client.force_login(self.admin)
        patcher = mock.patch.object(client, "TRANSPORT", ok_transport())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tab_fragment(self) -> None:
        """Through htmx the tab link returns the Registries pane only."""
        response = self.client.get(LIST_URL + "?tab=registries", **HTMX)
        self.assertTemplateUsed(response, "registry/partials/pane.html")
        self.assertNotContains(response, "ar-rail")

    def test_new_dialog_and_page(self) -> None:
        """The add dialog through htmx, a full page otherwise."""
        url = reverse("images:registry_new")
        response = self.client.get(url, **HTMX)
        self.assertTemplateUsed(response, "registry/form_modal.html")
        self.assertContains(response, 'class="ar-overlay ns-modal"')
        response = self.client.get(url)
        self.assertTemplateUsed(response, "registry/form.html")
        self.assertContains(response, "ar-rail")

    def test_registry_opened_from_the_pull_dialog(self) -> None:
        """The Pull dialog offers Create; the registry dialog keeps what was typed there, fills
        the address asked for, and saving it goes back to Pull with the new registry picked."""
        pull = self.client.get(reverse("images:pull"), **HTMX)
        self.assertContains(pull, 'data-action="create-registry"')
        self.assertContains(pull, "/images/registries/new?then=pull")
        url = reverse("images:registry_new")
        dialog = self.client.get(
            url,
            {"then": "pull", "url": "quay.io", "repository": "nokia/srlinux", "tag": "25.7.1"},
            **HTMX,
        )
        self.assertContains(dialog, 'value="quay.io"')
        self.assertContains(dialog, '<input type="hidden" name="then" value="pull">', html=True)
        self.assertContains(dialog, 'name="repository" value="nokia/srlinux"')
        saved = self.client.post(
            url,
            {
                "name": "GitHub",
                "url": "quay.io",
                "auth": "anonymous",
                "then": "pull",
                "repository": "nokia/srlinux",
                "tag": "25.7.1",
            },
            **HTMX,
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertTemplateUsed(saved, "image/pull_modal.html")
        github = Registry.objects.get(url="quay.io")
        self.assertContains(saved, f'<option value="{github.pk}" selected>')
        self.assertContains(saved, 'value="nokia/srlinux"')
        self.assertIn("notify", saved["HX-Trigger"])
        self.assertNotContains(saved, 'id="registry-modal"')

    def test_create_htmx(self) -> None:
        """A valid form saves the registry encrypted, refreshes the tab and closes the dialog."""
        response = self.client.post(
            reverse("images:registry_new"),
            {
                "name": "Quay",
                "url": "https://Quay.io/",
                "auth": "basic",
                "username": "alice",
                "secret": "pa55word",
            },
            **HTMX,
        )
        self.assertEqual(response.status_code, 200)
        registry = Registry.objects.get(url="quay.io")
        self.assertEqual(registry.get_secret(), "pa55word")
        self.assertNotIn("pa55word", registry.secret_encrypted)
        events = triggers(response)
        self.assertEqual(
            events["notify"], {"status": "success", "message": "Registry Quay added, connection OK"}
        )
        after_settle = json.loads(response["HX-Trigger-After-Settle"])
        self.assertEqual(after_settle["close-modal"], {"modal_id": "*"})
        html = response.content.decode()
        self.assertIn('id="registries-pane" hx-swap-oob="true"', html)
        self.assertIn('<span class="cnt" id="registry-count" hx-swap-oob="true">4</span>', html)
        # The KPI row is refreshed too: its Registries card counts the new one.
        self.assertIn('id="image-kpis" hx-swap-oob="true"', html)
        self.assertIn('<div class="k">Registries</div><div class="n">4</div>', html)
        self.assertNotIn("pa55word", html)

    def test_create_records_connection_test(self) -> None:
        """Saving tests the registry: the row shows the result, not "Not tested".

        Regression: a registry added right after a failed dialog test showed NOT TESTED.
        """
        with mock.patch.object(client, "TRANSPORT", refusing_transport()):
            response = self.client.post(
                reverse("images:registry_new"),
                {
                    "name": "GitLab",
                    "url": "registry.gitlab.com",
                    "auth": "basic",
                    "username": "tester",
                    "secret": "badpass",
                },
                **HTMX,
            )
        self.assertEqual(response.status_code, 200)
        registry = Registry.objects.get(url="registry.gitlab.com")
        self.assertIs(registry.last_test_ok, False)
        self.assertEqual(registry.last_test_message, "Login refused by registry.gitlab.com")
        self.assertEqual(
            triggers(response)["notify"],
            {
                "status": "error",
                "message": "Registry GitLab added, but the connection test failed: "
                "Login refused by registry.gitlab.com",
            },
        )
        self.assertContains(response, '<span class="badge--rose">Failed</span>')

    def test_edit_records_connection_test(self) -> None:
        """Saving an edit tests the registry again with the stored secret."""
        self.client.post(
            reverse("images:registry_edit", args=[self.arolo.pk]),
            {
                "name": "Arolo",
                "url": "registry.arolo-solutions.com",
                "auth": "token",
                "username": "netstudio-pull",
                "secret": "",
            },
            **HTMX,
        )
        self.arolo.refresh_from_db()
        self.assertIs(self.arolo.last_test_ok, True)
        self.assertIsNotNone(self.arolo.last_test_at)

    def test_create_full_page(self) -> None:
        """Without htmx, a valid form redirects to the Registries tab with a message."""
        response = self.client.post(
            reverse("images:registry_new"),
            {"name": "Quay", "url": "quay.io", "auth": "anonymous"},
            follow=True,
        )
        self.assertRedirects(response, LIST_URL + "?tab=registries")
        self.assertContains(response, "Registry Quay added")

    def test_create_errors(self) -> None:
        """Errors come back on their fields with status 422, the secret is not echoed."""
        response = self.client.post(
            reverse("images:registry_new"),
            {
                "name": "",
                "url": "not a host",
                "auth": "token",
                "username": "",
                "secret": "typed-secret",
            },
            **HTMX,
        )
        self.assertEqual(response.status_code, 422)
        self.assertTemplateUsed(response, "registry/form_modal.html")
        html = response.content.decode()
        self.assertIn("This field is required.", html)
        self.assertIn("Enter a registry host with an optional port", html)
        self.assertIn("Required with credentials.", html)
        self.assertNotIn("typed-secret", html)
        self.assertFalse(Registry.objects.filter(name="").exists())

    def test_create_requires_secret(self) -> None:
        """Credentials need a password or token."""
        response = self.client.post(
            reverse("images:registry_new"),
            {"name": "R", "url": "r.example.com", "auth": "basic", "username": "u"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertTemplateUsed(response, "registry/form.html")
        self.assertFormError(response.context["form"], "secret", "Required with credentials.")

    def test_missing_credentials_reported_once(self) -> None:
        """No user and no token: one error under each field, no callout at the top."""
        response = self.client.post(
            reverse("images:registry_new"),
            {"name": "R", "url": "r.example.com", "auth": "token", "username": "", "secret": ""},
            **HTMX,
        )
        self.assertEqual(response.status_code, 422)
        form = response.context["form"]
        self.assertEqual(form.errors["username"], ["Required with credentials."])
        self.assertEqual(form.errors["secret"], ["Required with credentials."])
        self.assertEqual(form.non_field_errors(), [])
        self.assertEqual(response.content.decode().count("Required with credentials."), 2)

    def test_duplicate_url(self) -> None:
        """A URL already declared is refused on the URL field."""
        response = self.client.post(
            reverse("images:registry_new"),
            {"name": "Hub again", "url": DOCKER_HUB_URL, "auth": "anonymous"},
            **HTMX,
        )
        self.assertEqual(response.status_code, 422)
        self.assertFormError(
            response.context["form"],
            "url",
            "A registry with this URL is already declared (Docker Hub): edit that one instead.",
        )

    def test_docker_hub_declared_again_is_default(self) -> None:
        """Docker Hub deleted then declared again is the default again."""
        Registry.objects.filter(url=DOCKER_HUB_URL).delete()
        response = self.client.post(
            reverse("images:registry_new"),
            {"name": "Docker Hub", "url": DOCKER_HUB_URL, "auth": "anonymous"},
            **HTMX,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Registry.objects.get(url=DOCKER_HUB_URL).is_default)
        self.assertContains(response, '<span class="badge--soft">Default</span>')

    def test_other_registry_never_default(self) -> None:
        """A registry that is not Docker Hub does not take the default flag."""
        Registry.objects.filter(url=DOCKER_HUB_URL).delete()
        self.client.post(
            reverse("images:registry_new"),
            {"name": "AWS public", "url": "public.ecr.aws", "auth": "anonymous"},
            **HTMX,
        )
        self.assertFalse(Registry.objects.get(url="public.ecr.aws").is_default)

    def test_duplicate_docker_hub_alias(self) -> None:
        """docker.io and index.docker.io are Docker Hub: refused while it is declared."""
        for url in ("docker.io", "https://index.docker.io/"):
            with self.subTest(url=url):
                response = self.client.post(
                    reverse("images:registry_new"),
                    {"name": "Docker mirror", "url": url, "auth": "anonymous"},
                    **HTMX,
                )
                self.assertEqual(response.status_code, 422)
                self.assertFormError(
                    response.context["form"],
                    "url",
                    "A registry with this URL is already declared (Docker Hub): "
                    "edit that one instead.",
                )
        self.assertEqual(Registry.objects.filter(name="Docker mirror").count(), 0)

    def test_docker_hub_alias_stored_as_api_host(self) -> None:
        """Docker Hub declared again as docker.io is stored under its API host."""
        Registry.objects.filter(url=DOCKER_HUB_URL).delete()
        self.client.post(
            reverse("images:registry_new"),
            {"name": "Docker Hub", "url": "docker.io", "auth": "anonymous"},
            **HTMX,
        )
        self.assertTrue(Registry.objects.filter(url=DOCKER_HUB_URL, is_default=True).exists())

    def test_duplicate_url_in_test_connection(self) -> None:
        """The dialog test names the registry already declared.

        Regression: Django's default "Registry with this Url already exists.".
        """
        response = self.client.post(
            reverse("images:registry_form_test"),
            {"name": "Again", "url": "https://Registry.Arolo-Solutions.com/", "auth": "anonymous"},
            **HTMX,
        )
        self.assertContains(
            response,
            "A registry with this URL is already declared (Arolo registry): edit that one instead.",
        )
        self.assertNotContains(response, "already exists")

    def test_edit_form_hides_secret(self) -> None:
        """The edit dialog never contains the stored secret, encrypted or not."""
        response = self.client.get(reverse("images:registry_edit", args=[self.arolo.pk]), **HTMX)
        html = response.content.decode()
        self.assertNotIn("glpat-secret-value", html)
        self.assertNotIn(self.arolo.secret_encrypted, html)
        self.assertIn('placeholder="Unchanged"', html)
        self.assertIn(
            "Leave empty to keep the stored one, unless the URL or the authentication type "
            "changes.",
            html,
        )

    def test_edit_keeps_secret(self) -> None:
        """An empty secret on edit keeps the stored one."""
        response = self.client.post(
            reverse("images:registry_edit", args=[self.arolo.pk]),
            {
                "name": "Arolo",
                "url": "registry.arolo-solutions.com",
                "auth": "token",
                "username": "netstudio-pull",
                "secret": "",
            },
            **HTMX,
        )
        self.assertEqual(response.status_code, 200)
        self.arolo.refresh_from_db()
        self.assertEqual(self.arolo.name, "Arolo")
        self.assertEqual(self.arolo.get_secret(), "glpat-secret-value")
        self.assertEqual(
            triggers(response)["notify"]["message"], "Registry Arolo saved, connection OK"
        )

    def test_edit_auth_type_needs_secret(self) -> None:
        """Switching token to user and password with an empty secret asks for the password:
        the stored token is not kept as the password."""
        response = self.client.post(
            reverse("images:registry_edit", args=[self.arolo.pk]),
            {
                "name": "Arolo",
                "url": "registry.arolo-solutions.com",
                "auth": "basic",
                "username": "netstudio-pull",
                "secret": "",
            },
            **HTMX,
        )
        self.assertEqual(response.status_code, 422)
        self.assertFormError(
            response.context["form"],
            "secret",
            "Type the password: the authentication type changed.",
        )
        self.arolo.refresh_from_db()
        self.assertEqual(self.arolo.auth, Registry.Auth.TOKEN)

    def test_edit_rotates_secret(self) -> None:
        """A new token replaces the stored one (the token is rotated)."""
        self.client.post(
            reverse("images:registry_edit", args=[self.arolo.pk]),
            {
                "name": "Arolo registry",
                "url": "registry.arolo-solutions.com",
                "auth": "token",
                "username": "netstudio-pull",
                "secret": "glpat-new",
            },
        )
        self.arolo.refresh_from_db()
        self.assertEqual(self.arolo.get_secret(), "glpat-new")

    def test_edit_to_anonymous_drops_credentials(self) -> None:
        """Switching to anonymous removes the user and the secret."""
        self.client.post(
            reverse("images:registry_edit", args=[self.arolo.pk]),
            {
                "name": "Arolo registry",
                "url": "registry.arolo-solutions.com",
                "auth": "anonymous",
                "username": "netstudio-pull",
            },
        )
        self.arolo.refresh_from_db()
        self.assertEqual((self.arolo.username, self.arolo.secret_encrypted), ("", ""))

    def test_edit_unknown(self) -> None:
        """An unknown registry is a 404."""
        response = self.client.get(reverse("images:registry_edit", args=[999999]))
        self.assertEqual(response.status_code, 404)

    def test_delete_dialog_and_page(self) -> None:
        """The confirmation says the pulled images stay."""
        make_image(registry=self.arolo)
        url = reverse("images:registry_delete", args=[self.arolo.pk])
        response = self.client.get(url, **HTMX)
        self.assertTemplateUsed(response, "registry/delete_modal.html")
        self.assertContains(response, "The 1 image pulled from it stays in the library")
        response = self.client.get(url)
        self.assertTemplateUsed(response, "registry/confirm_delete.html")

    def test_delete_htmx(self) -> None:
        """Delete keeps the images, refreshes the tab and notifies."""
        image = make_image(registry=self.arolo)
        response = self.client.post(reverse("images:registry_delete", args=[self.arolo.pk]), **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Registry.objects.filter(pk=self.arolo.pk).exists())
        image.refresh_from_db()
        self.assertIsNone(image.registry)
        self.assertEqual(triggers(response)["notify"]["message"], "Registry Arolo registry deleted")

    def test_delete_full_page(self) -> None:
        """Without htmx, delete redirects to the Registries tab."""
        response = self.client.post(reverse("images:registry_delete", args=[self.arolo.pk]))
        self.assertRedirects(response, LIST_URL + "?tab=registries")

    def test_test_saved_registry_htmx(self) -> None:
        """The row action tests with the stored secret and records the result."""
        with mock.patch.object(client, "TRANSPORT", refusing_transport()):
            response = self.client.post(
                reverse("images:registry_test", args=[self.arolo.pk]), **HTMX
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            triggers(response)["notify"],
            {
                "status": "error",
                "message": "Arolo registry: Login refused by registry.arolo-solutions.com",
            },
        )
        self.assertContains(response, '<span class="badge--rose">Failed</span>')
        self.arolo.refresh_from_db()
        self.assertIs(self.arolo.last_test_ok, False)

    def test_test_saved_registry_full_page(self) -> None:
        """Without htmx, the result comes back as a message on the Registries tab."""
        with mock.patch.object(client, "TRANSPORT", ok_transport()):
            response = self.client.post(
                reverse("images:registry_test", args=[self.arolo.pk]), follow=True
            )
        self.assertRedirects(response, LIST_URL + "?tab=registries")
        self.assertContains(response, "Arolo registry: Connection OK")
        self.assertContains(response, '<span class="badge--green">OK</span>')

    def test_test_typed_values(self) -> None:
        """The dialog tests typed values without saving anything."""
        with mock.patch.object(client, "TRANSPORT", ok_transport()):
            response = self.client.post(
                reverse("images:registry_form_test"),
                {"name": "", "url": "new.example.com", "auth": "anonymous"},
                **HTMX,
            )
        self.assertTemplateUsed(response, "registry/partials/test_result.html")
        self.assertContains(response, "Connection OK")
        self.assertFalse(Registry.objects.filter(url="new.example.com").exists())

    def test_test_typed_values_uses_stored_secret(self) -> None:
        """On edit, an empty secret field tests with the stored secret."""
        seen = []

        def handler(request):
            seen.append(request.headers.get("Authorization", ""))
            return httpx.Response(200, json={})

        with mock.patch.object(client, "TRANSPORT", httpx.MockTransport(handler)):
            response = self.client.post(
                reverse("images:registry_form_test"),
                {
                    "registry": self.arolo.pk,
                    "name": "Arolo registry",
                    "url": "registry.arolo-solutions.com",
                    "auth": "token",
                    "username": "netstudio-pull",
                    "secret": "",
                },
                **HTMX,
            )
        self.assertContains(response, "Connection OK")
        self.arolo.refresh_from_db()
        self.assertIsNone(self.arolo.last_test_ok)

    def test_test_typed_values_other_url_needs_secret(self) -> None:
        """On edit, the stored secret is never sent to a URL other than the saved one."""
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={})

        with mock.patch.object(client, "TRANSPORT", httpx.MockTransport(handler)):
            response = self.client.post(
                reverse("images:registry_form_test"),
                {
                    "registry": self.arolo.pk,
                    "name": "Arolo registry",
                    "url": "attacker.example.com",
                    "auth": "token",
                    "username": "netstudio-pull",
                    "secret": "",
                },
                **HTMX,
            )
        self.assertEqual(seen, [])
        self.assertContains(response, "Cannot test yet")
        self.assertContains(response, "Password or token: Type it again when the URL changes.")

    def test_edit_other_url_needs_secret(self) -> None:
        """Saving a new URL with the stored secret is refused; with a typed one it is saved."""
        data = {
            "name": "Arolo registry",
            "url": "mirror.example.com",
            "auth": "token",
            "username": "netstudio-pull",
            "secret": "",
        }
        url = reverse("images:registry_edit", args=[self.arolo.pk])
        response = self.client.post(url, data, **HTMX)
        self.assertEqual(response.status_code, 422)
        form = response.context["form"]
        self.assertFormError(form, "secret", "Type it again when the URL changes.")
        self.arolo.refresh_from_db()
        self.assertEqual(self.arolo.url, "registry.arolo-solutions.com")
        response = self.client.post(url, {**data, "secret": "glpat-mirror"}, **HTMX)
        self.assertEqual(response.status_code, 200)
        self.arolo.refresh_from_db()
        self.assertEqual(self.arolo.url, "mirror.example.com")
        self.assertEqual(self.arolo.get_secret(), "glpat-mirror")

    def test_test_typed_values_invalid(self) -> None:
        """Invalid connection values are not tested."""
        response = self.client.post(
            reverse("images:registry_form_test"), {"url": "bad host", "auth": "anonymous"}, **HTMX
        )
        self.assertContains(response, "Cannot test yet")

    def test_test_typed_values_full_page(self) -> None:
        """Without htmx, the dialog test redirects with the result."""
        with mock.patch.object(client, "TRANSPORT", refusing_transport()):
            response = self.client.post(
                reverse("images:registry_form_test"),
                {"url": "r.example.com", "auth": "basic", "username": "u", "secret": "p"},
                follow=True,
            )
        self.assertContains(response, "Login refused by r.example.com")


class LibraryTableTests(TestCase):
    """The Library tab as a filterable table: sort, column filters, pages, polls."""

    TABLE = {**HTMX, "HTTP_HX_TARGET": "image-table"}

    def setUp(self) -> None:
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        for name, size in (("bravo", 3), ("alpha", 1), ("charlie", 2)):
            make_image(name, "1", size_bytes=size * 1024**2, image_id="sha256:" + name[0] * 64)
        make_image("delta", "1", source=Image.Source.UPLOAD, image_id="sha256:" + "d" * 64)

    def repositories(self, query: dict) -> list[str]:
        response = self.client.get(LIST_URL, {"tab": "library", **query}, **self.TABLE)
        return [group.repository for group in response.context["groups"]]

    def test_sort(self) -> None:
        self.assertEqual(self.repositories({}), ["alpha", "bravo", "charlie", "delta"])
        self.assertEqual(
            self.repositories({"sort": "-image"}), ["delta", "charlie", "bravo", "alpha"]
        )
        self.assertEqual(
            self.repositories({"sort": "size"}), ["alpha", "charlie", "bravo", "delta"]
        )

    def test_source_is_a_column_filter(self) -> None:
        response = self.client.get(LIST_URL, {"tab": "library", "source": "upload"})
        self.assertContains(response, 'name="source" value="upload" class="dashboard-filter"')
        self.assertEqual([g.repository for g in response.context["groups"]], ["delta"])
        self.assertEqual(self.repositories({"source": "nope", "sort": "bad"})[0], "alpha")

    def test_pages_and_combined(self) -> None:
        for number in range(26):
            make_image(f"repo-{number:02d}", "1", image_id=f"sha256:{number:064d}")
        query = {"q": "repo", "sort": "-image", "page": 2}
        self.assertEqual(self.repositories(query), ["repo-00"])
        response = self.client.get(LIST_URL, {"tab": "library", "q": "repo"}, **self.TABLE)
        self.assertContains(response, "Showing 1 to 25 of 26")
        self.assertContains(response, "?tab=library&amp;q=repo&amp;page=2")

    def test_poll_keeps_the_query_without_since(self) -> None:
        make_image("echo", "1", status=Image.Status.PULLING, image_id="sha256:" + "e" * 64)
        response = self.client.get(
            LIST_URL, {"tab": "library", "q": "e", "since": "2026-01-01T00:00:00Z"}, **self.TABLE
        )
        self.assertContains(response, 'hx-get="/images/?tab=library&amp;q=e" hx-vals=')
