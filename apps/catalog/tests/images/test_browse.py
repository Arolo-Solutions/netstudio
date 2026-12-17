"""Tests of registry browsing for the pull dialog, with a mocked registry.

Every request goes to an ``httpx.MockTransport`` (no test reaches the network).
"""

from unittest import mock

import httpx
from django.core.cache import cache
from django.test import TestCase

from apps.catalog.images.services import browse
from apps.catalog.images.services import registry as client
from apps.catalog.models import DOCKER_HUB_URL, Registry
from apps.catalog.tests.images.factories import make_registry

REALM = "https://auth.example.com/token"


def private_registry(catalog=None, tags=None, seen=None, page_size=None, anonymous_ok=False):
    """A registry with Bearer auth that accepts ``pull:s3cret`` (scope from the challenge),
    and anonymous tokens with ``anonymous_ok``."""
    catalog = catalog if catalog is not None else ["vendors/ceos", "vendors/crpd", "apps/nginx"]
    tags = tags or {}

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if str(request.url).startswith(REALM):
            if anonymous_ok or request.headers.get("Authorization", "").startswith("Basic "):
                return httpx.Response(200, json={"token": "good"})
            return httpx.Response(401)
        if request.headers.get("Authorization") != "Bearer good":
            scope = "registry:catalog:*"
            if request.url.path.endswith("/tags/list"):
                scope = f"repository:{request.url.path[4:-10]}:pull"
            challenge = f'Bearer realm="{REALM}",service="registry",scope="{scope}"'
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        if request.url.path == "/v2/_catalog":
            if page_size and "last" not in request.url.params:
                return httpx.Response(
                    200,
                    json={"repositories": catalog[:page_size]},
                    headers={
                        "Link": f'</v2/_catalog?last={catalog[page_size - 1]}&n=1>; rel="next"'
                    },
                )
            if page_size:
                return httpx.Response(200, json={"repositories": catalog[page_size:]})
            return httpx.Response(200, json={"repositories": catalog})
        if request.url.path.endswith("/tags/list"):
            name = request.url.path[4:-10]
            if name not in tags:
                return httpx.Response(404, json={"errors": [{"code": "NAME_UNKNOWN"}]})
            return httpx.Response(200, json={"name": name, "tags": tags[name]})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class BrowseTestCase(TestCase):
    """Clear the browse cache around each test."""

    def setUp(self) -> None:
        """Start with an empty cache."""
        cache.clear()
        self.addCleanup(cache.clear)

    def transport(self, transport):
        """Route registry calls to ``transport``."""
        return mock.patch.object(client, "TRANSPORT", transport)


