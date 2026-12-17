"""Browse a registry for the pull dialog.

- Repositories: ``GET /v2/_catalog`` (Docker Registry HTTP API v2), filtered by the typed text.
  Docker Hub has no catalog: its search API (``hub.docker.com/v2/search/repositories``) is
  used instead. Harbor answers the catalog to its administrators only: it is recognised by
  ``/api/v2.0/systeminfo`` and its own API lists the repositories (``project/repository``) the
  account can see. JFrog Artifactory serves one catalog per Docker repository: it is recognised
  by ``/artifactory/api/system/ping``, its Docker repositories are listed
  (``/artifactory/api/repositories?packageType=docker``) and each catalog read
  (``/artifactory/api/docker/<repo-key>/v2/_catalog``); names are ``repo-key/image``, the way a
  pull names them (``host/repo-key/image``). Many registries refuse the catalog (GHCR, Docker
  Hub): the dialog then says to type the repository.
- Tags: ``GET /v2/<repository>/tags/list``, newest-looking first.

Answers are cached for a minute (the dialog asks again on every selection). Errors come back as
a message for the dialog, never with the secret. The network goes through
``registry.TRANSPORT`` like the connection test, so tests mock it.
"""

import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx
from django.core.cache import cache

from apps.catalog.images.services import registry as client
from apps.catalog.images.services.reference import is_docker_hub
from apps.catalog.models import Registry

logger = logging.getLogger(__name__)

#: Docker Hub search API (repositories), used because Docker Hub has no catalog.
DOCKER_HUB_SEARCH = "https://hub.docker.com/v2/search/repositories/"
#: Harbor API: how to recognise it, the repositories and the projects it lists.
HARBOR_INFO = "/api/v2.0/systeminfo"
HARBOR_REPOSITORIES = "/api/v2.0/repositories"
HARBOR_PROJECTS = "/api/v2.0/projects"
#: JFrog Artifactory: how to recognise it, its Docker repositories, and the catalog of one.
JFROG_PING = "/artifactory/api/system/ping"
JFROG_REPOSITORIES = "/artifactory/api/repositories"
JFROG_CATALOG = "/artifactory/api/docker/{key}/v2/_catalog"
#: Docker repositories of an Artifactory read at most (one catalog request each).
MAX_JFROG_REPOSITORIES = 20
#: Projects of a Harbor read at most, one request each, when the account cannot list every
#: repository at once (a robot account of one project).
MAX_PROJECTS = 20
#: Repositories and tags shown at most in the dialog.
MAX_REPOSITORIES = 50
MAX_TAGS = 300
#: Pages read at most from a paginated catalog or tag list (``n`` entries per page).
MAX_PAGES = 10
PAGE_SIZE = 1000
#: Seconds a catalog or tag list stays cached.
CACHE_SECONDS = 60


@dataclass(frozen=True)
class Repository:
    """A repository of the list: name as typed in the dialog, optional description."""

    name: str
    description: str = ""


@dataclass
class BrowseResult:
    """Items for the dialog, or the message that explains why there are none."""

    items: list = field(default_factory=list)
    message: str = ""
    truncated: bool = False
    #: Sub-folders (``netos/``) of the typed prefix, shown before the images (tree view only).
    folders: list = field(default_factory=list)


class BrowseError(Exception):
    """The registry did not give a list; the message is for the dialog."""


def _status_message(
    registry: Registry, response: httpx.Response, what: str, not_found: str = ""
) -> str:
    """Explain a registry answer other than 200 to a request listing ``what``."""
    status = response.status_code
    if status in (401, 403):
        if registry.auth == Registry.Auth.ANONYMOUS:
            return f"{registry.name} requires credentials to list {what}."
        return f"{registry.name} refused to list {what} with these credentials."
    if status == 404 and not_found:
        return not_found
    if status == 429:
        return f"{registry.name} is limiting requests (HTTP 429), try again later."
    return f"{registry.name} answered HTTP {status}."