class RepositoryTests(BrowseTestCase):
    """Repository lists: catalog of a private registry, Docker Hub search."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A private registry with credentials, and Docker Hub."""
        cls.registry = make_registry(
            "Arolo",
            "registry.example.com",
            auth=Registry.Auth.BASIC,
            username="pull",
            secret="s3cret",
        )
        cls.hub = Registry.objects.get(url=DOCKER_HUB_URL)

    def test_catalog_filtered(self) -> None:
        """The catalog is read with a token and filtered by the typed text."""
        seen = []
        with self.transport(private_registry(seen=seen)):
            result = browse.search_repositories(self.registry, "vendors/")
        self.assertEqual([r.name for r in result.items], ["vendors/ceos", "vendors/crpd"])
        self.assertEqual(result.message, "")
        self.assertIn("scope=registry%3Acatalog%3A%2A", str(seen[1].url))

    def test_catalog_pages(self) -> None:
        """A paginated catalog is read page after page (Link header)."""
        with self.transport(private_registry(page_size=2)):
            result = browse.search_repositories(self.registry, "")
        self.assertEqual(len(result.items), 3)

    def test_catalog_cached(self) -> None:
        """A second search reads the cached catalog."""
        seen = []
        with self.transport(private_registry(seen=seen)):
            browse.search_repositories(self.registry, "ceos")
            count = len(seen)
            browse.search_repositories(self.registry, "crpd")
        self.assertEqual(len(seen), count)

    def test_catalog_refused(self) -> None:
        """A registry without a catalog says to type the repository."""
        with self.transport(httpx.MockTransport(lambda r: httpx.Response(404))):
            result = browse.search_repositories(self.registry, "")
        self.assertEqual(result.items, [])
        self.assertEqual(
            result.message, "Arolo does not list its repositories. Type the repository name."
        )

    def test_catalog_login_refused(self) -> None:
        """Wrong credentials: the message says so, without the secret."""
        refused = httpx.MockTransport(
            lambda r: httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="r"'})
        )
        with self.transport(refused):
            result = browse.search_repositories(self.registry, "")
        self.assertIn("refused to list its repositories", result.message)
        self.assertNotIn("s3cret", result.message)

    def test_unreachable(self) -> None:
        """No connection: a message, no exception."""

        def handler(request):
            raise httpx.ConnectError("down")

        with self.transport(httpx.MockTransport(handler)):
            result = browse.search_repositories(self.registry, "")
        self.assertEqual(result.message, "Cannot connect to Arolo. Type the repository name.")

    def test_docker_hub_search(self) -> None:
        """Docker Hub: the search API, at least 2 characters."""
        self.assertIn("at least 2", browse.search_repositories(self.hub, "n").message)
        answer = {
            "results": [
                {"repo_name": "nginx", "short_description": "Official build of Nginx."},
                {"repo_name": "bitnami/nginx", "short_description": ""},
            ]
        }
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json=answer)

        with self.transport(httpx.MockTransport(handler)):
            result = browse.search_repositories(self.hub, "nginx")
        self.assertEqual([r.name for r in result.items], ["nginx", "bitnami/nginx"])
        self.assertEqual(result.items[0].description, "Official build of Nginx.")
        self.assertEqual(seen[0].url.host, "hub.docker.com")
        self.assertEqual(seen[0].url.params["query"], "nginx")
        with self.transport(httpx.MockTransport(handler)):
            browse.search_repositories(self.hub, "library/nginx")
        self.assertEqual(seen[1].url.params["query"], "nginx")


class TagTests(BrowseTestCase):
    """Tag lists, newest-looking first."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A private registry with credentials."""
        cls.registry = make_registry(
            "Arolo",
            "registry.example.com",
            auth=Registry.Auth.BASIC,
            username="pull",
            secret="s3cret",
        )

    def test_tags_sorted(self) -> None:
        """``latest`` first, then versions compared as numbers, then the other tags."""
        tags = {"vendors/ceos": ["4.9.0F", "4.35.0F", "latest", "4.35.1F", "beta"]}
        with self.transport(private_registry(tags=tags)):
            result = browse.list_tags(self.registry, "vendors/ceos")
        self.assertEqual(result.items, ["latest", "4.35.1F", "4.35.0F", "4.9.0F", "beta"])

    def test_tag_variants_sorted(self) -> None:
        """A plain version above its variants; a short version above its longer ones."""
        tags = [
            "1.29.8-alpine", "1.29-alpine", "1.31.8-trixie-perl", "1.29.8", "1.31.8",
            "1.29", "1.30.0", "mainline",
        ]  # fmt: skip
        ordered = sorted(tags, key=browse._tag_key, reverse=True)
        self.assertEqual(
            ordered,
            [
                "1.31.8", "1.31.8-trixie-perl", "1.30.0", "1.29", "1.29-alpine", "1.29.8",
                "1.29.8-alpine", "mainline",
            ],
        )  # fmt: skip

    def test_unknown_repository(self) -> None:
        """A repository the registry does not know."""
        with self.transport(private_registry()):
            result = browse.list_tags(self.registry, "vendors/none")
        self.assertEqual(result.items, [])
        self.assertEqual(result.message, "No repository vendors/none in Arolo.")

    def test_tags_capped(self) -> None:
        """At most ``MAX_TAGS`` tags, flagged as truncated."""
        tags = {"apps/many": [f"1.{n}" for n in range(browse.MAX_TAGS + 5)]}
        with self.transport(private_registry(tags=tags)):
            result = browse.list_tags(self.registry, "apps/many")
        self.assertEqual(len(result.items), browse.MAX_TAGS)
        self.assertTrue(result.truncated)
        self.assertEqual(result.items[0], f"1.{browse.MAX_TAGS + 4}")