def _get_pages(
    registry: Registry, url: str, key: str, what: str, not_found: str
) -> tuple[list[str], bool]:
    """Read ``key`` from every page of a paginated v2 list; return it and a truncated flag."""
    credentials = client.credentials_of(registry)
    values: list[str] = []
    try:
        with client.new_client() as http:
            for _ in range(MAX_PAGES):
                response = client.authorized_get(http, url, credentials)
                if response.status_code != 200:
                    raise BrowseError(_status_message(registry, response, what, not_found))
                values.extend(response.json().get(key) or [])
                next_link = response.links.get("next", {}).get("url")
                if not next_link:
                    return values, False
                url = urljoin(url, next_link)
    except httpx.TimeoutException as exc:
        raise BrowseError(f"No answer from {registry.name} within {client.TIMEOUT:g} s.") from exc
    except httpx.ConnectError as exc:
        raise BrowseError(f"Cannot connect to {registry.name}.") from exc
    except client.InsecureRealmError as exc:
        raise BrowseError(str(exc)) from exc
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.warning("Browsing %s failed: %s", registry.url, type(exc).__name__)
        raise BrowseError(f"Unexpected answer from {registry.name}.") from exc
    return values, True


def _cached(key: str, compute):
    """Return ``compute()``, cached for ``CACHE_SECONDS``. Errors are not cached."""
    value = cache.get(key)
    if value is None:
        value = compute()
        cache.set(key, value, CACHE_SECONDS)
    return value


def _harbor_names(registry: Registry, query: str) -> list[str] | None:
    """Repository names (``project/repository``) matching ``query`` in a Harbor, or None when the
    registry is not a Harbor or does not answer its API (the catalog is then tried).

    One request lists every repository the account sees; an account that is refused that (a
    robot account of one project) gets the repositories of the projects it can list, or of the
    project typed before the ``/``.
    """
    credentials = client.credentials_of(registry)
    base = f"https://{registry.url}"
    params: dict = {"page_size": MAX_REPOSITORIES}
    if query:
        params["q"] = f"name=~{query}"
    try:
        with client.new_client() as http:
            info = http.get(base + HARBOR_INFO)
            if info.status_code != 200 or "harbor_version" not in info.json():
                return None
            response = http.get(base + HARBOR_REPOSITORIES, params=params, auth=credentials)
            if response.status_code == 200:
                return _names(response.json())
            if response.status_code not in (401, 403):
                return None
            projects = _harbor_projects(http, base, credentials, query)
            names: list[str] = []
            for project in projects[:MAX_PROJECTS]:
                reply = http.get(
                    f"{base}{HARBOR_PROJECTS}/{project}/repositories",
                    params=params | ({"q": f"name=~{query.split('/', 1)[-1]}"} if query else {}),
                    auth=credentials,
                )
                if reply.status_code == 200:
                    names.extend(_names(reply.json()))
            return names
    except httpx.HTTPError, ValueError, AttributeError, TypeError:
        logger.warning("Harbor API of %s failed", registry.url, exc_info=True)
        return None


def _names(items) -> list[str]:
    """The ``name`` of each item of a Harbor list."""
    return [item["name"] for item in items if isinstance(item, dict) and item.get("name")]


def _harbor_projects(http: httpx.Client, base: str, credentials, query: str) -> list[str]:
    """The projects to look into: the one typed before a ``/``, else those the account lists."""
    if "/" in query:
        return [query.split("/", 1)[0]]
    reply = http.get(base + HARBOR_PROJECTS, params={"page_size": 100}, auth=credentials)
    if reply.status_code != 200:
        return []
    return _names(reply.json())