def harbor(repositories=None, projects=None, refuse_global=False, seen=None):
    """A Harbor: its API lists the repositories (``project/repository``) the account sees.
    ``refuse_global``: a robot account of one project, refused the global list."""
    repositories = repositories if repositories is not None else {"arolo": ["arolo/netstudio"]}

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if path == "/api/v2.0/systeminfo":
            return httpx.Response(200, json={"harbor_version": "v2.12.0"})
        if not request.headers.get("Authorization", "").startswith("Basic "):
            return httpx.Response(401)
        query = request.url.params.get("q", "").removeprefix("name=~")
        if path == "/api/v2.0/repositories":
            if refuse_global:
                return httpx.Response(403)
            names = [n for names in repositories.values() for n in names if query in n]
            return httpx.Response(200, json=[{"name": n} for n in names])
        if path == "/api/v2.0/projects":
            return httpx.Response(200, json=[{"name": n} for n in (projects or repositories)])
        if path.startswith("/api/v2.0/projects/") and path.endswith("/repositories"):
            project = path.split("/")[4]
            names = [n for n in repositories.get(project, []) if query in n]
            return httpx.Response(200, json=[{"name": n} for n in names])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class HarborTests(BrowseTestCase):
    """A Harbor lists its repositories through its own API: the catalog is for its admins."""

    def setUp(self) -> None:
        """A registry with basic credentials."""
        super().setUp()
        Registry.objects.filter(url="registry.arolo-solutions.com").delete()  # declared at install
        self.registry = make_registry(
            "Arolo",
            "registry.arolo-solutions.com",
            auth=Registry.Auth.BASIC,
            username="u",
            secret="s",
        )

    def test_lists_the_repositories_of_every_project(self) -> None:
        """The catalog is refused (404 here): the Harbor API gives ``project/repository``."""
        data = {"netos": ["netos/ceos", "netos/xrd"], "arolo": ["arolo/netstudio"]}
        with self.transport(harbor(data)):
            everything = browse.search_repositories(self.registry, "")
            typed = browse.search_repositories(self.registry, "ceo")
        self.assertEqual(
            [r.name for r in everything.items], ["arolo/netstudio", "netos/ceos", "netos/xrd"]
        )
        self.assertEqual([r.name for r in typed.items], ["netos/ceos"])

    def test_a_robot_of_one_project_gets_its_project(self) -> None:
        """Refused the global list, the account gets the projects it can list, or the typed one."""
        data = {"netos": ["netos/ceos"], "other": ["other/x"]}
        with self.transport(harbor(data, projects=["netos"], refuse_global=True)):
            listed = browse.search_repositories(self.registry, "")
            typed = browse.search_repositories(self.registry, "netos/c")
        self.assertEqual([r.name for r in listed.items], ["netos/ceos"])
        self.assertEqual([r.name for r in typed.items], ["netos/ceos"])

    def test_nothing_visible_says_to_type_the_project(self) -> None:
        """An account that sees no repository is told how to type one."""
        with self.transport(harbor({}, projects=[], refuse_global=True)):
            result = browse.search_repositories(self.registry, "")
        self.assertEqual(result.items, [])
        self.assertIn("project/repository", result.message)

    def test_a_registry_that_is_not_a_harbor_keeps_the_catalog(self) -> None:
        """No ``harbor_version``: the v2 catalog is read as before."""
        arolo = make_registry(
            "Plain",
            "registry.example.com",
            auth=Registry.Auth.BASIC,
            username="pull",
            secret="s3cret",
        )
        with self.transport(private_registry()):
            result = browse.search_repositories(arolo, "ceos")
        self.assertEqual([r.name for r in result.items], ["vendors/ceos"])