def _jfrog_names(registry: Registry, query: str) -> list[str] | None:
    """Image names (``repo-key/image``) matching ``query`` in a JFrog Artifactory, or None when the
    registry is not one or does not answer its API.

    The Docker repositories the account can read are listed, then the catalog of each (the
    repository typed before a ``/`` first, the others up to ``MAX_JFROG_REPOSITORIES``). Written
    from the Artifactory REST API documentation: not checked against a live instance.
    """
    credentials = client.credentials_of(registry)
    base = f"https://{registry.url}"
    try:
        with client.new_client() as http:
            ping = http.get(base + JFROG_PING)
            if ping.status_code != 200 or ping.text.strip() != "OK":
                return None
            reply = http.get(
                base + JFROG_REPOSITORIES, params={"packageType": "docker"}, auth=credentials
            )
            if reply.status_code != 200:
                return None
            keys = [
                item["key"]
                for item in reply.json()
                if isinstance(item, dict) and item.get("key") and item.get("type") != "remote"
            ] + [
                item["key"]
                for item in reply.json()
                if isinstance(item, dict) and item.get("key") and item.get("type") == "remote"
            ]
            first = query.split("/", 1)[0] if "/" in query else ""
            keys.sort(key=lambda key: key != first)
            names: list[str] = []
            for key in keys[:MAX_JFROG_REPOSITORIES]:
                url = base + JFROG_CATALOG.format(key=key) + f"?n={PAGE_SIZE}"
                for _ in range(MAX_PAGES):
                    page = http.get(url, auth=credentials)
                    if page.status_code != 200:
                        break
                    names.extend(f"{key}/{name}" for name in page.json().get("repositories") or [])
                    link = page.links.get("next", {}).get("url")
                    if not link:
                        break
                    url = urljoin(url, link)
            return [name for name in names if query in name.lower()] if query else names
    except httpx.HTTPError, ValueError, AttributeError, TypeError:
        logger.warning("JFrog API of %s failed", registry.url, exc_info=True)
        return None


def _shape(names, query: str, tree: bool) -> tuple[list[str], list[str]]:
    """The repository names and the folders to list for ``query``.

    ``tree``: the list is a folder view. Folders (``netos/``) are the next path segment under
    the typed prefix; with no search term (nothing typed, or a prefix ending in ``/``) the
    images are only those directly in that folder, the folders hold the rest. A search term
    keeps every matching image, whatever its depth.
    """
    matches = sorted({n for n in names if query in n}) if query else sorted(set(names))
    if not tree:
        return matches, []
    base, _, term = query.rpartition("/")
    base = f"{base}/" if base else ""
    folders = set()
    for name in matches:
        if not name.startswith(base):
            continue
        segment, slash, _rest = name[len(base) :].partition("/")
        if slash and term in segment:
            folders.add(f"{base}{segment}/")
    if not term:
        matches = [n for n in matches if n.startswith(base) and "/" not in n[len(base) :]]
    return matches, sorted(folders)


def _listed_result(
    registry: Registry, query: str, names: list[str] | None, form: str, tree: bool = False
) -> BrowseResult | None:
    """The repositories ``names`` of a registry with its own API, for the dialog (None: it has
    none). ``form`` says how to type one by hand."""
    if names is None:
        return None
    matches, folders = _shape(names, "", tree) if not query else _shape(names, query, tree)
    result = BrowseResult(
        items=[Repository(name) for name in matches[:MAX_REPOSITORIES]], folders=folders
    )
    result.truncated = len(matches) > MAX_REPOSITORIES
    if not matches and not folders:
        result.message = (
            f"No repository matches {query!r}."
            if query
            else f"No repository visible to this account in {registry.name}. Type {form}."
        )
    return result


def _harbor_result(registry: Registry, query: str, tree: bool = False) -> BrowseResult | None:
    """The repositories of a Harbor for the dialog, or None when ``registry`` is not one."""
    return _listed_result(
        registry,
        query,
        _harbor_names(registry, query),
        "project/repository (the project first)",
        tree,
    )


def _jfrog_result(registry: Registry, query: str, tree: bool = False) -> BrowseResult | None:
    """The images of a JFrog Artifactory for the dialog, or None when ``registry`` is not one."""
    return _listed_result(
        registry,
        query,
        _jfrog_names(registry, query),
        "repo-key/image (the Docker repository first)",
        tree,
    )