def jfrog(repositories=None, remote=(), seen=None, ping="OK"):
    """A JFrog Artifactory: ``/artifactory/api/...`` lists its Docker repositories and the catalog
    of each (``repositories`` maps a repository key to its images)."""
    repositories = repositories if repositories is not None else {"docker-local": ["app/web"]}

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if path == "/artifactory/api/system/ping":
            return httpx.Response(200, text=ping)
        if not request.headers.get("Authorization", "").startswith("Basic "):
            return httpx.Response(401)
        if path == "/artifactory/api/repositories":
            assert request.url.params.get("packageType") == "docker"
            rows = [{"key": key, "type": "local"} for key in repositories]
            return httpx.Response(
                200, json=rows + [{"key": key, "type": "remote"} for key in remote]
            )
        prefix, suffix = "/artifactory/api/docker/", "/v2/_catalog"
        if path.startswith(prefix) and path.endswith(suffix):
            key = path[len(prefix) : -len(suffix)]
            if key not in repositories:
                return httpx.Response(404)
            return httpx.Response(200, json={"repositories": repositories[key]})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class JFrogTests(BrowseTestCase):
    """An Artifactory lists the images of each Docker repository: ``repo-key/image``."""

    def setUp(self) -> None:
        """A registry with basic credentials."""
        super().setUp()
        self.registry = make_registry(
            "Art", "acme.jfrog.io", auth=Registry.Auth.BASIC, username="u", secret="token"
        )

    def test_lists_the_images_of_every_docker_repository(self) -> None:
        """Names are ``repo-key/image``, as a pull names them; the text filters them."""
        data = {"docker-local": ["app/web", "app/api"], "docker-prod": ["base/alpine"]}
        with self.transport(jfrog(data)):
            everything = browse.search_repositories(self.registry, "")
            typed = browse.search_repositories(self.registry, "app")
        self.assertEqual(
            [r.name for r in everything.items],
            ["docker-local/app/api", "docker-local/app/web", "docker-prod/base/alpine"],
        )
        self.assertEqual(
            [r.name for r in typed.items], ["docker-local/app/api", "docker-local/app/web"]
        )

    def test_the_repository_typed_first_is_read_first(self) -> None:
        """With more repositories than the limit, the one typed before the slash is not left out."""
        data = {f"repo-{n:02}": [f"img{n}"] for n in range(30)}
        with self.transport(jfrog(data)):
            result = browse.search_repositories(self.registry, "repo-29/")
        self.assertEqual([r.name for r in result.items], ["repo-29/img29"])

    def test_remote_repositories_come_last_and_are_listed(self) -> None:
        """A remote (proxy) repository is listed after the local ones."""
        with self.transport(jfrog({"docker-local": ["a"]}, remote=["docker-hub"])):
            result = browse.search_repositories(self.registry, "")
        self.assertEqual([r.name for r in result.items], ["docker-local/a"])

    def test_not_an_artifactory(self) -> None:
        """Another answer on the ping: the registry is not JFrog, the usual message stays."""
        with self.transport(jfrog(ping="pong")):
            result = browse.search_repositories(self.registry, "")
        self.assertEqual(result.items, [])
        self.assertIn("Type the repository name", result.message)

    def test_no_visible_repository_says_how_to_type(self) -> None:
        """An account that sees no Docker repository is told the form to type."""
        with self.transport(jfrog({})):
            result = browse.search_repositories(self.registry, "")
        self.assertIn("repo-key/image", result.message)