def search_repositories(registry: Registry, query: str, tree: bool = False) -> BrowseResult:
    """Repositories of ``registry`` whose name contains ``query`` (Docker Hub: a search).

    ``tree``: also return the folders under the typed prefix (``BrowseResult.folders``), and
    only the images directly in it when there is no search term (see ``_shape``).
    """
    query = query.strip().lower()
    if is_docker_hub(registry):
        return _search_docker_hub(registry, query)
    try:
        names, truncated = _cached(
            f"images:catalog:{registry.pk}:{registry.updated_at.timestamp()}",
            lambda: _get_pages(
                registry,
                f"https://{registry.url}/v2/_catalog?n={PAGE_SIZE}",
                "repositories",
                "its repositories",
                f"{registry.name} does not list its repositories.",
            ),
        )
    except BrowseError as exc:
        # Harbor answers the catalog to its administrators only, Artifactory one per repository:
        # their own APIs list the rest.
        for own_api in (_harbor_result, _jfrog_result):
            listed = own_api(registry, query, tree)
            if listed is not None:
                return listed
        return BrowseResult(message=f"{exc} Type the repository name.")
    matches, folders = _shape(names, query, tree)
    result = BrowseResult(
        items=[Repository(name) for name in matches[:MAX_REPOSITORIES]],
        truncated=truncated or len(matches) > MAX_REPOSITORIES,
        folders=folders,
    )
    if not matches and not folders:
        result.message = (
            f"No repository matches {query!r}." if query else f"{registry.name} has no repository."
        )
    return result


def _search_docker_hub(registry: Registry, query: str) -> BrowseResult:
    """Search Docker Hub (no catalog there)."""
    # A typed reference reads ``library/busybox`` for an official image: Docker Hub searches
    # ``busybox``.
    query = query.removeprefix("library/")
    if len(query) < 2:
        return BrowseResult(message="Type at least 2 characters to search Docker Hub.")
    params = {"query": query, "page_size": MAX_REPOSITORIES}
    try:
        with client.new_client() as http:
            response = http.get(DOCKER_HUB_SEARCH, params=params)
            if response.status_code != 200:
                return BrowseResult(message=_status_message(registry, response, "repositories"))
            results = response.json().get("results") or []
    except httpx.HTTPError, ValueError, AttributeError:
        logger.warning("Docker Hub search failed", exc_info=True)
        return BrowseResult(message="Docker Hub search is not answering. Type the repository.")
    items = [
        Repository(item["repo_name"], item.get("short_description") or "")
        for item in results
        if isinstance(item, dict) and item.get("repo_name")
    ]
    return BrowseResult(items=items, message="" if items else f"No repository matches {query!r}.")


_CHUNKS = re.compile(r"(\d+)")
_VERSION = re.compile(r"^(\d+(?:\.\d+)*)(.*)$")
#: Ends a version's numbers: higher than any number, so a short tag (``1.29``, which follows
#: the newest ``1.29.x``) sorts above ``1.29.8``.
_VERSION_END = (float("inf"),)


def _natural(text: str) -> tuple:
    """Natural sort parts of ``text``: numbers compared as numbers."""
    return tuple((0, int(c)) if c.isdigit() else (1, c) for c in _CHUNKS.split(text))


def _tag_key(tag: str) -> tuple:
    """Sort key, for a reverse sort: ``latest``, then versions, then the other tags.

    Versions: higher first, numbers compared as numbers, a short version above its longer
    ones (``1.29`` above ``1.29.8``), the plain version above its variants (``1.31.8`` above
    ``1.31.8-trixie-perl``).
    """
    match = _VERSION.match(tag)
    if not match:
        return (tag == "latest", False, (), False, _natural(tag))
    numbers, rest = match.groups()
    version = tuple(int(n) for n in numbers.split(".")) + _VERSION_END
    return (False, True, version, rest == "", _natural(rest))


def list_tags(registry: Registry, path: str) -> BrowseResult:
    """Tags of the repository ``path`` (API path: ``library/nginx`` on Docker Hub)."""
    try:
        tags, truncated = _cached(
            f"images:tags:{registry.pk}:{registry.updated_at.timestamp()}:{path}",
            lambda: _get_pages(
                registry,
                f"https://{registry.url}/v2/{path}/tags/list?n={PAGE_SIZE}",
                "tags",
                "the tags of this repository",
                f"No repository {path} in {registry.name}.",
            ),
        )
    except BrowseError as exc:
        return BrowseResult(message=str(exc))
    tags = sorted(set(tags), key=_tag_key, reverse=True)
    result = BrowseResult(items=tags[:MAX_TAGS], truncated=truncated or len(tags) > MAX_TAGS)
    if not tags:
        result.message = "This repository has no tag."
    return result
